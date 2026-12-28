"""
Deleting a workspace with everything in it (owner request or account deletion).
"""
import logging
import secrets
from datetime import datetime
from fastapi import HTTPException
from pydantic import BaseModel, Field
from bson import ObjectId
from app.database import db
from app.org import cancel_invites
from app.services import erasure, integrations, provider_keys
from app.services.quota import carry_usage
from app.services.task_queue import IN_PROGRESS_STATUSES

logger = logging.getLogger(__name__)


async def drop_membership(org_id: str, uid: str) -> None:
    """Take a person out of a workspace: leaving, removal, or deleting their account (auth_routes)."""
    member = await db.org_members.find_one({"org_id": org_id, "uid": uid}) or {}
    if member.get("former_owner"):
        # What the workspace used since they handed it over counts too, for their next new workspace
        await carry_usage(org_id, uid)
    # Not if the workspace was handed to them a moment ago: it would be left without an owner
    if not (await db.org_members.delete_one({"org_id": org_id, "uid": uid, "role": {"$ne": "owner"}})).deleted_count \
            and await db.org_members.find_one({"org_id": org_id, "uid": uid}, {"_id": 1}):
        raise HTTPException(409, "This person now owns the workspace. Make someone else the owner first.")
    await cancel_invites(org_id, uid, member.get("email"))
    # Their keys for this workspace stop working with them
    await db.api_keys.update_many({"org_id": org_id, "created_by": uid, "revoked_at": None},
                                  {"$set": {"revoked_at": datetime.utcnow()}})
    await db.users.update_one({"uid": uid, "org_id": org_id}, {"$unset": {"org_id": ""}})
    await db.jobs.update_many({"org_id": org_id}, {"$pull": {"team_uids": uid}})
    # Their calendar and mailbox stop acting for this workspace (scheduling links, event changes)
    await integrations.drop_connections(uid, org_id)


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
    from app.services.job_deletion import erase_job_data, finish_job_cleanup
    from app.services.resume_pipeline import delete_stored_uploads, delete_task_files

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
    pending = await delete_stored_uploads(files) + await delete_task_files(theirs)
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
    # Whoever deletes it, and anyone who handed it over, takes along what was used today (as in drop_membership)
    by = ((await db.orgs.find_one({"_id": ObjectId(org_id)}, {"deleting": 1}) or {}).get("deleting") or {}).get("by")
    owned = set(await db.org_members.distinct("uid", {"org_id": org_id, "former_owner": True})) | ({by} if by else set())
    for uid in owned:
        await carry_usage(org_id, uid)
    for coll in ("invites", "api_keys", "provider_keys", "audit_events", "usage_quotas", "oauth_states", "calendar_tombstones",
                 "org_members"):
        await db[coll].delete_many({"org_id": org_id})
    await db.users.update_many({"org_id": org_id}, {"$unset": {"org_id": ""}})
    await db.orgs.delete_one({"_id": ObjectId(org_id)})
    # No audit event: the workspace's log goes with it. Ids only in the server log.
    logger.info("Workspace %s deleted: %d jobs, %d candidates, %d files pending cleanup",
                org_id, len(jobs), len(purge), pending)
    return {"deleted": True, "jobs": len(jobs), "candidates": len(purge), "files_pending_cleanup": pending}
