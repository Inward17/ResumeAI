"""
Every change of an application's status goes through here, so the Reports page
can measure time in stage, and the dossier can show who decided: each change appends
{status, at, by, source} to ``applications.status_history`` (the newest HISTORY_LIMIT
entries are kept) and writes an audit event. ``source`` is "human" (a person chose it),
"ai" (an AI assistant through MCP) or "system" (automatic: a new application, an
evaluation or booked interview moving the candidate to Interview, API-key automation).

Applications created before this existed have no history; reports fall back to
their timestamps and say the data is partial. Their first change also records the
status they had, marked ``legacy``, so reports keep treating them as partial.
"""
from datetime import datetime

from app.auth import AuthUser
from app.database import db
from app.org import access, can
from app.services import audit

HISTORY_LIMIT = 50
# Blind screening (services/blind.py): a person's first move to one of these records the identity reveal
REVEAL_STATUSES = {"interview", "offer", "hired"}


def reveals_identity(actor) -> bool:
    """Only a person signed in to the app can reveal a masked candidate. API keys (MCP included)
    and automatic moves ("system", e.g. a candidate booking through a scheduling link) can't:
    the candidate stays masked until a person moves or reveals them."""
    return not isinstance(actor, str) and actor is not None and getattr(actor, "provider", None) != "api_key"


def history_entry(status: str, by: str | None, at: datetime | None = None, source: str = "system") -> dict:
    return {"status": status, "at": at or datetime.utcnow(), "by": by, "source": source}


def push_entry(entry: dict) -> dict:
    """The $push clause that appends ``entry`` and keeps the history bounded."""
    return {"status_history": {"$each": [entry], "$slice": -HISTORY_LIMIT}}


async def set_status(job_id: str, candidate_id: str, status: str, actor, *, source: str,
                     only_from: list | None = None) -> tuple[bool, bool]:
    """Set the application's status and record the change. Returns (found, changed).

    ``actor`` is the AuthUser who caused it, or "system" when no one did (a candidate
    booking through a scheduling link). An unchanged status is not recorded again.
    ``only_from`` limits the change to applications currently in one of those statuses.
    """
    now = datetime.utcnow()
    by = getattr(actor, "uid", None)
    current = {"$nin": [status]} if only_from is None else {"$in": [s for s in only_from if s != status]}
    before = await db.applications.find_one_and_update(
        {"job_id": job_id, "candidate_id": candidate_id, "status": current},
        {"$set": {"status": status, "updated_at": now}, "$push": push_entry(history_entry(status, by, now, source))},
        projection={"status": 1, "updated_at": 1, "application_date": 1, "status_history": 1},
    )
    if before:
        if status.strip().lower() in REVEAL_STATUSES and reveals_identity(actor):
            await db.applications.update_one(
                {"_id": before["_id"], "identity_revealed": None},
                {"$set": {"identity_revealed": {"by": by, "at": now, "reason": f"Moved to {status}"}}})
        elif status in EARLY_STATUSES:
            # Back to screening: a name shown only because of the move to Interview is hidden again
            # (an owner's or admin's own "Reveal identity" stays)
            await db.applications.update_one(
                {"_id": before["_id"], "identity_revealed.reason": {"$regex": "^Moved to "}},
                {"$unset": {"identity_revealed": ""}})
        if not before.get("status_history") and before.get("status"):
            # Predates status tracking: keep the stage it had reached, marked legacy so
            # reports still know the earlier history is missing
            legacy = {**history_entry(before["status"], None, before.get("updated_at") or before.get("application_date") or now),
                      "legacy": True, "source": None}
            await db.applications.update_one({"_id": before["_id"]},
                                             {"$push": {"status_history": {"$each": [legacy], "$position": 0}}})
        await audit.record(actor or "system", "candidate.status_changed",
                           target={"job_id": job_id, "candidate_id": candidate_id},
                           details={"from": before.get("status"), "to": status, "source": source})
        return True, True
    found = await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id}, {"_id": 1})
    return bool(found), False


# Statuses (old spellings included) that move to "Interview" once an evaluation is submitted
EARLY_STATUSES = ["Under Review", "Shortlisted", "New", "Reviewing", "Pending Review", "new", "shortlisted", None]


async def move_to_interview(job_id: str, candidate_id: str, user: AuthUser) -> bool:
    """After an evaluation or scorecard: move an early-stage candidate to Interview, but only
    for callers whose role may change the stage (candidate.status). Others (interviewers) just
    record their evaluation; the stage, and blind-screening masking with it, stays as it is."""
    if not can((await access(user))["role"], "candidate.status"):
        return False
    _, moved = await set_status(job_id, candidate_id, "Interview", user, source="system", only_from=EARLY_STATUSES)
    return moved
