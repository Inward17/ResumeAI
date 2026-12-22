"""
Scoring weights (app.services.scoring).

GET  /api/org/scoring             the workspace's weights, the defaults, and open jobs scored with other weights
PUT  /api/org/scoring             save the weights (owner/admin); existing jobs keep theirs
POST /api/jobs/{job_id}/rescore   move a job to the workspace's weights and re-score it, a batch per call (owner/admin)
"""
import asyncio
import logging
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query

from app.auth import AuthUser, get_current_user, require_job_action
from app.database import db
from app.org import MANAGER_ROLES, membership, reject_api_key, require_manager
from app.services import audit, scoring
from app.services.embedding_service import EmbeddingUnavailable, generate_embedding
from app.services.resume_pipeline import CandidateRemoved, JobDeleted, _create_application

logger = logging.getLogger(__name__)
router = APIRouter(tags=["scoring"])

# ponytail: the browser asks for batch after batch, so re-scoring thousands of candidates needs the
# page open for some minutes (it can be continued); a queue task if that becomes a problem
BATCH = 10


async def _other_jobs(org_id: str, weights: dict) -> list:
    """Open jobs with candidates scored, or set to be scored, with weights other than ``weights``."""
    jobs = await db.jobs.find({"org_id": org_id, "is_sample": {"$ne": True}, "is_active": {"$ne": False}},
                              {"job_title": 1, "scoring": 1}).sort("posted_at", -1).to_list(None)
    counts, outdated = {}, {}
    async for row in db.applications.aggregate([
        {"$match": {"job_id": {"$in": [str(j["_id"]) for j in jobs]}, "anonymized_at": None}},
        {"$group": {"_id": {"job": "$job_id", "weights": "$score_details.weights"}, "n": {"$sum": 1}}},
    ]):
        job_id = row["_id"]["job"]
        counts[job_id] = counts.get(job_id, 0) + row["n"]
        if scoring.weights_of(row["_id"].get("weights")) != weights:
            outdated[job_id] = outdated.get(job_id, 0) + row["n"]
    return [{"id": i, "title": j.get("job_title"), "candidates": counts.get(i, 0), "outdated": outdated.get(i, 0),
             "weights": scoring.weights_of(j.get("scoring"))}
            for j in jobs for i in [str(j["_id"])]
            if outdated.get(i) or scoring.weights_of(j.get("scoring")) != weights]


@router.get("/org/scoring")
async def get_scoring(user: AuthUser = Depends(get_current_user)):
    reject_api_key(user)
    m = await membership(user)
    manage = m["role"] in MANAGER_ROLES
    weights = await scoring.for_org(m["org_id"])
    return {"weights": weights, "defaults": scoring.DEFAULTS, "can_manage": manage,
            # Every job of the workspace, so only for those who see them all and can act on it
            "jobs": await _other_jobs(m["org_id"], weights) if manage else []}


@router.put("/org/scoring")
async def save_scoring(body: scoring.ScoringWeights, user: AuthUser = Depends(get_current_user)):
    m = await require_manager(user)
    before, after = await scoring.for_org(m["org_id"]), body.model_dump()
    if after != before:
        await db.orgs.update_one({"_id": ObjectId(m["org_id"])}, {"$set": {"scoring": after}})
        await audit.record(user, "scoring.updated", m["org_id"], details={"from": before, "to": after})
    return {"weights": after, "jobs": await _other_jobs(m["org_id"], after)}


@router.post("/jobs/{job_id}/rescore")
async def rescore_job(job_id: str, after: Optional[str] = Query(None), user: AuthUser = Depends(get_current_user),
                      job: dict = Depends(require_job_action("job.edit"))):
    """Re-score the next batch of candidates not yet on the workspace's weights.

    Call again with ``after`` = the returned ``next`` until it is null. Safe to stop and start over:
    candidates already on the new weights are skipped. Nothing is checked again and no AI is called.
    """
    m = await require_manager(user)
    if job.get("is_sample"):
        raise HTTPException(400, "The sample job has fixed example scores")
    if after is not None and not ObjectId.is_valid(after):
        raise HTTPException(400, "Invalid position")
    weights = await scoring.for_org(m["org_id"])
    try:
        # Without the model everyone would get the simpler keyword score instead of a re-weighted one
        await asyncio.to_thread(generate_embedding, "ready")
    except EmbeddingUnavailable:
        raise HTTPException(503, "Skill matching is unavailable right now, so nothing was re-scored. Try again shortly.")
    before = scoring.weights_of(job.get("scoring"))
    if before != weights:
        await db.jobs.update_one({"_id": job["_id"]}, {"$set": {"scoring": weights}})
        await audit.record(user, "job.rescored", m["org_id"], target={"job_id": job_id},
                           details={"job_title": job.get("job_title"), "from": before, "to": weights})
    query = {"job_id": job_id, "anonymized_at": None, "score_details.weights": scoring.not_on(weights)}
    if after:
        query["_id"] = {"$gt": ObjectId(after)}
    batch = await db.applications.find(query, {"candidate_id": 1, "score_details.score_source": 1}).sort("_id", 1).limit(BATCH).to_list(BATCH)
    rescored = failed = 0
    for app in batch:
        try:
            waiting = (app.get("score_details") or {}).get("score_source") == "not_checked"
            if await _create_application(app["candidate_id"], job_id, existing_only=True, not_checked=waiting,
                                         rescore=True):
                rescored += 1
        except JobDeleted:
            raise HTTPException(404, "Job not found")
        except CandidateRemoved:
            pass
        except Exception:
            logger.exception("Could not re-score a candidate")
            failed += 1
    return {"rescored": rescored, "failed": failed, "next": str(batch[-1]["_id"]) if len(batch) == BATCH else None}
