"""
Organizations: every user works inside one active organization.

- A personal organization is created the first time a user is seen; their
  existing jobs move into it.
- Jobs are shared by everyone in the organization (jobs.org_id).
- Members join through email invites (link always; email via Composio Gmail
  when COMPOSIO_API_KEY is set).
- Workspace API keys ("rai_...") act as the member who created them, inside
  that key's organization, always with Recruiter ("member") rights. Only
  owners and admins create them; a key stops working when its creator leaves
  or is no longer an owner or admin.
- Roles and what they may do: PERMISSIONS below.

People can belong to several workspaces and work in one at a time (users.org_id,
changed by POST /api/org/switch or by accepting an invite).
"""
import hashlib
import html
import logging
import os
import re
import secrets
from datetime import datetime, timedelta
from typing import Optional

import httpx
from bson import ObjectId
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from app import telemetry
from app.database import db
from app.services import audit
from app.services.provider_keys import key_for
from app.services.quota import quota_limit, refund_quota, start_with_carried_usage, use_quota

logger = logging.getLogger(__name__)

ROLES = ("owner", "admin", "member", "hiring_manager", "interviewer")
MANAGER_ROLES = ("owner", "admin")
# Restricted roles see only jobs whose team_uids include them
RESTRICTED_ROLES = ("hiring_manager", "interviewer")

# What each role may do with jobs and candidates (workspace management is require_manager).
# "member" is shown as "Recruiter". Restricted roles act only on jobs they are assigned to.
_VIEW = {"candidate.view", "interview.questions", "evaluation.write", "fact_check"}
_RECRUITER = _VIEW | {"job.create", "job.edit", "job.delete", "job.assign_team", "candidate.upload",
                      "candidate.delete", "candidate.export", "candidate.status", "candidate.verify", "ai.run"}
# Blind screening: turn it on/off and reveal a masked candidate. Not recruiters or API keys,
# who do the screening it protects.
_MANAGER = _RECRUITER | {"blind.manage"}
PERMISSIONS = {
    # audit.view: the workspace Activity log (app/routes/activity_routes.py)
    "owner": _MANAGER | {"audit.view"},
    "admin": _MANAGER | {"audit.view"},
    "member": _RECRUITER,
    "hiring_manager": _VIEW | {"candidate.status", "ai.run"},
    "interviewer": _VIEW,
}
API_KEY_PREFIX = "rai_"

COMPOSIO_API_URL = os.getenv("COMPOSIO_API_URL", "https://backend.composio.dev/api/v3")
# Composio user whose Gmail account is connected (and optionally which connected account)
COMPOSIO_USER_ID = os.getenv("COMPOSIO_USER_ID", "default")
COMPOSIO_GMAIL_ACCOUNT_ID = os.getenv("COMPOSIO_GMAIL_ACCOUNT_ID")
APP_URL = os.getenv("APP_URL") or os.getenv("CORS_ORIGINS", "http://localhost:3000").split(",")[0]


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def new_api_key() -> str:
    return API_KEY_PREFIX + secrets.token_urlsafe(32)


def join_url(token: str) -> str:
    return f"{APP_URL.rstrip('/')}/join/{token}"


DELETING = "This workspace is being deleted."


async def refuse_if_deleting(org_id: str) -> None:
    """409 while the workspace's deletion runs (orgs.deleting, set by org_routes before any cleanup)."""
    try:
        oid_ = ObjectId(org_id)
    except Exception:  # not an ObjectId: no such workspace record
        return
    if await db.orgs.find_one({"_id": oid_, "deleting": {"$exists": True}}, {"_id": 1}):
        raise HTTPException(status_code=409, detail=DELETING)


async def ensure_org(user, allow_deleting: bool = False) -> str:
    """The user's active organization id, creating a personal one on first use.
    409 while that workspace is being deleted, unless ``allow_deleting`` (the deletion itself)."""
    org_id = await _ensure_org(user)
    if not allow_deleting:
        await refuse_if_deleting(org_id)
    return org_id


async def _ensure_org(user) -> str:
    if getattr(user, "org_id", None):  # API keys carry their organization
        return user.org_id
    doc = await db.users.find_one({"uid": user.uid}, {"org_id": 1})
    if doc and doc.get("org_id"):
        return doc["org_id"]

    member = await db.org_members.find_one({"uid": user.uid}, sort=[("joined_at", 1)])
    if member:
        org_id = member["org_id"]
    else:
        org_id = await _personal_org(user)
        # Jobs created before organizations existed become this workspace's jobs
        await db.jobs.update_many({"owner_uid": user.uid, "org_id": {"$exists": False}}, {"$set": {"org_id": org_id}})

    await db.users.update_one({"uid": user.uid}, {"$set": {"org_id": org_id}, "$setOnInsert": {"created_at": datetime.utcnow()}}, upsert=True)
    return org_id


async def _personal_org(user) -> str:
    """Create the user's personal workspace once, even when several first requests arrive together.

    ``orgs.personal_owner_uid`` has a unique partial index (app.database): the request that loses
    the insert joins the winner's workspace. A personal workspace the user was since removed from
    gives up the marker, so a new one can be created.
    """
    label = (user.name or (user.email or "My").split("@")[0]).split(" ")[0]
    for _ in range(3):
        now = datetime.utcnow()
        try:
            org_id = str((await db.orgs.insert_one({"name": f"{label}'s workspace", "created_by": user.uid,
                                                    "created_at": now, "personal_owner_uid": user.uid})).inserted_id)
            await start_with_carried_usage(org_id, user.uid)
        except DuplicateKeyError:
            existing = await db.orgs.find_one({"personal_owner_uid": user.uid}, {"_id": 1, "created_at": 1})
            if not existing:
                continue
            org_id = str(existing["_id"])
            if not await db.org_members.find_one({"org_id": org_id, "uid": user.uid}, {"_id": 1}):
                # Being created right now (owner not added yet), or one the user was removed from
                in_flight = (existing.get("created_at") or now) > now - timedelta(minutes=1) and                     not await db.org_members.find_one({"org_id": org_id}, {"_id": 1})
                if not in_flight:
                    await db.orgs.update_one({"_id": existing["_id"], "personal_owner_uid": user.uid},
                                             {"$unset": {"personal_owner_uid": ""}})
                    continue
        try:
            await db.org_members.update_one(
                {"org_id": org_id, "uid": user.uid},
                {"$setOnInsert": {"email": (user.email or "").lower(), "name": user.name, "role": "owner", "joined_at": now}},
                upsert=True)
        except DuplicateKeyError:  # the other request added the owner first
            pass
        return org_id
    raise HTTPException(503, "Couldn't set up your workspace. Try again.")


async def membership(user, allow_deleting: bool = False) -> dict:
    """{org_id, role} for the caller; 403 if they were removed from their active org."""
    org_id = await ensure_org(user, allow_deleting)
    member = await db.org_members.find_one({"org_id": org_id, "uid": user.uid})
    if not member:
        # Removed from the org: fall back to (or create) another workspace
        await db.users.update_one({"uid": user.uid}, {"$unset": {"org_id": ""}})
        org_id = await ensure_org(user, allow_deleting)
        member = await db.org_members.find_one({"org_id": org_id, "uid": user.uid})
    return {"org_id": org_id, "role": member["role"] if member else "member"}


# Workspace verification mode (Settings > Workspace, owners/admins):
#   "all"       every upload runs the external checks (GitHub, LinkedIn, web) right away
#   "shortlist" uploads are only parsed and skill-scored; the external checks run for
#               candidates whose role match reaches the threshold with no required skill
#               missing, or when someone clicks Verify on the candidate
VERIFICATION_MODES = ("all", "shortlist")
DEFAULT_VERIFICATION = {"mode": "all", "threshold": 60}


async def verification_settings(org_id: Optional[str]) -> dict:
    """{mode, threshold} for the workspace (defaults when unset)."""
    try:
        doc = await db.orgs.find_one({"_id": ObjectId(org_id)}, {"verification": 1}) if org_id else None
    except Exception:  # not an ObjectId
        doc = None
    return {**DEFAULT_VERIFICATION, **((doc or {}).get("verification") or {})}


def can(role: str, action: str) -> bool:
    return action in PERMISSIONS.get(role, ())


async def access(user) -> dict:
    """{org_id, uid, role} for job and candidate routes. Workspace API keys always act as a member (Recruiter)."""
    if getattr(user, "provider", None) == "api_key":
        await refuse_if_deleting(user.org_id)
        return {"org_id": user.org_id, "uid": user.uid, "role": "member"}
    return {**await membership(user), "uid": user.uid}


def job_filter(acc: dict) -> dict:
    """Mongo filter for the jobs the caller may see: the workspace's, and only assigned ones for restricted roles."""
    f = {"org_id": acc["org_id"]}
    if acc["role"] in RESTRICTED_ROLES:
        f["team_uids"] = acc["uid"]
    return f


def require_action(acc: dict, action: str) -> None:
    if not can(acc["role"], action):
        raise HTTPException(status_code=403, detail=f"Your role ({role_label(acc['role'])}) can't do this")


def role_label(role: str) -> str:
    return {"member": "Recruiter", "hiring_manager": "Hiring manager"}.get(role, role.capitalize())


def reject_api_key(user) -> None:
    """Workspace API keys are for the jobs/candidates API, never for managing the workspace or joining one."""
    if getattr(user, "provider", None) == "api_key":
        raise HTTPException(status_code=403, detail="API keys can't manage workspaces; sign in instead")


async def require_manager(user) -> dict:
    reject_api_key(user)
    m = await membership(user)
    if m["role"] not in MANAGER_ROLES:
        raise HTTPException(status_code=403, detail="Only owners and admins can do this")
    return m


async def user_for_api_key(raw: str):
    """AuthUser for a workspace API key, or None if it is unknown/revoked."""
    from app.auth import AuthUser
    key = await db.api_keys.find_one({"key_hash": hash_secret(raw), "revoked_at": None})
    if not key:
        return None
    # A key stops working once its creator leaves the workspace or can no longer create keys
    creator_member = await db.org_members.find_one({"org_id": key["org_id"], "uid": key["created_by"]}, {"role": 1})
    if not creator_member or creator_member.get("role") not in MANAGER_ROLES:
        return None
    await db.api_keys.update_one({"_id": key["_id"]}, {"$set": {"last_used_at": datetime.utcnow()}})
    creator = await db.users.find_one({"uid": key["created_by"]}, {"email": 1, "name": 1}) or {}
    return AuthUser(uid=key["created_by"], email=creator.get("email"), name=creator.get("name"),
                    provider="api_key", org_id=key["org_id"], api_key_prefix=key.get("prefix"))


async def cancel_invites(org_id: str, uid: str, email: Optional[str]) -> None:
    """Pending invites a person sent, or that are addressed to them, stop working when they are removed
    or can no longer invite: otherwise an old one is a way back in."""
    mine = [{"invited_by": uid}] + ([{"email": email.lower()}] if email else [])
    await db.invites.update_many({"org_id": org_id, "status": "pending", "$or": mine}, {"$set": {"status": "revoked"}})


async def set_member_role(actor, org_id: str, member: dict, role: str, **audit_details) -> int:
    """Change a member's role, revoke their workspace API keys if the new role can't create keys,
    and record it. Returns how many keys were revoked."""
    # Not if the workspace was handed to them a moment ago: it would be left without an owner
    if not (await db.org_members.update_one({"_id": member["_id"], "role": {"$ne": "owner"}}, {"$set": {"role": role}})).matched_count:
        raise HTTPException(409, "This member's role changed or they left. Refresh and try again.")
    revoked = 0
    if role not in MANAGER_ROLES:  # only owners and admins create keys (org_routes.create_api_key)
        revoked = (await db.api_keys.update_many({"org_id": org_id, "created_by": member["uid"], "revoked_at": None},
                                                 {"$set": {"revoked_at": datetime.utcnow()}})).modified_count
        if member["role"] in MANAGER_ROLES:
            await cancel_invites(org_id, member["uid"], member.get("email"))
    await audit.record(actor, "member.role_changed", org_id, target={"uid": member["uid"]},
                       details={"from": member["role"], "to": role, "api_keys_revoked": revoked, **audit_details})
    return revoked


def email_delivery_configured() -> bool:
    return bool(key_for("composio"))


# Scheme links, www. hosts and dotted host names (example.com) in user-chosen names
_LINKISH = re.compile(r"(?i)[a-z][a-z0-9+.-]*://\S*|www\.\S*|\S+\.[a-z]{2,}\S*")


def plain_name(text: Optional[str], limit: int = 60) -> str:
    """A user-chosen name made safe to quote in an email: one line, printable, no working links, capped."""
    text = "".join(c for c in " ".join((text or "").split()) if c.isprintable())
    # Break links apart (dots, colons, slashes become spaces) so mail clients don't turn them into links
    text = " ".join(_LINKISH.sub(lambda m: re.sub(r"[.:/]+", " ", m.group()), text).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


async def send_invite_email(to: str, org_name: str, url: str, *, org_id: str, user) -> Optional[str]:
    """Send the invite through Composio's Gmail tool. Returns an error message, or None on success.

    The workspace and inviter names are user-controlled: quoted, one line, no links, capped;
    the inviter's own (verified) sign-in email is shown next to their name.
    """
    org_name = plain_name(org_name) or "a workspace"
    name = plain_name(user.name)
    sender = f"{name} ({user.email})" if name and user.email else (name or user.email or "A teammate")
    subject = f'Invitation to join "{org_name}" on HireCert'
    return await send_email(to, subject, (
        f"<p>{html.escape(sender)} invited you to join the workspace &ldquo;{html.escape(org_name)}&rdquo; on HireCert, "
        f"where your team screens and verifies candidates together.</p>"
        f'<p><a href="{html.escape(url)}">Accept the invitation</a></p>'
        f"<p style=\"color:#756e63;font-size:12px\">Sign in with {html.escape(to)} to accept. The link expires in 14 days.</p>"
    ), org_id=org_id, user=user)


async def send_email(to: str, subject: str, body_html: str, *, org_id: str, user) -> Optional[str]:
    """Send an HTML email through Composio's Gmail tool. Returns an error message, or None on success.

    ``body_html`` must already be escaped by the caller; the subject is forced onto one line.
    The sender (``user``; None for a public page) needs a verified email, and every email
    counts against the workspace's daily ``email`` quota (given back if it doesn't go out).
    """
    api_key = key_for("composio")
    if not api_key:
        return "Email sending isn't set up yet"
    try:
        await use_quota(org_id, "email", user=user)
    except HTTPException as exc:
        if exc.status_code == 403:
            return "Verify your email address to send emails from HireCert"
        if exc.status_code == 429:
            return f"Your workspace has reached its limit of {quota_limit('email')} emails per day (resets at 00:00 UTC)"
        raise
    body = {
        "user_id": COMPOSIO_USER_ID,
        "arguments": {
            "recipient_email": to,
            "subject": " ".join(subject.splitlines()),
            "is_html": True,
            "body": body_html,
        },
    }
    if COMPOSIO_GMAIL_ACCOUNT_ID:
        body["connected_account_id"] = COMPOSIO_GMAIL_ACCOUNT_ID
    try:
        async with httpx.AsyncClient(timeout=30) as http:
            resp = await http.post(f"{COMPOSIO_API_URL}/tools/execute/GMAIL_SEND_EMAIL", json=body,
                                   headers={"x-api-key": api_key})
        data = resp.json() if resp.content else {}
        if resp.status_code >= 400 or data.get("successful") is False:
            # The provider's own error is for the log; users get plain words
            logger.warning("Composio email refused: HTTP %s %s", resp.status_code,
                           str(data.get("error") or data.get("message") or "")[:300])
            telemetry.m.integration_errors.add(1, {"provider": "composio", "operation": "send_email"})
            await refund_quota(org_id, "email")
            return "The email service couldn't send this message"
        return None
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Composio email failed: %s", exc)
        telemetry.m.integration_errors.add(1, {"provider": "composio", "operation": "send_email"})
        await refund_quota(org_id, "email")
        return "Could not reach the email service"


def oid(value: str) -> ObjectId:
    try:
        return ObjectId(value)
    except Exception:
        raise HTTPException(status_code=404, detail="Not found")


if __name__ == "__main__":
    k = new_api_key()
    assert k.startswith("rai_") and len(k) > 40 and hash_secret(k) == hash_secret(k) and hash_secret(k) != hash_secret(k + "x")
    assert join_url("abc").endswith("/join/abc")
    assert can("member", "job.create") and not can("interviewer", "candidate.status") and can("hiring_manager", "ai.run")
    assert job_filter({"org_id": "o", "uid": "u", "role": "interviewer"}) == {"org_id": "o", "team_uids": "u"}
    print("org self-check OK")
