"""On-demand AI review of a candidate's deployed projects.

POST starts a review in the background (one at a time per candidate, at most one
full run per candidate every 10 minutes); GET returns the discovered projects and
the review's progress and results. Results are stored on the candidate (projects
belong to the candidate, not the job); a new run replaces the previous one.
Evidence only: nothing here touches role match, credibility or any score.
"""
import asyncio
import hashlib
import json
import logging
import os
import uuid
from datetime import datetime, timedelta

import httpx
from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Depends, HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pymongo.errors import DuplicateKeyError

from app.auth import AuthUser, get_current_user, require_job_action, require_job_owner
from app.database import db
from app.org import ensure_org
from app.services import app_resume, audit, blind
from app.services.quota import rate_limit, refund_quota, use_quota
from app.services.project_reviews import discovery, review, visit
from app.services.task_queue import (
    IN_PROGRESS_STATUSES, TASK_STALE_SECONDS, TERMINAL_STATUSES,
    claim_taken, claimed, current_run, task_queue,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/jobs", tags=["project-reviews"])

COOLDOWN = timedelta(minutes=10)
STALE = timedelta(minutes=15)  # a "running" review older than this was interrupted (restart, crash)
PROJECT_TIMEOUT_SECONDS = 240
AI_DOWN = "Review unavailable: the AI service is down"
INTERRUPTED = "The review was interrupted by a server restart. Run it again."


def max_projects() -> int:
    return max(1, int(os.getenv("PROJECT_REVIEW_MAX_PROJECTS", "3")))


async def _context(job_id: str, candidate_id: str):
    app = await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id}, {"resume": 1})
    if not app:
        raise HTTPException(404, "Candidate not found")
    candidate = await db.candidates.find_one({"candidate_id": candidate_id})
    if not candidate:
        raise HTTPException(404, "Candidate not found")
    # Projects from the resume this application keeps, not another job's later upload
    candidate = app_resume.overlay(candidate, app)
    verification = await app_resume.verification(
        candidate_id, candidate,
        {"portfoliosData": 1, "githubData.github_v2_data.homepages": 1,
         "githubData.github_v2_data.resumeVerification.matches": 1})
    return candidate, verification


def _is_stale(state: dict) -> bool:
    started = state.get("started_at")
    return state.get("status") == "running" and isinstance(started, datetime) and datetime.utcnow() - started > STALE


async def _has_live_task(candidate_id: str) -> bool:
    """True while the candidate's project_review task is still queued or heartbeating."""
    task = await db.tasks.find_one(
        {"task_id": f"project-review:{candidate_id}", "status": {"$in": ["queued", *IN_PROGRESS_STATUSES]}},
        {"status": 1, "heartbeat_at": 1, "created_at": 1},
    )
    if not task:
        return False
    if task.get("status") == "queued":
        return True
    beat = task.get("heartbeat_at") or task.get("created_at")
    return isinstance(beat, datetime) and (datetime.utcnow() - beat).total_seconds() <= TASK_STALE_SECONDS


def _public_state(state: dict | None, job_id: str, live_task: bool = False) -> dict | None:
    if not state:
        return None
    # Job relevance was judged against the job the review was run from; never show it on another job
    other_job = state.get("job_id") != job_id
    projects = []
    for p in state.get("projects") or []:
        shot = p.get("screenshot")
        review_ = p.get("review")
        if other_job and isinstance(review_, dict):
            review_ = {k: v for k, v in review_.items() if k != "job_relevance"}
        projects.append({
            **{k: v for k, v in p.items() if k not in ("pages", "screenshot")},
            "review": review_,
            "pages": [{k: pg.get(k) for k in ("url", "title", "status_code", "failed")} for pg in p.get("pages") or []],
            "screenshot": f"data:image/jpeg;base64,{shot}" if shot else None,
        })
    status, error = state.get("status"), state.get("error")
    if _is_stale(state) and not live_task:
        status, error = "failed", "The review was interrupted. Run it again."
    return {"status": status, "error": error, "job_id": state.get("job_id"), "other_job": other_job,
            "requested_by": (state.get("requested_by") or {}).get("email"),
            "requested_at": state.get("requested_at"), "reviewed_at": state.get("reviewed_at"), "projects": projects}


# Candidate data and screenshots: never kept in the browser cache
NO_STORE = {"Cache-Control": "no-store"}
# Only what changes while a review runs: never the screenshots or page text
_STATUS_FIELDS = ["status", "error", "started_at", "reviewed_at",
                  "projects.state", "projects.site_status", "projects.review_status"]


@router.get("/{job_id}/candidates/{candidate_id}/project-reviews")
async def get_project_reviews(job_id: str, candidate_id: str, job: dict = Depends(require_job_owner)):
    candidate, verification = await _context(job_id, candidate_id)
    projects = discovery.all_projects(candidate, verification)
    selected = {p["id"] for p in discovery.select(projects, job, max_projects())}
    state = candidate.get("project_review")
    live_task = await _has_live_task(candidate_id) if state and _is_stale(state) else False
    out = {
        "projects": [{**p, "selected": p["id"] in selected} for p in projects],
        "review": _public_state(state, job_id, live_task=live_task),
        "discrepancies": review.discrepancies((state or {}).get("projects")),
    }
    # Blind screening: project links and screenshots can show who the candidate is
    masker = await blind.masker(job_id, candidate_id)
    if masker:
        out = masker.redact(out, frozenset({"url"}))
    return JSONResponse(jsonable_encoder({
        "firecrawl_configured": visit.configured(),
        "max_projects": max_projects(),
        "max_pages": visit.max_pages(),
        **out,
    }), headers=NO_STORE)


@router.get("/{job_id}/candidates/{candidate_id}/project-reviews/status", dependencies=[Depends(require_job_owner)])
async def get_project_review_status(job_id: str, candidate_id: str):
    """Polled while a review runs: the review's status and a version that changes whenever any
    project moves on. The frontend fetches the full review only when the version changes."""
    if not await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id}, {"_id": 1}):
        raise HTTPException(404, "Candidate not found")
    doc = await db.candidates.find_one({"candidate_id": candidate_id},
                                       {"_id": 0, **{f"project_review.{f}": 1 for f in _STATUS_FIELDS}})
    if doc is None:
        raise HTTPException(404, "Candidate not found")
    state = doc.get("project_review")
    if state:
        live_task = await _has_live_task(candidate_id) if _is_stale(state) else False
        status = "failed" if (_is_stale(state) and not live_task) else state.get("status")
    else:
        status = None
    version = hashlib.sha1(json.dumps(jsonable_encoder([status, state]), sort_keys=True).encode()).hexdigest()[:16]
    return JSONResponse({"status": status, "version": version}, headers=NO_STORE)


@router.post("/{job_id}/candidates/{candidate_id}/project-reviews", status_code=202)
async def start_project_reviews(job_id: str, candidate_id: str, retry: bool = False,
                                job: dict = Depends(require_job_action("ai.run")), user: AuthUser = Depends(get_current_user)):
    """Start a review. retry=true re-runs only the AI step for projects whose review failed because the
    AI was down, reusing the stored visit (no Firecrawl credits, no cooldown)."""
    await rate_limit(user.uid, "ai")
    candidate, verification = await _context(job_id, candidate_id)
    existing_state = candidate.get("project_review") or {}
    if existing_state.get("status") == "running" and await _has_live_task(candidate_id):
        raise HTTPException(409, "A project review is already running for this candidate.")
    now = datetime.utcnow()
    run_id = uuid.uuid4().hex
    prev_review = candidate.get("project_review")
    not_running = [{"project_review.status": {"$ne": "running"}},
                   {"project_review.status": "running", "project_review.started_at": {"$lt": now - STALE}}]

    if retry:
        update = {"project_review.status": "running", "project_review.started_at": now, "project_review.error": None,
                  "project_review.interrupted": False, "project_review.run_id": run_id}
        claim = {"candidate_id": candidate_id, "project_review.projects.review_status": "ai_unavailable", "$or": not_running}
    else:
        if not visit.configured():
            raise HTTPException(503, "Website checks aren't set up yet, so deployed projects can't be visited.")
        selected = discovery.select(discovery.all_projects(candidate, verification), job, max_projects())
        if not selected:
            raise HTTPException(400, "No deployed project links were found for this candidate.")
        update = {"project_review": {
            "status": "running", "run_id": run_id, "job_id": job_id, "requested_by": {"uid": user.uid, "email": user.email},
            "requested_at": now, "started_at": now, "reviewed_at": None, "error": None,
            "projects": [{**p, "state": "queued"} for p in selected]}}
        claim = {"candidate_id": candidate_id, "$or": [
            {"project_review.status": {"$exists": False}},
            {"project_review.status": {"$ne": "running"}, "project_review.requested_at": {"$lt": now - COOLDOWN}},
            # A run cut short by a restart can be started again without waiting for the cooldown
            {"project_review.status": "failed", "project_review.interrupted": True},
            not_running[1]]}

    # One AI call per project reviewed. Charged before the claim (so an over-quota request never
    # claims), and given back if the claim is refused (already running, cooldown, nothing to retry).
    reviewed = max(1, len([p for p in (candidate.get("project_review") or {}).get("projects") or []
                           if p.get("review_status") == "ai_unavailable"])
                   if retry else len(selected))
    org_id = await ensure_org(user)
    await use_quota(org_id, "ai_call", reviewed, feature="project_reviews", user=user)

    if not await db.candidates.find_one_and_update(claim, {"$set": update}):
        await refund_quota(org_id, "ai_call", reviewed, feature="project_reviews")
        state = (await db.candidates.find_one({"candidate_id": candidate_id}, {"project_review": 1}) or {}).get("project_review") or {}
        if state.get("status") == "running" and not _is_stale(state):
            raise HTTPException(409, "A project review is already running for this candidate.")
        if retry:
            raise HTTPException(400, "There is no review waiting for the AI to retry.")
        wait = COOLDOWN - (now - state.get("requested_at", now))
        raise HTTPException(429, f"Projects were reviewed moments ago. Try again in {max(1, round(wait.total_seconds() / 60))} min.")

    task_id = f"project-review:{candidate_id}"
    stale_cutoff = now - timedelta(seconds=TASK_STALE_SECONDS)
    try:
        await db.tasks.update_one(
            {
                "task_id": task_id,
                "$or": [
                    {"status": {"$in": TERMINAL_STATUSES}},
                    {"status": {"$in": IN_PROGRESS_STATUSES}, "heartbeat_at": {"$lt": stale_cutoff}},
                ],
            },
            {"$set": {
                "task_id": task_id,
                "type": "project_review",
                "resolved_candidate_id": candidate_id,
                "job_id": job_id,
                "org_id": org_id,
                "run_id": run_id,
                "retry": retry,
                "quota_reserved": reviewed,
                "quota_settled": False,
                "owner_uid": user.uid,
                "status": "queued",
                "attempts": 0,
                "created_at": now,
                "error": None,
            },
             "$unset": {"completed_at": "", "worker_id": "", "claim_id": "", "heartbeat_at": ""}},
            upsert=True,
        )
    except DuplicateKeyError:
        await refund_quota(org_id, "ai_call", reviewed, feature="project_reviews")
        restore = {"$set": {"project_review": prev_review}} if prev_review is not None else {"$unset": {"project_review": ""}}
        await db.candidates.update_one({"candidate_id": candidate_id, "project_review.run_id": run_id}, restore)
        raise HTTPException(409, "A project review is already running for this candidate.")
    except Exception:
        await refund_quota(org_id, "ai_call", reviewed, feature="project_reviews")
        await db.candidates.update_one(
            {"candidate_id": candidate_id, "project_review.status": "running"},
            {"$set": {"project_review.status": "failed", "project_review.interrupted": True,
                      "project_review.error": "Could not queue the project review. Run it again."}},
        )
        raise

    await audit.record(user, "ai.project_review_requested", job.get("org_id"),
                       target={"job_id": job_id, "candidate_id": candidate_id}, details={"retry": retry})
    task_queue.notify()
    return {"status": "running"}


# ── Background run ─────────────────────────────────────────────────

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
    except Exception as e:
        if await _claim_lost():
            return
        logger.warning("Project review run failed for candidate %s: %s", candidate_id, type(e).__name__)
        await db.candidates.update_one(
            _candidate_filter(candidate_id, run_id, claim_id),
            {"$set": {"project_review.status": "failed", "project_review.error": "The review stopped unexpectedly. Run it again."}},
        )


async def _fail_and_settle(task: dict, error_msg: str) -> None:
    """Finalize candidate state and refund reserved quota once when a queued review fails terminally."""
    task_id = task["task_id"]
    candidate_id = task.get("resolved_candidate_id")
    run_id = task.get("run_id")
    org_id = task.get("org_id")
    if candidate_id:
        await db.candidates.update_one(
            {**_candidate_filter(candidate_id, run_id), "project_review.status": "running"},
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
