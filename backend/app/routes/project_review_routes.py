"""On-demand AI review of a candidate's deployed projects.

POST starts a review in the background (one at a time per candidate, at most one
full run per candidate every 10 minutes); GET returns the discovered projects and
the review's progress and results. Results are stored on the candidate (projects
belong to the candidate, not the job); a new run replaces the previous one.
Evidence only: nothing here touches role match, credibility or any score.
"""
import hashlib
import json
import os
import uuid
from datetime import datetime, timedelta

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
from app.services.task_queue import IN_PROGRESS_STATUSES, TASK_STALE_SECONDS, TERMINAL_STATUSES, task_queue

router = APIRouter(prefix="/jobs", tags=["project-reviews"])

COOLDOWN = timedelta(minutes=10)
STALE = timedelta(minutes=15)  # a "running" review older than this was interrupted (restart, crash)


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
    version = hashlib.sha1(json.dumps(jsonable_encoder([status, state]), sort_keys=True).encode(), usedforsecurity=False).hexdigest()[:16]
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
