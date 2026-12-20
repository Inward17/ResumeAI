"""
Removing a candidate from a job, and purging a person's data once they are in no job.
"""
from datetime import datetime
from fastapi import HTTPException
from app.auth import AuthUser
from app.database import db
from app.services.task_queue import IN_PROGRESS_STATUSES
from app.services import erasure, scheduling
from app.services import audit
from app.services import app_resume
from app.services.resume_pipeline import delete_stored_uploads, delete_task_files, drop_verification


IN_FLIGHT = ["queued", *IN_PROGRESS_STATUSES]


def tasks_of(candidate_id: str, **extra) -> dict:
    """Tasks that produced or belong to this candidate (resume tasks and attached cover letters)."""
    return {"$or": [{"task_id": candidate_id}, {"resolved_candidate_id": candidate_id}], **extra}


async def upcoming_interview(job_id: str, candidate_id: str):
    """An interview being booked or booked for the future: it has a calendar event and an invited candidate.
    A booking claim abandoned by a crashed attempt (older than BOOKING_CLAIM_TIMEOUT) doesn't count."""
    return await db.interviews.find_one({"job_id": job_id, "candidate_id": candidate_id, "$or": [
        {"status": "booking", "booking_started_at": {"$gte": scheduling.claim_cutoff()}},
        {"status": "scheduled", "end": {"$gte": datetime.utcnow()}}]}, {"_id": 1})


_UPCOMING_MSG = ("This candidate has an upcoming interview. Cancel it on the Interviews page first, so the "
                 "calendar event is removed and the candidate is told, then remove the candidate.")


async def remove_candidate(job_id: str, candidate_id: str, org_id: str | None, expect: dict | None = None,
                           *, actor: AuthUser | None = None) -> dict:
    """The removal behind DELETE .../candidates/{id}; retention policies (app.services.retention) use it too.

    ``expect``: extra conditions the application must still meet (retention's revision); 409 if it doesn't.
    """
    await erasure.retry_file_cleanup()  # files an earlier removal couldn't delete
    pair = {"job_id": job_id, "candidate_id": candidate_id}
    if await db.tasks.find_one(tasks_of(candidate_id, job_id=job_id, status={"$in": IN_FLIGHT}), {"_id": 1}):
        raise HTTPException(409, "This resume is still being screened. Try again when it has finished.")
    # None when there is no application (a retry of a removal that stopped part-way)
    token = await erasure.start_removal(job_id, candidate_id, actor.uid if actor else "retention", expect=expect)
    if expect and not token:
        raise HTTPException(409, erasure.CHANGED)
    try:
        removed, purged, pending, kept = await _remove(org_id, job_id, candidate_id, pair, token, expect)
    except BaseException:
        if token:
            await erasure.end_removal(job_id, candidate_id, token)
        raise
    print(f"[DELETE] Candidate {candidate_id} removed from job {job_id} (purged={purged}, files pending={pending}): {removed}")
    details = {"candidate_purged": purged and not pending, "removed": removed}
    if actor is None:
        details["reason"] = "retention"
    await audit.record(actor or "system", "candidate.deleted", org_id,
                       target={"job_id": job_id, "candidate_id": candidate_id}, details=details)
    return {"status": "deleted", "candidate_purged": purged and not pending, "removed": removed,
            "files_pending_cleanup": pending, "calendar_events_left": kept}


async def _remove(org_id: str | None, job_id: str, candidate_id: str, pair: dict,
                  token: str | None, expect: dict | None) -> tuple:
    if token:  # fenced: stop if our lease expired and something else took the application over
        await erasure.renew_removal(job_id, candidate_id, token)
    if await upcoming_interview(job_id, candidate_id):
        raise HTTPException(409, _UPCOMING_MSG)
    # Close open self-scheduling links first, so no pick can book once we've looked;
    # then look again in case a pick claimed its link in between. Signed-in bookings
    # can't start: they need the application's booking lease, which the removal lease excludes.
    await db.interviews.update_many({"$and": [pair, {"$or": [{"status": "proposed"}, scheduling.stuck_booking()]}]},
                                    {"$set": {"status": "cancelled"}, "$unset": {"token_hash": ""}})
    if await upcoming_interview(job_id, candidate_id):
        raise HTTPException(409, _UPCOMING_MSG)

    # Remove the application only while the lease and retention revision match.
    query = erasure.owned(job_id, candidate_id, token) if token else pair
    if expect:
        query = {"$and": [query, expect]}
    removed = {"applications": (await db.applications.delete_one(query)).deleted_count}
    if not removed["applications"]:
        if expect:
            raise HTTPException(409, erasure.CHANGED)
        if token:
            raise HTTPException(409, erasure.LOST_LEASE)
    removed["evaluations"] = (await db.evaluations.delete_many(pair)).deleted_count
    removed["scorecards"] = (await db.scorecards.delete_many(pair)).deleted_count
    # Past and cancelled interviews; upcoming ones were refused above. A cancelled one whose
    # calendar event couldn't be deleted leaves a tombstone without the candidate's details.
    kept = await erasure.keep_calendar_tombstones(pair)
    removed["interviews"] = (await db.interviews.delete_many(pair)).deleted_count
    tasks = tasks_of(candidate_id, job_id=job_id)
    pending = await delete_task_files(tasks)
    removed["tasks"] = (await db.tasks.delete_many(tasks)).deleted_count

    purged, more, purge_pending = await purge_unused_candidate(candidate_id, org_id, bool(removed["applications"]))
    removed["tasks"] += more.pop("tasks")
    removed.update(more)
    pending += purge_pending

    if not any(removed.values()) and not pending:
        raise HTTPException(404, "Candidate not found")
    return removed, purged, pending, kept


async def purge_unused_candidate(candidate_id: str, org_id: str | None, removed_application: bool) -> tuple:
    """Purge a person once no job holds them: candidate record (resume, project reviews), resume
    file, verification data (coding profiles, portfolios) and their remaining tasks (cover letters).

    Only a candidate of this workspace (or one whose application the caller just removed), and
    not while any job still has an application for them or is screening them. Applications under
    a removal or booking lease still exist, so those candidates are left to that removal.
    Used by candidate removal, job deletion and scripts/purge_orphan_candidates.py.
    Returns (purged, removed counts, files pending cleanup).
    """
    removed = {"tasks": 0, "candidates": 0, "verification_data": 0}
    candidate = await db.candidates.find_one({"candidate_id": candidate_id}, {"org_id": 1, "filename": 1})
    purged = bool(
        candidate
        and (removed_application or candidate.get("org_id") == org_id)
        and not await db.applications.find_one({"candidate_id": candidate_id}, {"_id": 1})
        and not await db.tasks.find_one(tasks_of(candidate_id, status={"$in": IN_FLIGHT}), {"_id": 1})
    )
    pending = 0
    if purged:
        if candidate.get("filename"):
            pending += await delete_stored_uploads([candidate["filename"]])
        others = tasks_of(candidate_id)  # finished tasks in jobs it was removed from earlier
        pending += await delete_task_files(others)
        removed["tasks"] = (await db.tasks.delete_many(others)).deleted_count
        removed["candidates"] = (await db.candidates.delete_many({"candidate_id": candidate_id})).deleted_count
        removed["verification_data"] = await drop_verification(candidate_id)
    elif candidate and removed_application:
        # Results for resume versions no remaining application has go with the removed application
        person = await db.candidates.find_one({"candidate_id": candidate_id})
        left = [app_resume.version(app_resume.overlay(person, a))
                async for a in db.applications.find({"candidate_id": candidate_id}, {"resume": 1})]
        removed["verification_data"] = (await db.verification_data.delete_many(
            {**app_resume.of_candidate(candidate_id), "resumeVersion": {"$exists": True, "$nin": left}})).deleted_count
    return purged, removed, pending
