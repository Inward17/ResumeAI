"""Queue runner for on-demand AI reviews of a candidate's deployed projects."""
import asyncio
import logging
from datetime import datetime

import httpx
from bson import ObjectId
from bson.errors import InvalidId

from app.database import db
from app.services import app_resume
from app.services.project_reviews import review, visit
from app.services.quota import refund_quota
from app.services.task_queue import claim_taken, claimed, current_run

logger = logging.getLogger(__name__)

PROJECT_TIMEOUT_SECONDS = 240
AI_DOWN = "Review unavailable: the AI service is down or at its usage limit"
INTERRUPTED = "The review was interrupted by a server restart. Run it again."


async def _claim_lost() -> bool:
    run = current_run()
    return bool(run) and await claim_taken(run[0])


def _candidate_filter(candidate_id: str, run_id: str | None = None, claim_id: str | None = None) -> dict:
    flt = {"candidate_id": candidate_id}
    if run_id:
        flt["project_review.run_id"] = run_id
    if claim_id:
        flt["project_review.claim_id"] = claim_id
    return flt


async def _set(candidate_id: str, i: int, run_id: str | None = None, claim_id: str | None = None, **fields):
    if await _claim_lost():
        return
    await db.candidates.update_one(
        _candidate_filter(candidate_id, run_id, claim_id),
        {"$set": {f"project_review.projects.{i}.{k}": v for k, v in fields.items()}},
    )


async def _review_one(candidate_id: str, i: int, project: dict, candidate: dict, job: dict, retry: bool,
                      client: httpx.AsyncClient, run_id: str | None = None, claim_id: str | None = None):
    if not retry:
        await _set(candidate_id, i, run_id=run_id, claim_id=claim_id, state="visiting")
        project = {**project, **await visit.visit(project["url"], client)}
        await _set(candidate_id, i, run_id=run_id, claim_id=claim_id,
                   **{k: project[k] for k in ("site_status", "site_note", "pages", "screenshot", "screenshot_note")})
    if project.get("site_status") != "live":
        await _set(candidate_id, i, run_id=run_id, claim_id=claim_id, state="done", review=None, review_status="skipped",
                   review_note="Not reviewed: " + (project.get("site_note") or "the site could not be visited"))
        return False
    await _set(candidate_id, i, run_id=run_id, claim_id=claim_id, state="reviewing")
    try:
        result = await review.review_project(project, project.get("pages") or [], project.get("screenshot"), candidate, job, client)
        await _set(candidate_id, i, run_id=run_id, claim_id=claim_id, state="done", review=result, review_status="done", review_note=None)
        return True
    except review.AIUnavailable:
        await _set(candidate_id, i, run_id=run_id, claim_id=claim_id, state="done", review=None, review_status="ai_unavailable", review_note=AI_DOWN)
        return False


async def _settle_quota(task_id: str | None, org_id: str | None, amount: int) -> None:
    """Refund ``amount`` once per queue task using an atomic checkpoint on ``db.tasks``."""
    if not org_id or amount <= 0:
        return
    if task_id:
        settled = await db.tasks.find_one_and_update(
            {**claimed(task_id), "quota_settled": {"$ne": True}},
            {"$set": {"quota_settled": True, "quota_refunded": amount}},
        )
        if settled is None:
            return
    await refund_quota(org_id, "ai_call", amount, feature="project_reviews")


async def run_review(candidate_id: str, job: dict, retry: bool = False, org_id: str = None,
                     run_id: str = None, claim_id: str = None) -> None:
    """Visit and review the claimed projects; failures are recorded per project, never raised.

    Each project was charged one AI call up front; projects that end without an AI review
    (site not live, AI down, failed or timed out) are given back to ``org_id``'s quota.
    """
    run = current_run()
    task_id = run[0] if run else None
    try:
        if await _claim_lost():
            return
        if run:
            stamp = {"project_review.started_at": datetime.utcnow()}
            if claim_id:
                stamp["project_review.claim_id"] = claim_id
            await db.candidates.update_one(
                {**_candidate_filter(candidate_id, run_id), "project_review.status": "running"},
                {"$set": stamp},
            )
        candidate = await app_resume.in_job(await db.candidates.find_one({"candidate_id": candidate_id}), str(job.get("_id")))
        projects = ((candidate or {}).get("project_review") or {}).get("projects") or []

        async def one(i, p, client):
            try:
                return await asyncio.wait_for(
                    _review_one(candidate_id, i, p, candidate, job, retry, client, run_id=run_id, claim_id=claim_id),
                    PROJECT_TIMEOUT_SECONDS,
                )
            except Exception as e:
                logger.warning("Project review failed for candidate %s: %s", candidate_id, type(e).__name__)
                await _set(candidate_id, i, run_id=run_id, claim_id=claim_id, state="failed",
                           review_note="Timed out" if isinstance(e, asyncio.TimeoutError) else "The review failed")
                return False

        async with httpx.AsyncClient(follow_redirects=False) as client:
            reviewed = await asyncio.gather(*(one(i, p, client) for i, p in enumerate(projects)
                                              if not retry or p.get("review_status") == "ai_unavailable"))
        if await _claim_lost():
            return
        unreviewed = reviewed.count(False)
        await _settle_quota(task_id, org_id, unreviewed)
        updated = await db.candidates.find_one_and_update(
            {**_candidate_filter(candidate_id, run_id, claim_id), "project_review.status": "running"},
            {"$set": {"project_review.status": "done", "project_review.reviewed_at": datetime.utcnow()}},
        )
        if updated is not None:
            # Cached interview questions predate these results: regenerate them on next open.
            # Saved evaluations keep their own copy of the questions.
            await db.applications.update_many({"candidate_id": candidate_id, "interview_questions": {"$exists": True}},
                                              {"$unset": {"interview_questions": ""}})
    except asyncio.CancelledError:
        # task_queue.stop() re-queues the task so another worker picks it up immediately;
        # only mark interrupted if run_review was invoked outside the queue.
        if not current_run():
            await db.candidates.update_one(
                {**_candidate_filter(candidate_id, run_id), "project_review.status": "running"},
                {"$set": {"project_review.status": "failed", "project_review.interrupted": True, "project_review.error": INTERRUPTED}},
            )
        raise
    except Exception:
        if await _claim_lost():
            return
        if run:
            raise
        logger.warning("Project review run failed for candidate %s", candidate_id, exc_info=True)
        await db.candidates.update_one(
            _candidate_filter(candidate_id, run_id, claim_id),
            {"$set": {"project_review.status": "failed", "project_review.error": "The review stopped unexpectedly. Run it again."}},
        )


async def _fail_and_settle(task: dict, error_msg: str) -> None:
    """Finalize candidate state and refund reserved quota once when a queued review fails terminally."""
    if await _claim_lost():
        return
    task_id = task["task_id"]
    candidate_id = task.get("resolved_candidate_id")
    run_id = task.get("run_id")
    claim_id = task.get("claim_id")
    org_id = task.get("org_id")
    if candidate_id:
        flt = {**_candidate_filter(candidate_id, run_id), "project_review.status": "running"}
        if claim_id:
            flt["$or"] = [
                {"project_review.claim_id": claim_id},
                {"project_review.claim_id": {"$exists": False}},
            ]
        await db.candidates.update_one(
            flt,
            {"$set": {"project_review.status": "failed", "project_review.error": error_msg}},
        )
    if org_id:
        reserved = int(task.get("quota_reserved") or 0)
        await _settle_quota(task_id, org_id, reserved)


async def process_project_review_task(task: dict):
    """Queue handler for type='project_review' tasks."""
    task_id = task["task_id"]
    job_id = task.get("job_id")
    oid = None
    if job_id:
        try:
            oid = ObjectId(job_id)
        except (InvalidId, TypeError):
            oid = None
    try:
        job = await db.jobs.find_one({"_id": oid}) if oid is not None else None
        if not job:
            await _fail_and_settle(task, "Job not found.")
            await db.tasks.update_one(
                claimed(task_id),
                {"$set": {"status": "done", "completed_at": datetime.utcnow(), "error": None}},
            )
            return
        await run_review(
            task["resolved_candidate_id"],
            dict(job),
            retry=bool(task.get("retry")),
            org_id=task.get("org_id") or job.get("org_id"),
            run_id=task.get("run_id"),
            claim_id=task.get("claim_id"),
        )
        await db.tasks.update_one(
            claimed(task_id),
            {"$set": {"status": "done", "completed_at": datetime.utcnow(), "error": None}},
        )
    except Exception:
        try:
            await _fail_and_settle(task, "The review stopped unexpectedly. Run it again.")
        except Exception:
            logger.warning("Could not finalize failed project review task %s", task_id, exc_info=True)
        raise
