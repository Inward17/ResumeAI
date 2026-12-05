"""
Workspace audit log: an append-only record of who did what, kept in ``audit_events``.

    await audit.record(user, "job.deleted", org_id, target={"job_id": ...}, details={...})

``actor`` is the signed-in AuthUser (a person, or a workspace API key, recorded as
"api_key:<prefix>"), or "system" / "ai" for automatic steps. Events hold ids and
names only, never resume text or contact details (no email addresses, not even
members' or invitees'): candidates, members and invites are looked up by id when
the log is read (app.routes.activity_routes), so removing them leaves only the id here.

record() is awaited, not fired and forgotten: the event is written after the change
and before the response goes out (a background task could be lost on shutdown), and
it costs one insert. It never raises: a failed write is logged and the request carries
on. So this is best-effort activity history, not a guaranteed or tamper-proof
compliance record: a change can succeed with its event missing, and anyone with
database access can edit events.

Nothing in the app updates or deletes events; they expire after
AUDIT_RETENTION_DAYS (default 730, two years; 0 keeps them forever).
"""
import contextvars
import logging
import os
from datetime import datetime

from bson import ObjectId
from pymongo.errors import OperationFailure, PyMongoError

from app.database import db

logger = logging.getLogger(__name__)

RETENTION_DAYS = int(os.getenv("AUDIT_RETENTION_DAYS", "730"))
TTL_INDEX = "audit_ttl"

# Set per request by the middleware in app.main; also sent back as X-Request-ID
request_id = contextvars.ContextVar("audit_request_id", default=None)

# Kinds of actor that aren't a person
AUTOMATIC = ("system", "ai")


def source_for(user) -> str:
    """How a status change was decided: "ai" through MCP (an AI assistant), "system" for other
    API-key automation, "human" for a person in the app."""
    if getattr(user, "via", None) == "mcp":
        return "ai"
    return "system" if getattr(user, "provider", None) == "api_key" else "human"


async def _actor(actor, org_id: str) -> dict:
    if isinstance(actor, str):
        return {"type": actor if actor in AUTOMATIC else "system", "label": actor}
    if getattr(actor, "provider", None) == "api_key":
        prefix = getattr(actor, "api_key_prefix", None) or "?"
        # Keys always act as Recruiter (app.org.access)
        return {"type": "api_key", "uid": actor.uid, "name": actor.name, "role": "member",
                "key_prefix": prefix, "via": getattr(actor, "via", None), "label": f"api_key:{prefix}"}
    member = await db.org_members.find_one({"org_id": org_id, "uid": actor.uid}, {"role": 1, "name": 1}) or {}
    name = actor.name or member.get("name")
    # No email: it is resolved from the member list when the log is read
    return {"type": "user", "uid": actor.uid, "name": name, "role": member.get("role"), "label": name or actor.uid}


async def record(actor, action: str, org_id: str | None = None, *, target: dict | None = None,
                 details: dict | None = None) -> None:
    """Append one event. ``org_id`` may be left out when ``target`` has a job_id. Never raises."""
    try:
        target = {k: v for k, v in (target or {}).items() if v is not None}
        if not org_id and target.get("job_id"):
            job = await db.jobs.find_one({"_id": ObjectId(target["job_id"])}, {"org_id": 1})
            org_id = (job or {}).get("org_id")
        if not org_id:
            logger.warning("Audit event %s has no workspace; not recorded", action)
            return
        await db.audit_events.insert_one({
            "org_id": org_id, "at": datetime.utcnow(), "actor": await _actor(actor, org_id),
            "action": action, "target": target, "details": details or {}, "request_id": request_id.get(),
        })
    except Exception:  # an audit failure must never break the request
        logger.exception("Could not record audit event %s", action)


async def ensure_retention() -> None:
    """TTL index on ``at`` matching AUDIT_RETENTION_DAYS; changing the setting updates the index."""
    coll = db.audit_events
    try:
        if RETENTION_DAYS <= 0:
            if TTL_INDEX in await coll.index_information():
                await coll.drop_index(TTL_INDEX)
            return
        seconds = RETENTION_DAYS * 86400
        try:
            await coll.create_index("at", name=TTL_INDEX, expireAfterSeconds=seconds)
        except OperationFailure:  # exists with another expiry
            await db.command("collMod", "audit_events", index={"name": TTL_INDEX, "expireAfterSeconds": seconds})
    except PyMongoError as exc:
        logger.warning("Could not set audit retention: %s", exc)
