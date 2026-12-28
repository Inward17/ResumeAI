"""
Organization routes: members, email invites, workspace API keys, AI usage,
provider integrations (workspace keys) and plan & usage.
"""
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from pymongo.errors import DuplicateKeyError
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StringConstraints
from bson import ObjectId

from app.auth import AuthUser, get_current_user
from app.database import db
from app.org import (
    MANAGER_ROLES, PERMISSIONS, email_delivery_configured, hash_secret, job_filter, join_url, membership, new_api_key,
    oid, reject_api_key, require_manager, send_invite_email, set_member_role, verification_settings,
)
from app.services import audit, provider_keys
from app.services.quota import QUOTAS, carry_usage, quota_limit, rate_limit, require_verified_email
from app.services.usage_service import AI_PROVIDERS, INTEGRATION_PROVIDERS, PROVIDERS, check, provider_status
from app.services.workspace_deletion import ConfirmDelete, begin_workspace_deletion, drop_membership, erase_workspace

logger = logging.getLogger(__name__)
router = APIRouter(tags=["organization"])

INVITE_TTL = timedelta(days=14)


def _name(limit: int):
    """A name that isn't blank, without spaces around it."""
    return Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=limit)]


class OrgUpdate(BaseModel):
    name: _name(80)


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
    name: _name(60)


class SwitchOrg(BaseModel):
    org_id: str = Field(max_length=40)


class TransferOwnership(BaseModel):
    uid: str = Field(max_length=128)


class ProviderKeyIn(BaseModel):
    # No whitespace or newlines anywhere: a key goes straight into a request header
    key: str = Field(min_length=8, max_length=512, pattern=r"^[!-~]+$")


def _invite_out(inv: dict, token: str = None) -> dict:
    out = {
        "id": str(inv["_id"]), "email": inv["email"], "role": inv["role"], "status": inv["status"],
        "invited_by": inv.get("invited_by_name"), "created_at": inv["created_at"], "expires_at": inv["expires_at"],
        "email_sent": inv.get("email_sent", False), "email_error": inv.get("email_error"),
    }
    if token:  # only when it is created: the database keeps a hash
        out["join_url"] = join_url(token)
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
    members = await db.org_members.find({"org_id": m["org_id"]}, {"_id": 0, "former_owner": 0}).sort("joined_at", 1).to_list(500)
    pictures = {u["uid"]: u.get("picture") async for u in db.users.find({"uid": {"$in": [x["uid"] for x in members]}}, {"uid": 1, "picture": 1})}
    manager = m["role"] in ("owner", "admin")
    invites = []
    if manager:
        invites = [_invite_out(i) async for i in db.invites.find({"org_id": m["org_id"], "status": "pending"}).sort("created_at", -1)]
    mine = {x["org_id"]: x["role"] async for x in db.org_members.find({"uid": user.uid}, {"org_id": 1, "role": 1})}
    names = {str(o["_id"]): o.get("name") async for o in
             db.orgs.find({"_id": {"$in": [ObjectId(i) for i in mine if ObjectId.is_valid(i)]}}, {"name": 1})}
    return {
        # Every workspace the caller belongs to; POST /org/switch changes the active one
        "workspaces": [{"id": i, "name": n, "role": mine[i]} for i, n in names.items()],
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
    await audit.record(user, "workspace.verification_changed", m["org_id"], details=settings)
    return settings


@router.patch("/org")
async def rename_org(body: OrgUpdate, user: AuthUser = Depends(get_current_user)):
    m = await require_manager(user)
    await db.orgs.update_one({"_id": ObjectId(m["org_id"])}, {"$set": {"name": body.name}})
    await audit.record(user, "workspace.renamed", m["org_id"], details={"name": body.name})
    return {"name": body.name}


@router.put("/org/blind-screening")
async def set_blind_screening(body: BlindScreeningUpdate, user: AuthUser = Depends(get_current_user)):
    m = await require_manager(user)
    await db.orgs.update_one({"_id": ObjectId(m["org_id"])}, {"$set": {"blind_screening": body.enabled}})
    await audit.record(user, "workspace.blind_changed", m["org_id"], details={"enabled": body.enabled})
    return {"blind_screening": body.enabled}


@router.post("/org/switch")
async def switch_org(body: SwitchOrg, user: AuthUser = Depends(get_current_user)):
    """Work in another workspace the caller belongs to."""
    reject_api_key(user)
    if not await db.org_members.find_one({"org_id": body.org_id, "uid": user.uid}, {"_id": 1}):
        raise HTTPException(404, "You're not a member of that workspace")
    await db.users.update_one({"uid": user.uid}, {"$set": {"org_id": body.org_id}}, upsert=True)
    return {"org_id": body.org_id}


@router.post("/org/transfer")
async def transfer_ownership(body: TransferOwnership, user: AuthUser = Depends(get_current_user)):
    """The owner hands the workspace to another member and becomes an admin (who may then leave)."""
    reject_api_key(user)
    m = await membership(user)
    # One transfer at a time: crossing ones could each demote the other's new owner. A crash frees it.
    org, now, claim = {"_id": ObjectId(m["org_id"])}, datetime.utcnow(), secrets.token_hex(8)
    if not (await db.orgs.update_one(
            {**org, "$or": [{"transfer": None}, {"transfer.until": {"$lt": now}}]},
            {"$set": {"transfer": {"id": claim, "until": now + timedelta(minutes=1)}}})).matched_count:
        raise HTTPException(409, "The owner is being changed right now. Refresh and try again.")
    try:
        return await _transfer(m["org_id"], body, user)
    finally:
        await db.orgs.update_one({**org, "transfer.id": claim}, {"$unset": {"transfer": ""}})


async def _transfer(org_id: str, body: TransferOwnership, user: AuthUser) -> dict:
    m = await db.org_members.find_one({"org_id": org_id, "uid": user.uid}) or {}  # as it is now that nobody else can change it
    if m.get("role") != "owner":
        raise HTTPException(403, "Only the workspace owner can do this")
    target = await db.org_members.find_one({"org_id": m["org_id"], "uid": body.uid})
    if not target:
        raise HTTPException(404, "Member not found")
    if body.uid == user.uid:
        raise HTTPException(400, "You already own this workspace")
    # New owner first: stopping in between leaves two owners, never none. Conditional, so someone
    # removed a moment ago isn't given the workspace
    done = await db.org_members.update_one({"_id": target["_id"]}, {"$set": {"role": "owner"}})
    if not done.matched_count:
        raise HTTPException(404, "Member not found")
    await db.org_members.update_one({"org_id": m["org_id"], "uid": user.uid}, {"$set": {"role": "admin", "former_owner": True}})
    # No longer this person's personal workspace, and what it used today still counts for them
    await db.orgs.update_one({"_id": ObjectId(m["org_id"]), "personal_owner_uid": user.uid}, {"$unset": {"personal_owner_uid": ""}})
    await carry_usage(m["org_id"], user.uid)
    await audit.record(user, "workspace.owner_changed", m["org_id"], target={"uid": body.uid}, details={"from_uid": user.uid})
    return {"owner": body.uid}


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
        raise HTTPException(400, "The owner can't leave or be removed. Make someone else the owner first.")
    await drop_membership(m["org_id"], uid)
    await audit.record(user, "member.left" if leaving else "member.removed", m["org_id"], target={"uid": uid},
                       details={"role": target["role"]})
    return {"removed": uid}


# ── Workspace deletion ──────────────────────────────────────────────────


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
    if not org or not body.confirm.strip() or body.confirm.strip() != org["name"].strip():
        raise HTTPException(400, "Type the workspace name exactly to confirm")
    await begin_workspace_deletion(m["org_id"], user.uid)
    return await erase_workspace(m["org_id"])


# ── Invites ─────────────────────────────────────────────────────────────

INVITED_JUST_NOW = "This person was invited a moment ago. Refresh to see the invitation."
# An invite still marked as sending after this long belongs to a server that stopped, and can be replaced
INVITE_SENDING_LIMIT = timedelta(minutes=2)


@router.post("/org/invites")
async def create_invite(body: InviteCreate, user: AuthUser = Depends(get_current_user)):
    m = await require_manager(user)
    await rate_limit(user.uid, "invite")
    email = body.email.strip().lower()
    if await db.org_members.find_one({"org_id": m["org_id"], "email": email}):
        raise HTTPException(409, f"{email} is already a member")
    org = await db.orgs.find_one({"_id": ObjectId(m["org_id"])})
    now = datetime.utcnow()
    inviter = user.name or user.email or "A teammate"
    token = secrets.token_urlsafe(24)
    invite = {
        "org_id": m["org_id"], "email": email, "role": body.role, "token": hash_secret(token), "token_hashed": True,
        "status": "pending", "invited_by": user.uid, "invited_by_name": inviter,
        "created_at": now, "expires_at": now + INVITE_TTL, "sending_since": now,
    }
    # Re-inviting replaces the earlier pending invite. Saved before the email goes out, so of several
    # requests sent at once only one gets through and the emailed link is the one that works.
    if earlier := await db.invites.find_one({"org_id": m["org_id"], "email": email, "status": "pending"}, {"sending_since": 1}):
        if (earlier.get("sending_since") or datetime.min) > now - INVITE_SENDING_LIMIT:
            raise HTTPException(409, INVITED_JUST_NOW)  # its email is on the way: replacing it would break that link
        await db.invites.update_one({"_id": earlier["_id"], "status": "pending"}, {"$set": {"status": "revoked"}})
    try:
        invite["_id"] = (await db.invites.insert_one(invite)).inserted_id
    except DuplicateKeyError:
        raise HTTPException(409, INVITED_JUST_NOW)

    # At most one invite email per address per workspace per day; re-inviting sooner gives a new link only.
    # Reserved atomically before sending so parallel requests can't both email the same address.
    lock_id, lock_until = f"{m['org_id']}:{email}", datetime.utcnow() + timedelta(days=1)
    try:
        await db.invite_email_locks.update_one({"_id": lock_id, "expires_at": {"$lte": datetime.utcnow()}},
                                               {"$set": {"expires_at": lock_until}}, upsert=True)
        already_emailed = False
    except DuplicateKeyError:  # a live reservation exists
        already_emailed = True
    if already_emailed:
        error = "An invitation email already went to this address today. Share the new link yourself."
    else:
        error = await send_invite_email(email, org["name"] if org else "a workspace", join_url(token),
                                        org_id=m["org_id"], user=user)
        if error:  # nothing went out: free the address for a later try
            await db.invite_email_locks.delete_one({"_id": lock_id, "expires_at": lock_until})
    sent = {"email_sent": error is None, "email_error": error}
    invite.update(sent)
    await db.invites.update_one({"_id": invite["_id"]}, {"$set": sent, "$unset": {"sending_since": ""}})
    await audit.record(user, "invite.created", m["org_id"], target={"invite_id": str(invite["_id"])},
                       details={"role": body.role, "email_sent": error is None})
    return _invite_out(invite, token)


@router.delete("/org/invites/{invite_id}")
async def revoke_invite(invite_id: str, user: AuthUser = Depends(get_current_user)):
    m = await require_manager(user)
    res = await db.invites.update_one({"_id": oid(invite_id), "org_id": m["org_id"], "status": "pending"},
                                      {"$set": {"status": "revoked"}})
    if not res.modified_count:
        raise HTTPException(404, "Invite not found")
    await audit.record(user, "invite.revoked", m["org_id"], target={"invite_id": invite_id})
    return {"revoked": invite_id}


async def _pending_invite(token: str, user: AuthUser) -> dict:
    await rate_limit(user.uid, "invite_code")
    # Invites made before tokens were stored hashed keep working until they expire (14 days);
    # a stored hash is never accepted as a token
    inv = await db.invites.find_one({"$or": [{"token": hash_secret(token), "token_hashed": True},
                                             {"token": token, "token_hashed": {"$ne": True}}]})
    if not inv or inv["status"] != "pending":
        raise HTTPException(404, "This invitation is no longer valid")
    if inv["expires_at"] < datetime.utcnow():
        raise HTTPException(410, "This invitation has expired — ask for a new one")
    return inv


@router.get("/invites/{token}")
async def preview_invite(token: str, user: AuthUser = Depends(get_current_user)):
    reject_api_key(user)
    inv = await _pending_invite(token, user)
    org = await db.orgs.find_one({"_id": ObjectId(inv["org_id"])})
    return {"org_name": org["name"] if org else "Workspace", "email": inv["email"], "role": inv["role"],
            "invited_by": inv.get("invited_by_name"), "email_matches": user.email_verified and (user.email or "").lower() == inv["email"],
            "email_verified": user.email_verified}


@router.post("/invites/{token}/accept")
async def accept_invite(token: str, user: AuthUser = Depends(get_current_user)):
    reject_api_key(user)
    inv = await _pending_invite(token, user)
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
    doc = {"org_id": m["org_id"], "name": body.name, "prefix": raw[:12], "key_hash": hash_secret(raw),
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
        raise HTTPException(400, "Saving keys isn't turned on for this HireCert server. Ask whoever runs it to enable workspace keys.")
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
