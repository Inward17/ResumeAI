"""
First-run help: the dashboard checklist and the "Try a sample pipeline" job.

- The sample job and everything made for it carry ``is_sample: true``: one per
  workspace (unique index in app.database), fictional candidates from
  app.services.sample_data, no AI calls, quota or external requests. Reports and
  plan usage leave it out.
- Checklist steps are ticked from the workspace's real data; dismissing it is
  stored per person and workspace (users.onboarding_dismissed).
"""
import random
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from pymongo.errors import DuplicateKeyError

from app.auth import AuthUser, get_current_user
from app.database import db
from app.org import access, job_filter, reject_api_key, require_action
from app.services.candidate_status import SHORTLISTED_STATUSES
from app.services.job_deletion import remove_job
from app.services import audit
from app.services.sample_data import SAMPLE_JOB, SAMPLE_SCORECARD, candidate_docs

router = APIRouter(prefix="/onboarding", tags=["onboarding"])
SAMPLE = {"is_sample": True}


async def _caller(user: AuthUser) -> dict:
    # Onboarding is for people in the app, not workspace API keys
    reject_api_key(user)
    return await access(user)


async def _sample_job(org_id: str):
    return await db.jobs.find_one({"org_id": org_id, **SAMPLE})


@router.get("")
async def get_onboarding(user: AuthUser = Depends(get_current_user)):
    acc = await _caller(user)
    jobs = await db.jobs.find(job_filter(acc), {"_id": 1, "is_sample": 1, "sample_state": 1}).to_list(None)
    # A sample whose seed stopped part way isn't offered, so "Try a sample pipeline" shows again and finishes it
    sample_id = next((str(j["_id"]) for j in jobs if j.get("is_sample") and j.get("sample_state") == "ready"), None)
    real_ids = [str(j["_id"]) for j in jobs if not j.get("is_sample")]
    all_ids = real_ids + ([sample_id] if sample_id else [])

    async def any_doc(collection, query) -> bool:
        return bool(await db[collection].find_one(query, {"_id": 1}))

    steps = [
        ("create_job", bool(real_ids)),
        ("add_candidates", bool(sample_id) or await any_doc("applications", {"job_id": {"$in": real_ids}})),
        # A person (not the pipeline) moved someone onto the shortlist or further
        ("review_shortlist", await any_doc("applications", {"job_id": {"$in": all_ids}, "status_history": {
            "$elemMatch": {"status": {"$in": SHORTLISTED_STATUSES}, "by": {"$ne": None}}}})),
        # Questions are generated the first time a kit opens; sample ones come precomputed
        ("open_interview_kit", await any_doc("applications", {"job_id": {"$in": real_ids}, "interview_questions": {"$exists": True}})
         or await any_doc("evaluations", {"job_id": {"$in": all_ids}})
         or await any_doc("scorecards", {"job_id": {"$in": all_ids}})),
        ("invite_teammate", await db.org_members.count_documents({"org_id": acc["org_id"]}) > 1
         or await any_doc("invites", {"org_id": acc["org_id"]})),
    ]
    me = await db.users.find_one({"uid": user.uid}, {"onboarding_dismissed": 1}) or {}
    return {
        "steps": [{"id": step, "done": bool(done)} for step, done in steps],
        "complete": all(done for _, done in steps),
        "dismissed": acc["org_id"] in (me.get("onboarding_dismissed") or []),
        "sample_job_id": sample_id,
    }


@router.post("/dismiss")
async def dismiss(user: AuthUser = Depends(get_current_user)):
    acc = await _caller(user)
    await db.users.update_one({"uid": user.uid}, {"$addToSet": {"onboarding_dismissed": acc["org_id"]}})
    return {"dismissed": True}


@router.post("/sample")
async def create_sample(user: AuthUser = Depends(get_current_user)):
    """Add the sample job with fictional, already screened candidates. A second call returns the existing one."""
    acc = await _caller(user)
    require_action(acc, "job.create")
    existing = await _sample_job(acc["org_id"])
    if existing and existing.get("sample_state") == "ready":
        return {"job_id": str(existing["_id"]), "created": False}
    if existing:  # an earlier seed stopped part way: finish it
        return {"job_id": await _seed(existing, user.uid, datetime.utcnow()), "created": True}

    now = datetime.utcnow()
    spec = SAMPLE_JOB
    job = {k: v for k, v in spec.items() if k not in ("days", "n", "salary")}
    job.update(SAMPLE, org_id=acc["org_id"], owner_uid=user.uid, employment_type="Full-time", is_active=True,
               team_uids=[], salary_min=spec["salary"][0], salary_max=spec["salary"][1], sample_state="seeding",
               posted_at=now - timedelta(days=spec["days"]), scorecard={**SAMPLE_SCORECARD, "updated_at": now})
    try:
        job["_id"] = (await db.jobs.insert_one(job)).inserted_id
    except DuplicateKeyError:  # a parallel click got there first
        existing = await _sample_job(acc["org_id"])
        if existing.get("sample_state") == "ready":
            return {"job_id": str(existing["_id"]), "created": False}
        job = existing
    else:
        await audit.record(user, "job.created", acc["org_id"], target={"job_id": str(job["_id"])},
                           details={"job_title": job.get("job_title"), "sample": True})
    return {"job_id": await _seed(job, user.uid, now), "created": True}


async def _seed(job: dict, owner_uid: str, now) -> str:
    """Write the sample candidates, then mark the job ready. Ids and documents are the same on every run, so
    a seed that failed half way is finished by the next call (and two runs at once write the same data)."""
    job_id = str(job["_id"])
    rng, used = random.Random(11), set()
    for i in range(SAMPLE_JOB["n"]):
        cand, app, ver = candidate_docs(SAMPLE_JOB, job_id, job["posted_at"], owner_uid, rng, used, SAMPLE, now, "sample")
        cid = cand["candidate_id"] = app["candidate_id"] = ver["candidate_id"] = ver["candidateId"] = f"sample-{job_id}-{i}"
        await db.candidates.replace_one({"candidate_id": cid}, cand, upsert=True)
        await db.applications.replace_one({"candidate_id": cid, "job_id": job_id}, app, upsert=True)
        await db.verification_data.replace_one({"candidate_id": cid}, ver, upsert=True)
    await db.jobs.update_one({"_id": job["_id"]}, {"$set": {"sample_state": "ready"}})
    return job_id


@router.delete("/sample")
async def remove_sample(user: AuthUser = Depends(get_current_user)):
    """Delete the sample job, its pipeline and its fictional candidates. As for any deleted job,
    a resume someone uploaded to it is purged unless that person is also in another job."""
    acc = await _caller(user)
    require_action(acc, "job.delete")
    job = await _sample_job(acc["org_id"])
    if not job:
        raise HTTPException(404, "There is no sample data in this workspace")
    # Same cleanup as deleting the job from the jobs page, fictional candidates included
    await remove_job(job, str(job["_id"]), user)  # recorded as job.deleted
    return {"removed": str(job["_id"])}
