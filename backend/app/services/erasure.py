"""
Candidate removal (DELETE /api/v1/jobs/{job}/candidates/{candidate}) and the writers it races with.

One guard per application, kept on the application document itself so every check-and-set is
a single atomic update:

- ``removing``: set by the removal while it runs. Booking won't start, and evaluation and
  scorecard writes are refused, while it is set.
- ``booking``: set around every calendar change for the candidate (booking, self-scheduling
  link, reschedule, cancel, a candidate's pick; ``booking()``). Removal won't start while it is set.

Both expire after LEASE_SECONDS, so a crashed request can't block the candidate for good. The
removal is fenced: it re-checks and renews its lease before acting (``renew_removal``) and deletes
the application only while the lease is still its own (``owned``), so a removal whose lease
expired and was taken over stops instead of deleting.
Writers that check first and upsert later (evaluations, scorecards) re-check after writing and
undo the record only if they inserted it while a removal ran (``undo_if_removed``); an existing
record they updated is left for the removal to delete, or to keep if the removal is refused.

Retention (app.services.retention) removes and anonymises under the same removal lease, with
``expect`` (the revision it checked) added to the fenced filters. Once anonymisation starts the
application is no longer ``active``, so a write that lands on it is scrubbed again (``undo_if_removed``).

Workspace deletion (org_routes.check_workspace_erasable) takes the removal lease on all the
workspace's applications at once (``start_workspace_removal``), so no booking starts while it runs.

Resume files that can't be deleted are kept in ``file_cleanup`` (absolute path, or ``r2:`` + object key) and
retried by every removal and by the task dispatcher's periodic sweep. A calendar event a booking
created but couldn't record or take back is kept in ``calendar_tombstones`` with its interview id
and retried by the same sweep (``retry_unsaved_events``).
"""
import asyncio
import logging
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from fastapi import HTTPException

from app.database import db
from app.services import object_store

logger = logging.getLogger(__name__)

LEASE_SECONDS = 300


def _stale() -> datetime:
    return datetime.utcnow() - timedelta(seconds=LEASE_SECONDS)


def _free(field: str) -> dict:
    return {"$or": [{field: {"$exists": False}}, {f"{field}.at": {"$lt": _stale()}}]}


def active(job_id: str, candidate_id: str) -> dict:
    """Filter for an application that exists, is not being removed (a removal lease left by a crash expires)
    and has not been anonymised by retention."""
    return {"job_id": job_id, "candidate_id": candidate_id, "$and": [_free("removing")],
            "anonymize_pending": None, "anonymized_at": None}


async def require_active(job_id: str, candidate_id: str, projection: dict | None = None) -> dict:
    app = await db.applications.find_one(active(job_id, candidate_id), projection or {"_id": 1})
    if not app:
        # 404 so other workspaces' candidate ids aren't revealed
        raise HTTPException(404, "Candidate not found")
    return app


async def undo_if_removed(job_id: str, candidate_id: str, collection: str, result) -> None:
    """After an upsert (``result`` is its UpdateResult): if it inserted a record while a removal ran,
    delete that record. If retention anonymised the application, scrub any updated personal data.
    Other updates stay until the removal succeeds, so a refused removal preserves them."""
    if await db.applications.find_one(active(job_id, candidate_id), {"_id": 1}):
        return
    if result.upserted_id is not None:
        await db[collection].delete_one({"_id": result.upserted_id})
    app = await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id},
                                         {"anonymize_pending": 1, "anonymized_at": 1})
    if app and (app.get("anonymize_pending") or app.get("anonymized_at")):
        # Anonymised (or being anonymised) by retention: an update to an existing record can't
        # stay either, so strip it again
        from app.services import retention
        await retention.scrub_records(job_id, candidate_id)
        raise HTTPException(409, "This candidate's personal data was removed under the workspace's retention "
                                 "policy, so this wasn't saved.")
    if result.upserted_id is None:
        return
    if app:
        raise HTTPException(409, "This candidate is being removed right now, so this wasn't saved.")
    raise HTTPException(404, "Candidate not found")


CHANGED = "This candidate changed since the retention check."


async def start_removal(job_id: str, candidate_id: str, by: str, expect: dict | None = None) -> str | None:
    """Take the removal lease. Returns its token, None if there is no application; 409 while busy.

    ``expect``: conditions the application must still meet (retention's revision); 409 if it doesn't."""
    lease = {"at": datetime.utcnow(), "by": by, "token": secrets.token_hex(8)}
    got = await db.applications.find_one_and_update(
        {"job_id": job_id, "candidate_id": candidate_id,
         "$and": [_free("removing"), _free("booking"), expect or {}]},
        {"$set": {"removing": lease}}, projection={"_id": 1})
    if got:
        return lease["token"]
    app = await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id}, {"removing": 1})
    if not app:
        return None
    if expect and not await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id, "$and": [expect]},
                                                     {"_id": 1}):
        raise HTTPException(409, CHANGED)
    if app.get("removing"):
        raise HTTPException(409, "This candidate is already being removed.")
    raise HTTPException(409, "An interview for this candidate is being booked right now. Try again in a moment.")


LOST_LEASE = ("Removing this candidate took too long and another change to them started meanwhile, "
              "so the removal stopped. Try again.")


def owned(job_id: str, candidate_id: str, token: str) -> dict:
    """Filter for the application while this removal still holds its lease: same token, not expired,
    and no booking took the application over after the lease expired."""
    return {"job_id": job_id, "candidate_id": candidate_id, "removing.token": token,
            "removing.at": {"$gte": _stale()}, "$and": [_free("booking")]}


async def renew_removal(job_id: str, candidate_id: str, token: str) -> None:
    """Extend the removal lease if it is still ours; 409 (the removal must stop) if it isn't."""
    got = await db.applications.update_one(owned(job_id, candidate_id, token),
                                           {"$set": {"removing.at": datetime.utcnow()}})
    if not got.matched_count:
        raise HTTPException(409, LOST_LEASE)


async def end_removal(job_id: str, candidate_id: str, token: str) -> None:
    """Give the lease back when the removal is refused or fails part-way."""
    await db.applications.update_one({"job_id": job_id, "candidate_id": candidate_id, "removing.token": token},
                                     {"$unset": {"removing": ""}})


async def start_booking(job_id: str, candidate_id: str) -> str:
    """Take the booking lease; 404 if the application is inactive, 409 if another booking runs."""
    token = secrets.token_hex(8)
    got = await db.applications.find_one_and_update(
        {**active(job_id, candidate_id), "$and": [_free("removing"), _free("booking")]},
        {"$set": {"booking": {"at": datetime.utcnow(), "token": token}}}, projection={"_id": 1})
    if got:
        return token
    await require_active(job_id, candidate_id)
    raise HTTPException(409, "Another interview for this candidate is being booked right now. Try again in a moment.")


async def end_booking(job_id: str, candidate_id: str, token: str) -> None:
    await db.applications.update_one({"job_id": job_id, "candidate_id": candidate_id, "booking.token": token},
                                     {"$unset": {"booking": ""}})


@asynccontextmanager
async def booking(job_id: str, candidate_id: str):
    """Hold the booking lease around a calendar change (book, link, reschedule, cancel, pick)."""
    token = await start_booking(job_id, candidate_id)
    try:
        yield
    finally:
        await end_booking(job_id, candidate_id, token)


async def start_workspace_removal(job_ids: list, by: str, token: str) -> str:
    """Take the removal lease on every application of these jobs (workspace deletion), so no booking
    can start on them; 409, holding nothing, if a booking or a candidate removal holds one.
    ``token`` is the deletion's own (orgs.deleting.token): a resumed deletion renews its leases."""
    lease = {"at": datetime.utcnow(), "by": by, "token": token}
    scope = {"job_id": {"$in": job_ids}}
    await db.applications.update_many(
        {**scope, "$and": [{"$or": [*_free("removing")["$or"], {"removing.token": token}]}, _free("booking")]},
        {"$set": {"removing": lease}})
    if await db.applications.find_one({**scope, "removing.token": {"$ne": lease["token"]}}, {"_id": 1}):
        await end_workspace_removal(job_ids, lease["token"])
        raise HTTPException(409, "An interview is being booked or a candidate removed right now. "
                                 "Try again in a moment.")
    return lease["token"]


async def end_workspace_removal(job_ids: list, token: str) -> None:
    await db.applications.update_many({"job_id": {"$in": job_ids}, "removing.token": token},
                                      {"$unset": {"removing": ""}})


# ── Files ───────────────────────────────────────────────────────────────

def _unlink(path: str) -> bool:
    """True once the file is gone (a missing file counts)."""
    try:
        os.remove(path)
        return True
    except FileNotFoundError:
        return True
    except OSError as e:
        logger.warning("Could not delete a stored resume file: %s", type(e).__name__)
        return False


R2_PREFIX = "r2:"
REMOVE_CONCURRENCY = 10  # files deleted at the same time (one request to R2 each)


async def _delete_file(path: str) -> bool:
    """True once the file on disk, or the object in R2 (``r2:<key>``), is gone."""
    if not path.startswith(R2_PREFIX):
        return await asyncio.to_thread(_unlink, path)
    try:
        await object_store.delete(path[len(R2_PREFIX):])
        return True
    except object_store.StorageError as e:
        logger.warning("Could not delete a stored resume file: %s", e)
        return False


async def remove_files(paths: list) -> int:
    """Delete files; the ones that can't be deleted are kept in ``file_cleanup`` for retry. Returns how many are pending."""
    slots = asyncio.Semaphore(REMOVE_CONCURRENCY)

    async def remove(path: str) -> int:
        async with slots:
            if await _delete_file(path):
                return 0
            await db.file_cleanup.update_one({"path": path}, {"$setOnInsert": {"created_at": datetime.utcnow()},
                                                              "$set": {"last_try": datetime.utcnow()},
                                                              "$inc": {"attempts": 1}}, upsert=True)
            return 1

    return sum(await asyncio.gather(*(remove(p) for p in dict.fromkeys(p for p in paths if p))))


async def retry_file_cleanup(limit: int = 100) -> int:
    """Retry files that couldn't be deleted earlier. Returns how many are still pending."""
    left = 0
    r2_down = False  # one failed request is enough to know; don't wait for the others to time out
    async for doc in db.file_cleanup.find({}, {"path": 1}).sort("last_try", 1).limit(limit):
        in_r2 = doc["path"].startswith(R2_PREFIX)
        if in_r2 and r2_down:
            left += 1
            continue
        if await _delete_file(doc["path"]):
            await db.file_cleanup.delete_one({"_id": doc["_id"]})
        else:
            left += 1
            r2_down = r2_down or in_r2
            await db.file_cleanup.update_one({"_id": doc["_id"]}, {"$set": {"last_try": datetime.utcnow()},
                                                                   "$inc": {"attempts": 1}})
    return left


# ── Calendar events left behind ─────────────────────────────────────────

LIVE_EVENT = {"history": {"$elemMatch": {"action": "cancelled", "calendar_event_deleted": False}}}


async def keep_calendar_tombstones(query: dict) -> int:
    """Interviews cancelled while their event couldn't be deleted (organizer's calendar disconnected):
    keep what's needed to find and delete the event, without the candidate's details."""
    kept = 0
    async for iv in db.interviews.find({**query, **LIVE_EVENT}):
        await db.calendar_tombstones.update_one(
            {"provider_event_id": iv.get("provider_event_id"), "org_id": iv.get("org_id")},
            {"$setOnInsert": {k: iv.get(k) for k in ("org_id", "organizer_uid", "organizer_name", "provider",
                                                      "provider_account", "provider_event_id", "start", "end")}
             | {"created_at": datetime.utcnow(), "reason": "candidate_removed"}},
            upsert=True)
        kept += 1
    return kept


# ── Calendar events a booking created but couldn't record ──────────────

UNSAVED_GRACE_SECONDS = 60  # let a write still in flight land before deciding
UNSAVED_MAX_BACKOFF_SECONDS = 6 * 3600


def _next_try(attempts: int) -> datetime:
    """Exponential backoff after a failed cleanup: 2, 4, 8 ... minutes, at most 6 hours."""
    return datetime.utcnow() + timedelta(seconds=min(UNSAVED_MAX_BACKOFF_SECONDS, 60 * 2 ** max(attempts, 1)))


async def keep_unsaved_event(iv: dict, conn: dict, event_id: str, reason: str) -> None:
    """A booking created this event but it isn't known to be recorded, and it couldn't be deleted.
    Keep it for ``retry_unsaved_events``; never raises (the caller is already failing)."""
    try:
        await db.calendar_tombstones.update_one(
            {"provider_event_id": event_id, "org_id": iv.get("org_id")},
            {"$setOnInsert": {"interview_id": str(iv["_id"]), "org_id": iv.get("org_id"),
                              "organizer_uid": iv.get("organizer_uid"), "provider": conn.get("provider"),
                              "provider_account": conn.get("email"), "provider_event_id": event_id,
                              "reason": reason, "created_at": datetime.utcnow(), "attempts": 0,
                              "next_try_at": datetime.utcnow() + timedelta(seconds=UNSAVED_GRACE_SECONDS)}},
            upsert=True)
    except Exception:
        logger.error("Interview %s: calendar event %s (%s) needs cleanup and couldn't be recorded (%s)",
                     iv.get("_id"), event_id, conn.get("provider"), reason)


async def retry_unsaved_events(limit: int = 50) -> int:
    """For each kept booking event: if its interview is scheduled with this event, the booking is valid and
    the item goes; otherwise the event is deleted, then the item goes. Returns how many are still pending."""
    from bson import ObjectId
    from app.services import integrations, scheduling
    left = 0
    now = datetime.utcnow()
    # Due items, earliest first, so a backlog that keeps failing (backed off) can't starve newer ones.
    # Items from before next_try_at existed sort first and fall back to the creation grace period.
    due = {"interview_id": {"$exists": True}, "$or": [
        {"next_try_at": {"$lte": now}},
        {"next_try_at": {"$exists": False}, "created_at": {"$lt": now - timedelta(seconds=UNSAVED_GRACE_SECONDS)}}]}
    async for item in db.calendar_tombstones.find(due).sort("next_try_at", 1).limit(limit):
        iv = await db.interviews.find_one({"_id": ObjectId(item["interview_id"])}, {"status": 1, "provider_event_id": 1})
        if iv and iv.get("status") == "scheduled" and iv.get("provider_event_id") == item["provider_event_id"]:
            await db.calendar_tombstones.delete_one({"_id": item["_id"]})
            continue
        conn = await integrations.calendar_connection(item["organizer_uid"], item["org_id"], item.get("provider"))
        if conn and (not item.get("provider_account") or conn.get("email") == item["provider_account"]):
            try:
                await scheduling.cancel_event(conn, item["provider_event_id"])
                await db.calendar_tombstones.delete_one({"_id": item["_id"]})
                continue
            except integrations.ProviderError as exc:
                if "HTTP 404" in str(exc) or "HTTP 410" in str(exc):  # already gone
                    await db.calendar_tombstones.delete_one({"_id": item["_id"]})
                    continue
        # Calendar not connected any more, or the provider refused: try again on the next sweep
        left += 1
        attempts = item.get("attempts", 0) + 1
        await db.calendar_tombstones.update_one({"_id": item["_id"]}, {"$set": {
            "last_try": datetime.utcnow(), "attempts": attempts, "next_try_at": _next_try(attempts)}})
    return left
