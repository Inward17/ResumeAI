"""
Deleting a job: its pipeline, files and the candidates who are in no other job.

The cleanup is recorded in job_cleanups first, so an interrupted deletion can be finished by running it again.
"""
import asyncio
import secrets
from datetime import datetime
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError
from app.auth import AuthUser
from app.database import db
from app.org import reject_api_key
from app.services import audit, erasure, scheduling
from app.services.candidate_removal import purge_unused_candidate
from app.services.resume_pipeline import delete_task_files


PURGE_CONCURRENCY = 10  # candidates purged at the same time


async def remove_job(job: dict, job_id: str, user: AuthUser) -> int:
    """A person deleting a job (jobs page, or removing the sample data): erase it and record job.deleted."""
    reject_api_key(user)  # erases the job's whole pipeline: a signed-in person, not an integration
    if job.get("_id") is not None:
        # The removal lease on every application, so no interview is booked while we look and delete
        token = secrets.token_hex(8)
        await erasure.start_workspace_removal([job_id], user.uid, token)
        if await db.interviews.find_one({"job_id": job_id, **scheduling.upcoming()}, {"_id": 1}):
            await erasure.end_workspace_removal([job_id], token)
            raise HTTPException(409, "This job has upcoming interviews. Cancel them on the Interviews page first, so the "
                                     "calendar events are removed and the candidates are told.")
    purged = await erase_job(job, job_id)
    await audit.record(user, "job.deleted", job.get("org_id"), target={"job_id": job_id},
                       details={"job_title": job.get("job_title"), "candidates_purged": purged})
    return purged


async def erase_job(job: dict, job_id: str | None = None) -> int:
    """Delete a job, its pipeline and the candidates who are in no other job. Returns how many were purged.

    ``job["_id"]`` None: the job record is already gone and only its recorded cleanup is finished."""
    job_id = job_id or str(job["_id"])
    if job.get("_id") is not None:
        await start_job_cleanup(job_id, job)
        # The job goes first, so workers stop saving to it (_create_application raises JobDeleted)
        await db.jobs.delete_one({"_id": job["_id"]})
    return await finish_job_cleanup(job_id)


async def start_job_cleanup(job_id: str, job: dict) -> None:
    """Record what deleting the job must clean up, before anything is deleted."""
    update = {"$setOnInsert": {"org_id": job.get("org_id"), "job_title": job.get("job_title"),
                               "started_at": datetime.utcnow()},
              "$addToSet": {"candidate_ids": {"$each": await db.applications.distinct("candidate_id", {"job_id": job_id})}}}
    try:
        await db.job_cleanups.update_one({"job_id": job_id}, update, upsert=True)
    except DuplicateKeyError:  # a second delete of the same job inserted it first
        await db.job_cleanups.update_one({"job_id": job_id}, update)


async def finish_job_cleanup(job_id: str) -> int:
    """Remove a deleted job's pipeline and purge its candidates who are in no other job.

    Every step can run again, so an interrupted cleanup is finished by running this again.
    The record is removed only at the end. Returns how many candidates were purged.
    """
    # Applications saved after the record was made are added before they are deleted
    late = await db.applications.distinct("candidate_id", {"job_id": job_id})
    if late:
        await db.job_cleanups.update_one({"job_id": job_id}, {"$addToSet": {"candidate_ids": {"$each": late}}})
    cleanup = await db.job_cleanups.find_one({"job_id": job_id}) or {}
    await erase_job_data({"_id": job_id})
    # People in no other job: their resume, verification data and files go too (same purge as
    # removing a candidate), so nothing is left that no job, removal or retention can reach.
    # A few queries per candidate, some candidates at a time.
    slots = asyncio.Semaphore(PURGE_CONCURRENCY)

    async def purge(candidate_id: str) -> int:
        async with slots:
            return (await purge_unused_candidate(candidate_id, cleanup.get("org_id"), True))[0]

    # All of them settle first, so nothing is still being deleted when a failure is reported and retried
    results = await asyncio.gather(*(purge(c) for c in cleanup.get("candidate_ids") or []), return_exceptions=True)
    for r in results:
        if isinstance(r, BaseException):
            raise r
    purged = sum(results)
    await db.job_cleanups.delete_many({"job_id": job_id})
    return purged


async def erase_job_data(job: dict) -> None:
    """Everything stored for a job except the job record and its candidates (purged by the callers).
    Safe to run again (workspace deletion resumes with it)."""
    job_id = str(job["_id"])
    # Drop the job's pipeline and stop screening resumes still waiting in the queue.
    await db.applications.delete_many({"job_id": job_id})
    await db.evaluations.delete_many({"job_id": job_id})
    await db.scorecards.delete_many({"job_id": job_id})
    # Interviews hold the candidates' names and emails, and open scheduling links stop working. A person
    # can't delete a job with upcoming ones (remove_job). An event left on a calendar keeps a tombstone.
    await erasure.keep_calendar_tombstones({"job_id": job_id})
    await db.interviews.delete_many({"job_id": job_id})
    # Leftover resume files; a task still being parsed deletes its own when done
    await delete_task_files({"job_id": job_id, "status": {"$ne": "processing"}})
    # Every task of the job goes, including ones a worker is running: their status
    # updates then find nothing, and _create_application won't save to a deleted job.
    # Waiting cover letters hold the letter text, so they go too.
    await db.tasks.delete_many({"job_id": job_id})
