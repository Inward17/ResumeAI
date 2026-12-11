"""
Organization routes: members, email invites, workspace API keys, AI usage,
provider integrations (workspace keys) and plan & usage.
"""
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from pymongo.errors import DuplicateKeyError
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from bson import ObjectId

from app.auth import AuthUser, get_current_user
from app.database import db
from app.org import (
    MANAGER_ROLES, PERMISSIONS, email_delivery_configured, hash_secret, job_filter, join_url, membership, new_api_key,
    oid, reject_api_key, require_manager, send_invite_email, set_member_role, verification_settings,
)
from app.services import audit, erasure, integrations, provider_keys
from app.services.quota import QUOTAS, quota_limit, rate_limit, require_verified_email
from app.services.task_queue import IN_PROGRESS_STATUSES
from app.services.usage_service import AI_PROVIDERS, INTEGRATION_PROVIDERS, PROVIDERS, check, provider_status

logger = logging.getLogger(__name__)
router = APIRouter(tags=["organization"])

INVITE_TTL = timedelta(days=14)


class OrgUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class BlindScreeningUpdate(BaseModel):
    enabled: bool


# Every role but owner: there is one owner, set when the workspace is created
AssignableRole = Literal["admin", "member", "hiring_manager", "interviewer"]


class InviteCreate(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=254)
    role: AssignableRole = "member"


class RoleUpdate(BaseModel):
    role: AssignableRole


class VerificationSettingsIn(BaseModel):
    mode: Literal["all", "shortlist"]
    threshold: int = Field(default=60, ge=0, le=100)


class ApiKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class ProviderKeyIn(BaseModel):
    # No whitespace or newlines anywhere: a key goes straight into a request header
    key: str = Field(min_length=8, max_length=512, pattern=r"^[!-~]+$")


def _invite_out(inv: dict, include_link: bool) -> dict:
    out = {
        "id": str(inv["_id"]), "email": inv["email"], "role": inv["role"], "status": inv["status"],
        "invited_by": inv.get("invited_by_name"), "created_at": inv["created_at"], "expires_at": inv["expires_at"],
        "email_sent": inv.get("email_sent", False), "email_error": inv.get("email_error"),
    }
    if include_link:
        out["join_url"] = join_url(inv["token"])
    return out


def _key_out(k: dict) -> dict:
    return {"id": str(k["_id"]), "name": k["name"], "prefix": k["prefix"], "created_by": k.get("created_by_name"),
            "created_at": k["created_at"], "last_used_at": k.get("last_used_at")}


# ── Organization & members ──────────────────────────────────────────────

@router.get("/org")
async def get_org(user: AuthUser = Depends(get_current_user)):
    reject_api_key(user)
    m = await membership(user, allow_deleting=True)  # the owner can still see it and retry a deletion
    org = await db.orgs.find_one({"_id": ObjectId(m["org_id"])})
    members = await db.org_members.find({"org_id": m["org_id"]}, {"_id": 0}).sort("joined_at", 1).to_list(500)
    pictures = {u["uid"]: u.get("picture") async for u in db.users.find({"uid": {"$in": [x["uid"] for x in members]}}, {"uid": 1, "picture": 1})}
    manager = m["role"] in ("owner", "admin")
    invites = []
    if manager:
        invites = [_invite_out(i, True) async for i in db.invites.find({"org_id": m["org_id"], "status": "pending"}).sort("created_at", -1)]
    return {
        "id": m["org_id"], "name": org["name"] if org else "Workspace", "role": m["role"], "me": user.uid,
        # What the caller may do with jobs and candidates, so the UI can hide the rest (the API enforces it)
        "permissions": sorted(PERMISSIONS.get(m["role"], ())),
        "members": [{**x, "picture": pictures.get(x["uid"])} for x in members],
        "invites": invites,
        "email_delivery": email_delivery_configured(),
        # Default for jobs without their own setting (app.services.blind)
        "blind_screening": bool((org or {}).get("blind_screening")),
        "verification": await verification_settings(m["org_id"]),
        "deleting": bool((org or {}).get("deleting")),
    }


@router.put("/org/verification")
async def update_verification_settings(body: VerificationSettingsIn, user: AuthUser = Depends(get_current_user)):
    """When the external checks run: on every upload ("all") or only for shortlisted candidates."""
    m = await require_manager(user)
    settings = {"mode": body.mode, "threshold": body.threshold}
    await db.orgs.update_one({"_id": ObjectId(m["org_id"])}, {"$set": {"verification": settings}})
    return settings


@router.patch("/org")
async def rename_org(body: OrgUpdate, user: AuthUser = Depends(get_current_user)):
    m = await require_manager(user)
    await db.orgs.update_one({"_id": ObjectId(m["org_id"])}, {"$set": {"name": body.name.strip()}})
    await audit.record(user, "workspace.renamed", m["org_id"], details={"name": body.name.strip()})
    return {"name": body.name.strip()}


@router.put("/org/blind-screening")
async def set_blind_screening(body: BlindScreeningUpdate, user: AuthUser = Depends(get_current_user)):
    m = await require_manager(user)
    await db.orgs.update_one({"_id": ObjectId(m["org_id"])}, {"$set": {"blind_screening": body.enabled}})
    return {"blind_screening": body.enabled}


@router.patch("/org/members/{uid}")
async def change_role(uid: str, body: RoleUpdate, user: AuthUser = Depends(get_current_user)):
    m = await require_manager(user)
    target = await db.org_members.find_one({"org_id": m["org_id"], "uid": uid})
    if not target:
        raise HTTPException(404, "Member not found")
    if target["role"] == "owner":
        raise HTTPException(400, "The owner's role can't be changed")
    # Keys always act as Recruiter, but only owners and admins may hold them: other roles lose theirs
    revoked = await set_member_role(user, m["org_id"], target, body.role) if body.role != target["role"] else 0
    return {"uid": uid, "role": body.role, "api_keys_revoked": revoked}


@router.delete("/org/members/{uid}")
async def remove_member(uid: str, user: AuthUser = Depends(get_current_user)):
    reject_api_key(user)
    m = await membership(user)
    target = await db.org_members.find_one({"org_id": m["org_id"], "uid": uid})
    if not target:
        raise HTTPException(404, "Member not found")
    leaving = uid == user.uid
    if not leaving and m["role"] not in ("owner", "admin"):
        raise HTTPException(403, "Only owners and admins can remove members")
    if target["role"] == "owner":
        raise HTTPException(400, "The owner can't leave or be removed")
    await drop_membership(m["org_id"], uid)
    await audit.record(user, "member.left" if leaving else "member.removed", m["org_id"], target={"uid": uid},
                       details={"role": target["role"]})
    return {"removed": uid}


async def drop_membership(org_id: str, uid: str) -> None:
    """Take a person out of a workspace: leaving, removal, or deleting their account (auth_routes)."""
    await db.org_members.delete_one({"org_id": org_id, "uid": uid})
    # Their keys for this workspace stop working with them
    await db.api_keys.update_many({"org_id": org_id, "created_by": uid, "revoked_at": None},
                                  {"$set": {"revoked_at": datetime.utcnow()}})
    await db.users.update_one({"uid": uid, "org_id": org_id}, {"$unset": {"org_id": ""}})
    await db.jobs.update_many({"org_id": org_id}, {"$pull": {"team_uids": uid}})
    # Their calendar and mailbox stop acting for this workspace (scheduling links, event changes)
    await integrations.drop_connections(uid, org_id)


# ── Workspace deletion ──────────────────────────────────────────────────

class ConfirmDelete(BaseModel):
    confirm: str = Field(max_length=200)


async def _job_ids(org_id: str) -> list:
    return [str(j["_id"]) async for j in db.jobs.find({"org_id": org_id}, {"_id": 1})]


async def check_workspace_erasable(org_id: str, by: str, token: str) -> str:
    """Fence the workspace's applications against new bookings (the removal lease bookings respect,
    app.services.erasure), then 409 while something running would recreate data or leave a calendar
    event nobody can cancel. Returns the lease token; release_workspace() gives it back if not erased."""
    job_ids = await _job_ids(org_id)
    await erasure.start_workspace_removal(job_ids, by, token)
    try:
        ours = {"$or": [{"org_id": org_id}, {"job_id": {"$in": job_ids}}]}
        if await db.tasks.find_one({**ours, "status": {"$in": IN_PROGRESS_STATUSES}}, {"_id": 1}):
            raise HTTPException(409, "Resumes are still being screened in this workspace. Try again when they have finished.")
        upcoming = {"$or": [{"status": "booking"}, {"status": "scheduled", "end": {"$gte": datetime.utcnow()}}]}
        if await db.interviews.find_one({"$and": [ours, upcoming]}, {"_id": 1}):
            raise HTTPException(409, "This workspace has upcoming interviews. Cancel them on the Interviews page first, "
                                     "so the calendar events are removed and the candidates are told.")
    except HTTPException:
        await erasure.end_workspace_removal(job_ids, token)
        raise
    # ponytail: the lease lasts erasure.LEASE_SECONDS; a deletion running longer than that is not re-fenced
    return token


async def release_workspace(org_id: str, token: str) -> None:
    await erasure.end_workspace_removal(await _job_ids(org_id), token)


async def begin_workspace_deletion(org_id: str, by: str) -> tuple:
    """Mark the workspace as being deleted (orgs.deleting) before anything is removed, so every
    member and API-key write is refused (app.org.ensure_org), then run the checks.
    Returns (lease token, started_now). A deletion already under way is resumed, not refused."""
    marker = {"by": by, "at": datetime.utcnow(), "token": secrets.token_hex(8)}
    got = await db.orgs.update_one({"_id": ObjectId(org_id), "deleting": {"$exists": False}},
                                   {"$set": {"deleting": marker}})
    started = got.modified_count == 1
    if not started:  # resuming: keep the first run's lease token, so its leases count as ours
        org = await db.orgs.find_one({"_id": ObjectId(org_id)}, {"deleting": 1})
        marker = (org or {}).get("deleting") or marker
    try:
        return await check_workspace_erasable(org_id, by, marker.get("token") or "legacy"), started
    except HTTPException:
        if started:  # refused before anything was removed: the workspace carries on
            await db.orgs.update_one({"_id": ObjectId(org_id)}, {"$unset": {"deleting": ""}})
        raise


async def cancel_workspace_deletion(org_id: str, token: str, started: bool) -> None:
    await release_workspace(org_id, token)
    if started:
        await db.orgs.update_one({"_id": ObjectId(org_id)}, {"$unset": {"deleting": ""}})


async def erase_workspace(org_id: str) -> dict:
    """Delete a workspace and everything stored for it. Call begin_workspace_deletion first.

    Every step can run again: if it stops part-way, the marker stays and the next DELETE /api/org
    (or account deletion) resumes. The workspace record goes last, so success means everything is gone."""
    from app.routes.job_routes import erase_job_data, finish_job_cleanup
    from app.routes.resume import _delete_stored_uploads, delete_task_files

    # Job deletions that stopped part-way: their job records are gone, so finish them first
    # (otherwise their leftover applications would look like another job holding the candidates)
    for left in await db.job_cleanups.find({"org_id": org_id}, {"job_id": 1}).to_list(None):
        await finish_job_cleanup(left["job_id"])

    jobs = await db.jobs.find({"org_id": org_id}).to_list(None)
    job_ids = [str(j["_id"]) for j in jobs]
    ours = {"$or": [{"org_id": org_id}, {"job_id": {"$in": job_ids}}]}

    # Candidates no other workspace's job holds (a legacy record may be shared). First, while the
    # applications that point at them still exist, so a resumed run finds the same people.
    cids = set(await db.applications.distinct("candidate_id", {"job_id": {"$in": job_ids}}))
    cids |= set(await db.candidates.distinct("candidate_id", {"org_id": org_id}))
    elsewhere = await db.applications.distinct("candidate_id", {"candidate_id": {"$in": list(cids)},
                                                                "job_id": {"$nin": job_ids}})
    purge = list(cids - set(elsewhere))
    theirs = {"$or": [{"task_id": {"$in": purge}}, {"resolved_candidate_id": {"$in": purge}}]}
    files = [c["filename"] async for c in db.candidates.find({"candidate_id": {"$in": purge}}, {"filename": 1})
             if c.get("filename")]
    pending = await _delete_stored_uploads(files) + await delete_task_files(theirs)
    await db.tasks.delete_many(theirs)
    await db.candidates.delete_many({"candidate_id": {"$in": purge}})
    await db.verification_data.delete_many({"$or": [{"candidateId": {"$in": purge}}, {"candidate_id": {"$in": purge}}]})

    for job in jobs:  # the job record last, so a resumed run still finds the job's data
        await erase_job_data(job)
        await db.interviews.delete_many({"job_id": str(job["_id"])})
        await db.jobs.delete_one({"_id": job["_id"]})
    await db.interviews.delete_many(ours)
    await db.calendar_tombstones.delete_many({"org_id": org_id})
    await delete_task_files(ours)
    await db.tasks.delete_many(ours)

    # Calendar, mail and Slack grants are revoked at the provider too
    for uid in await db.user_connections.distinct("uid", {"org_id": org_id}):
        await integrations.drop_connections(uid, org_id)
    slack = await db.slack_connections.find_one({"org_id": org_id})
    if slack and slack.get("bot_token"):
        try:
            await integrations.revoke("slack", provider_keys.decrypt(slack["bot_token"], org_id))
        except Exception:  # unreadable token: nothing to revoke
            pass
    await db.slack_connections.delete_many({"org_id": org_id})
    for coll in ("invites", "api_keys", "provider_keys", "audit_events", "usage_quotas", "oauth_states", "calendar_tombstones",
                 "org_members"):
        await db[coll].delete_many({"org_id": org_id})
    await db.users.update_many({"org_id": org_id}, {"$unset": {"org_id": ""}})
    await db.orgs.delete_one({"_id": ObjectId(org_id)})
    # No audit event: the workspace's log goes with it. Ids only in the server log.
    logger.info("Workspace %s deleted: %d jobs, %d candidates, %d files pending cleanup",
                org_id, len(jobs), len(purge), pending)
    return {"deleted": True, "jobs": len(jobs), "candidates": len(purge), "files_pending_cleanup": pending}


@router.delete("/org")
async def delete_org(body: ConfirmDelete, user: AuthUser = Depends(get_current_user)):
    """The owner deletes the workspace, typing its name to confirm. Permanent. Retrying resumes a
    deletion that stopped part-way."""
    reject_api_key(user)
    # A deletion this person started resumes even after the final step removed their membership
    pending = await db.orgs.find_one({"deleting.by": user.uid, "name": body.confirm.strip()}, {"_id": 1})
    if pending:
        await begin_workspace_deletion(str(pending["_id"]), user.uid)
        return await erase_workspace(str(pending["_id"]))
    m = await membership(user, allow_deleting=True)
    if m["role"] != "owner":
        raise HTTPException(403, "Only the workspace owner can delete it")
    org = await db.orgs.find_one({"_id": ObjectId(m["org_id"])}, {"name": 1})
    if not org or body.confirm.strip() != org["name"]:
        raise HTTPException(400, "Type the workspace name exactly to confirm")
    await begin_workspace_deletion(m["org_id"], user.uid)
    return await erase_workspace(m["org_id"])


# ── Invites ─────────────────────────────────────────────────────────────

@router.post("/org/invites")
async def create_invite(body: InviteCreate, user: AuthUser = Depends(get_current_user)):
    m = await require_manager(user)
    await rate_limit(user.uid, "invite")
    email = body.email.strip().lower()
    if await db.org_members.find_one({"org_id": m["org_id"], "email": email}):
        raise HTTPException(409, f"{email} is already a member")
    # At most one invite email per address per workspace per day; re-inviting sooner gives a new link only.
    # Reserved atomically before sending so parallel requests can't both email the same address.
    lock_id, lock_until = f"{m['org_id']}:{email}", datetime.utcnow() + timedelta(days=1)
    try:
        await db.invite_email_locks.update_one({"_id": lock_id, "expires_at": {"$lte": datetime.utcnow()}},
                                               {"$set": {"expires_at": lock_until}}, upsert=True)
        already_emailed = False
    except DuplicateKeyError:  # a live reservation exists
        already_emailed = True
    # Re-inviting replaces the earlier pending invite
    await db.invites.update_many({"org_id": m["org_id"], "email": email, "status": "pending"}, {"$set": {"status": "revoked"}})

    org = await db.orgs.find_one({"_id": ObjectId(m["org_id"])})
    now = datetime.utcnow()
    inviter = user.name or user.email or "A teammate"
    invite = {
        "org_id": m["org_id"], "email": email, "role": body.role, "token": secrets.token_urlsafe(24),
        "status": "pending", "invited_by": user.uid, "invited_by_name": inviter,
        "created_at": now, "expires_at": now + INVITE_TTL,
    }
    if already_emailed:
        error = "An invitation email already went to this address today. Share the new link yourself."
    else:
        error = await send_invite_email(email, org["name"] if org else "a workspace", join_url(invite["token"]),
                                        org_id=m["org_id"], user=user)
        if error:  # nothing went out: free the address for a later try
            await db.invite_email_locks.delete_one({"_id": lock_id, "expires_at": lock_until})
    invite.update(email_sent=error is None, email_error=error)
    invite["_id"] = (await db.invites.insert_one(invite)).inserted_id
    await audit.record(user, "invite.created", m["org_id"], target={"invite_id": str(invite["_id"])},
                       details={"role": body.role, "email_sent": error is None})
    return _invite_out(invite, True)


@router.delete("/org/invites/{invite_id}")
async def revoke_invite(invite_id: str, user: AuthUser = Depends(get_current_user)):
    m = await require_manager(user)
    res = await db.invites.update_one({"_id": oid(invite_id), "org_id": m["org_id"], "status": "pending"},
                                      {"$set": {"status": "revoked"}})
    if not res.modified_count:
        raise HTTPException(404, "Invite not found")
    await audit.record(user, "invite.revoked", m["org_id"], target={"invite_id": invite_id})
    return {"revoked": invite_id}


async def _pending_invite(token: str) -> dict:
    inv = await db.invites.find_one({"token": token})
    if not inv or inv["status"] != "pending":
        raise HTTPException(404, "This invitation is no longer valid")
    if inv["expires_at"] < datetime.utcnow():
        raise HTTPException(410, "This invitation has expired — ask for a new one")
    return inv


@router.get("/invites/{token}")
async def preview_invite(token: str, user: AuthUser = Depends(get_current_user)):
    reject_api_key(user)
    inv = await _pending_invite(token)
    org = await db.orgs.find_one({"_id": ObjectId(inv["org_id"])})
    return {"org_name": org["name"] if org else "Workspace", "email": inv["email"], "role": inv["role"],
            "invited_by": inv.get("invited_by_name"), "email_matches": user.email_verified and (user.email or "").lower() == inv["email"],
            "email_verified": user.email_verified}


@router.post("/invites/{token}/accept")
async def accept_invite(token: str, user: AuthUser = Depends(get_current_user)):
    reject_api_key(user)
    inv = await _pending_invite(token)
    # The link alone isn't enough: it must be the invited person, with a verified address
    if (user.email or "").lower() != inv["email"]:
        raise HTTPException(403, f"This invitation is for {inv['email']}. Sign in with that email to accept it.")
    if not user.email_verified:
        raise HTTPException(403, "Verify your email address, then open this invitation again.")
    now = datetime.utcnow()
    revoked = 0
    existing = await db.org_members.find_one({"org_id": inv["org_id"], "uid": user.uid})
    if existing and existing["role"] != inv["role"]:
        # Already a member: the invite changes their role only if whoever sent it could still make that change
        inviter = await db.org_members.find_one({"org_id": inv["org_id"], "uid": inv.get("invited_by")}, {"role": 1})
        if existing["role"] == "owner" or not inviter or inviter.get("role") not in MANAGER_ROLES:
            raise HTTPException(409, "You're already a member of this workspace. Ask an owner or admin to change your role.")
        revoked = await set_member_role(user, inv["org_id"], existing, inv["role"], invite_id=str(inv["_id"]),
                                        invited_by=inv.get("invited_by"))
    elif not existing:
        await db.org_members.update_one(
            {"org_id": inv["org_id"], "uid": user.uid},
            {"$setOnInsert": {"org_id": inv["org_id"], "uid": user.uid, "email": inv["email"], "name": user.name,
                              "role": inv["role"], "joined_at": now}},
            upsert=True,
        )
    await db.users.update_one({"uid": user.uid}, {"$set": {"org_id": inv["org_id"]}}, upsert=True)
    await db.invites.update_one({"_id": inv["_id"]}, {"$set": {"status": "accepted", "accepted_by": user.uid, "accepted_at": now}})
    await audit.record(user, "invite.accepted", inv["org_id"], target={"invite_id": str(inv["_id"]), "uid": user.uid},
                       details={"role": inv["role"]})
    return {"org_id": inv["org_id"], "role": inv["role"], "api_keys_revoked": revoked}


# ── Workspace API keys ──────────────────────────────────────────────────

@router.get("/org/api-keys")
async def list_api_keys(user: AuthUser = Depends(get_current_user)):
    reject_api_key(user)
    m = await membership(user)
    return [_key_out(k) async for k in db.api_keys.find({"org_id": m["org_id"], "revoked_at": None}).sort("created_at", -1)]


@router.post("/org/api-keys")
async def create_api_key(body: ApiKeyCreate, user: AuthUser = Depends(get_current_user)):
    m = await require_manager(user)
    # Keys spend quotas without the email check, so only verified people may create them
    require_verified_email(user)
    raw = new_api_key()
    doc = {"org_id": m["org_id"], "name": body.name.strip(), "prefix": raw[:12], "key_hash": hash_secret(raw),
           "created_by": user.uid, "created_by_name": user.name or user.email, "created_at": datetime.utcnow(),
           "last_used_at": None, "revoked_at": None}
    doc["_id"] = (await db.api_keys.insert_one(doc)).inserted_id
    await audit.record(user, "api_key.created", m["org_id"], target={"api_key_id": str(doc["_id"])},
                       details={"name": doc["name"], "prefix": doc["prefix"]})
    # The full key is returned once and never stored
    return {**_key_out(doc), "key": raw}


@router.delete("/org/api-keys/{key_id}")
async def revoke_api_key(key_id: str, user: AuthUser = Depends(get_current_user)):
    m = await require_manager(user)
    res = await db.api_keys.update_one({"_id": oid(key_id), "org_id": m["org_id"], "revoked_at": None},
                                       {"$set": {"revoked_at": datetime.utcnow()}})
    if not res.modified_count:
        raise HTTPException(404, "API key not found")
    await audit.record(user, "api_key.revoked", m["org_id"], target={"api_key_id": key_id})
    return {"revoked": key_id}


# ── Plan & usage ────────────────────────────────────────────────────────

@router.get("/org/usage")
async def get_usage(refresh: bool = False, user: AuthUser = Depends(get_current_user)):
    reject_api_key(user)
    m = await membership(user)
    month_start = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    # Restricted roles count only the jobs they are assigned to; the sample job doesn't count
    jobs = {**job_filter({**m, "uid": user.uid}), "is_sample": {"$ne": True}}
    job_ids = [str(j["_id"]) async for j in db.jobs.find(jobs, {"_id": 1})]
    workspace = {
        "jobs": len(job_ids),
        "active_jobs": await db.jobs.count_documents({**jobs, "status": "Active"}),
        "candidates_this_month": await db.applications.count_documents({"job_id": {"$in": job_ids}, "application_date": {"$gte": month_start}}),
        "candidates_total": await db.applications.count_documents({"job_id": {"$in": job_ids}}),
        "members": await db.org_members.count_documents({"org_id": m["org_id"]}),
        "api_keys": await db.api_keys.count_documents({"org_id": m["org_id"], "revoked_at": None}),
        "month_start": month_start,
    }
    return {"plan": "Self-hosted", "workspace": workspace}


# ── AI usage ────────────────────────────────────────────────────────────

HISTORY_DAYS = 30


@router.get("/org/ai-usage")
async def get_ai_usage(refresh: bool = False, user: AuthUser = Depends(get_current_user)):
    """Today's AI calls and uploads against the daily limits, by feature, the last 30 days, and Gemini/Groq status."""
    reject_api_key(user)
    m = await membership(user)
    now = datetime.now(timezone.utc)
    today = now.date()
    days = [(today - timedelta(days=i)).isoformat() for i in range(HISTORY_DAYS - 1, -1, -1)]
    counts = {}  # (kind, date) -> doc
    async for d in db.usage_quotas.find({"org_id": m["org_id"]}):
        kind, date = d["_id"].rsplit(":", 2)[1:]
        counts[(kind, date)] = d
    used = lambda kind, date: (counts.get((kind, date)) or {}).get("count", 0)
    features = {**(counts.get(("ai_call", days[-1])) or {}).get("features", {}),
                **(counts.get(("resume_upload", days[-1])) or {}).get("features", {})}
    return {
        "today": {kind: {"used": used(kind, days[-1]), "limit": quota_limit(kind), "label": QUOTAS[kind][2]} for kind in QUOTAS},
        "features": features,
        "resets_at": datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc).isoformat(),
        "history": [{"date": d, "ai_calls": used("ai_call", d), "uploads": used("resume_upload", d)} for d in days],
        "providers": await provider_status(AI_PROVIDERS, refresh),
    }


# ── Integrations (workspace provider keys) ──────────────────────────────

def _provider(pid: str) -> str:
    if pid not in PROVIDERS:
        raise HTTPException(404, "Unknown provider")
    return pid


@router.get("/org/integrations")
async def list_integrations(refresh: bool = False, user: AuthUser = Depends(get_current_user)):
    """Every provider with where its key comes from and its live status. Stored keys never leave the server."""
    reject_api_key(user)
    m = await membership(user)
    saved = {k["provider"]: k async for k in db.provider_keys.find({"org_id": m["org_id"]})}
    rows = await provider_status(AI_PROVIDERS + INTEGRATION_PROVIDERS, refresh)
    for row in rows:
        k = saved.get(row["id"])
        row["workspace_key"] = {"last4": k["last4"], "added_by": k.get("added_by_name"), "added_at": k["added_at"]} if k else None
    return {"providers": rows, "can_manage": m["role"] in ("owner", "admin"), "keys_enabled": provider_keys.enabled()}


@router.post("/org/integrations/{pid}/test")
async def test_integration(pid: str, user: AuthUser = Depends(get_current_user)):
    reject_api_key(user)
    await membership(user)
    await rate_limit(user.uid, "provider_test")
    row = await check(_provider(pid), refresh=True)
    return {**row, "source": provider_keys.source(pid)}


@router.put("/org/integrations/{pid}")
async def save_provider_key(pid: str, body: ProviderKeyIn, user: AuthUser = Depends(get_current_user)):
    """Store the workspace's own key, only after the provider accepts it."""
    m = await require_manager(user)
    await rate_limit(user.uid, "provider_keys")
    _provider(pid)
    if not provider_keys.enabled():
        raise HTTPException(400, "Saving keys isn't turned on for this ResumeAI server. Ask whoever runs it to enable workspace keys.")
    row = await check(pid, key=body.key, refresh=True)
    if row["status"] != "ok":
        raise HTTPException(400, f"{row['name']} didn't accept this key: {row.get('error') or 'check failed'}. Nothing was saved.")
    await db.provider_keys.update_one(
        {"org_id": m["org_id"], "provider": pid},
        {"$set": {"ciphertext": provider_keys.encrypt(body.key, m["org_id"]), "last4": body.key[-4:], "added_by": user.uid,
                  "added_by_name": user.name or user.email, "added_at": datetime.utcnow()}},
        upsert=True,
    )
    await audit.record(user, "provider_key.saved", m["org_id"], details={"provider": pid})
    return {"provider": pid, "source": "workspace", "last4": body.key[-4:]}


@router.delete("/org/integrations/{pid}")
async def remove_provider_key(pid: str, user: AuthUser = Depends(get_current_user)):
    m = await require_manager(user)
    await rate_limit(user.uid, "provider_keys")
    res = await db.provider_keys.delete_one({"org_id": m["org_id"], "provider": _provider(pid)})
    if not res.deleted_count:
        raise HTTPException(404, "This workspace has no key for that provider")
    await audit.record(user, "provider_key.removed", m["org_id"], details={"provider": pid})
    return {"removed": pid}
