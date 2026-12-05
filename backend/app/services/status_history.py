"""
Every change of an application's status goes through here, so the Reports page
can measure time in stage: each change appends {status, at, by} to
``applications.status_history`` (the newest HISTORY_LIMIT entries are kept).

Applications created before this existed have no history; reports fall back to
their timestamps and say the data is partial. Their first change also records the
status they had, marked ``legacy``, so reports keep treating them as partial.
"""
from datetime import datetime

from app.database import db

HISTORY_LIMIT = 50
# Blind screening (services/blind.py): the first move to one of these records the identity reveal
REVEAL_STATUSES = {"interview", "offer", "hired"}


def history_entry(status: str, by: str | None, at: datetime | None = None) -> dict:
    return {"status": status, "at": at or datetime.utcnow(), "by": by}


def push_entry(entry: dict) -> dict:
    """The $push clause that appends ``entry`` and keeps the history bounded."""
    return {"status_history": {"$each": [entry], "$slice": -HISTORY_LIMIT}}


async def set_status(job_id: str, candidate_id: str, status: str, by: str | None, only_from: list | None = None) -> tuple[bool, bool]:
    """Set the application's status and record the change. Returns (found, changed).

    An unchanged status is not recorded again. ``only_from`` limits the change to
    applications currently in one of those statuses.
    """
    now = datetime.utcnow()
    current = {"$nin": [status]} if only_from is None else {"$in": [s for s in only_from if s != status]}
    before = await db.applications.find_one_and_update(
        {"job_id": job_id, "candidate_id": candidate_id, "status": current},
        {"$set": {"status": status, "updated_at": now}, "$push": push_entry(history_entry(status, by, now))},
        projection={"status": 1, "updated_at": 1, "application_date": 1, "status_history": 1},
    )
    if before:
        if status.strip().lower() in REVEAL_STATUSES:
            await db.applications.update_one(
                {"_id": before["_id"], "identity_revealed": None},
                {"$set": {"identity_revealed": {"by": by, "at": now, "reason": f"Moved to {status}"}}})
        if not before.get("status_history") and before.get("status"):
            # Predates status tracking: keep the stage it had reached, marked legacy so
            # reports still know the earlier history is missing
            legacy = {**history_entry(before["status"], None, before.get("updated_at") or before.get("application_date") or now),
                      "legacy": True}
            await db.applications.update_one({"_id": before["_id"]},
                                             {"$push": {"status_history": {"$each": [legacy], "$position": 0}}})
        return True, True
    found = await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id}, {"_id": 1})
    return bool(found), False
