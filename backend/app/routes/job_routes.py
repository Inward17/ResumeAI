"""
Job Routes - CRUD operations for job postings
"""
import asyncio
from datetime import datetime
from typing import List, Literal, Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError

from app.auth import AuthUser, get_current_user, require_job_action, visible_job
from app.database import db
from app.org import access, job_filter, reject_api_key, require_action
from app.routes.resume import delete_task_files, purge_unused_candidate
from app.services import audit

# Everyone who made it past screening, so hiring someone doesn't lower the shortlist rate
SHORTLISTED_STATUSES = ["Shortlisted", "Interview", "Offer", "Hired"]
JobStatus = Literal["Active", "Draft", "Closed"]

router = APIRouter(prefix="/jobs", tags=["jobs"])


# Pydantic models
class JobCreate(BaseModel):
    job_title: str
    job_description: str
    required_skills: List[str]
    preferred_skills: Optional[List[str]] = []
    experience_level: Optional[str] = None
    employment_type: Optional[str] = None
    location: Optional[str] = None
    is_active: bool = True
    # "Draft" jobs used to be saved as active (is_active was the only field)
    status: Optional[JobStatus] = None
    department: Optional[str] = None
    salary_min: Optional[int] = Field(default=None, ge=0)
    salary_max: Optional[int] = Field(default=None, ge=0)


class JobUpdate(BaseModel):
    job_title: Optional[str] = None
    job_description: Optional[str] = None
    required_skills: Optional[List[str]] = None
    preferred_skills: Optional[List[str]] = None
    experience_level: Optional[str] = None
    employment_type: Optional[str] = None
    location: Optional[str] = None
    is_active: Optional[bool] = None
    status: Optional[JobStatus] = None
    department: Optional[str] = None
    salary_min: Optional[int] = Field(default=None, ge=0)
    salary_max: Optional[int] = Field(default=None, ge=0)


class TeamUpdate(BaseModel):
    team_uids: List[str] = Field(max_length=200)


class JobResponse(BaseModel):
    id: str
    job_title: str
    job_description: str
    required_skills: List[str]
    preferred_skills: List[str] = []
    experience_level: Optional[str] = None
    employment_type: Optional[str] = None
    location: Optional[str] = None
    is_active: bool
    status: JobStatus = "Active"
    department: Optional[str] = None
    salary_min: Optional[int] = None
    salary_max: Optional[int] = None
    posted_at: datetime
    total_candidates: int = 0
    screened: int = 0
    shortlisted: int = 0
    team_uids: List[str] = []
    is_sample: bool = False
    # Blind screening override: True/False, or None to follow the workspace setting
    blind_screening: Optional[bool] = None


class BlindUpdate(BaseModel):
    blind_screening: Optional[bool] = None


def job_helper(job: dict) -> dict:
    """Convert MongoDB document to response format"""
    return {
        "id": str(job["_id"]),
        "job_title": job.get("job_title", ""),
        "job_description": job.get("job_description", ""),
        "required_skills": job.get("required_skills", []),
        "preferred_skills": job.get("preferred_skills", []),
        "experience_level": job.get("experience_level"),
        "employment_type": job.get("employment_type"),
        "location": job.get("location"),
        "is_active": job.get("is_active", True),
        # Jobs saved before "status" existed only have is_active
        "status": job.get("status") or ("Active" if job.get("is_active", True) else "Closed"),
        "department": job.get("department"),
        "salary_min": job.get("salary_min"),
        "salary_max": job.get("salary_max"),
        "posted_at": job.get("posted_at", datetime.utcnow()),
        "total_candidates": job.get("total_candidates", 0),
        "screened": job.get("screened", 0),
        "shortlisted": job.get("shortlisted", 0),
        "team_uids": job.get("team_uids") or [],
        "blind_screening": job.get("blind_screening"),
        "is_sample": bool(job.get("is_sample")),
    }


async def _with_candidate_counts(jobs: List[dict]) -> List[dict]:
    """Fill total/screened/shortlisted from applications in one aggregation."""
    if not jobs:
        return jobs
    counts = {}
    async for row in db.applications.aggregate([
        {"$match": {"job_id": {"$in": [job["id"] for job in jobs]}}},
        {"$group": {
            "_id": "$job_id",
            "total": {"$sum": 1},
            "screened": {"$sum": {"$cond": [{"$ne": ["$status", "New"]}, 1, 0]}},
            "shortlisted": {"$sum": {"$cond": [{"$in": ["$status", SHORTLISTED_STATUSES]}, 1, 0]}},
        }},
    ]):
        counts[row["_id"]] = row
    for job in jobs:
        row = counts.get(job["id"], {})
        job["total_candidates"] = row.get("total", 0)
        job["screened"] = row.get("screened", 0)
        job["shortlisted"] = row.get("shortlisted", 0)
    return jobs


def _sync_status(data: dict) -> dict:
    """Keep ``status`` and the legacy ``is_active`` flag consistent."""
    if data.get("status"):
        data["is_active"] = data["status"] == "Active"
    elif "is_active" in data and data["is_active"] is not None:
        data["status"] = "Active" if data["is_active"] else "Closed"
    return data


@router.get("", response_model=List[JobResponse])
async def get_jobs(user: AuthUser = Depends(get_current_user)):
    """Fetch the organization's jobs"""
    jobs = []
    # Hiring managers and interviewers see only the jobs they are on the hiring team of
    async for job in db.jobs.find(job_filter(await access(user)), {"jd_embedding": 0}).sort("posted_at", -1):
        jobs.append(job_helper(job))
    return await _with_candidate_counts(jobs)


@router.get("/{job_id}", response_model=JobResponse)
async def get_job(job_id: str, user: AuthUser = Depends(get_current_user)):
    """Fetch a single job by ID"""
    job, _ = await visible_job(job_id, user)
    return (await _with_candidate_counts([job_helper(job)]))[0]


@router.post("", response_model=JobResponse)
async def create_job(job: JobCreate, user: AuthUser = Depends(get_current_user)):
    """Create a new job posting"""
    from app.services.embedding_service import generate_embedding

    acc = await access(user)
    require_action(acc, "job.create")
    job_data = _sync_status(job.model_dump())
    job_data["owner_uid"] = user.uid
    job_data["org_id"] = acc["org_id"]
    job_data["team_uids"] = []
    job_data["posted_at"] = datetime.utcnow()
    job_data["total_candidates"] = 0
    job_data["screened"] = 0
    job_data["shortlisted"] = 0
    
    # Generate JD embedding for skills matching
    jd_text = f"{job.job_title} {job.job_description} " + \
              f"required skills: {', '.join(job.required_skills)} " + \
              f"preferred skills: {', '.join(job.preferred_skills or [])}"
    job_data["jd_embedding"] = await asyncio.to_thread(generate_embedding, jd_text)
    
    result = await db.jobs.insert_one(job_data)
    await audit.record(user, "job.created", acc["org_id"], target={"job_id": str(result.inserted_id)},
                       details={"job_title": job_data.get("job_title")})

    created_job = await db.jobs.find_one({"_id": result.inserted_id})
    return job_helper(created_job)


@router.put("/{job_id}", response_model=JobResponse)
async def update_job(job_id: str, job: JobUpdate, existing_job: dict = Depends(require_job_action("job.edit")),
                     user: AuthUser = Depends(get_current_user)):
    """Update an existing job posting"""
    obj_id = existing_job["_id"]

    # Fields sent as null clear optional values (department, salary, ...);
    # required fields and the skill lists can't be cleared to null
    update_data = job.model_dump(exclude_unset=True)
    for key in ("job_title", "job_description", "required_skills", "preferred_skills", "status", "is_active"):
        if update_data.get(key) is None:
            update_data.pop(key, None)
    update_data = _sync_status(update_data)

    # Candidates are scored against the embedding, so keep it in step with the text
    # (the frontend sends every field, so compare values rather than keys)
    if any(key in update_data and update_data[key] != existing_job.get(key)
           for key in ("job_title", "job_description", "required_skills", "preferred_skills")):
        from app.services.embedding_service import generate_embedding
        merged = {**existing_job, **update_data}
        jd_text = f"{merged.get('job_title', '')} {merged.get('job_description', '')} " + \
                  f"required skills: {', '.join(merged.get('required_skills') or [])} " + \
                  f"preferred skills: {', '.join(merged.get('preferred_skills') or [])}"
        update_data["jd_embedding"] = await asyncio.to_thread(generate_embedding, jd_text)

    if update_data:
        await db.jobs.update_one({"_id": obj_id}, {"$set": update_data})
        changed = sorted(k for k, v in update_data.items() if k != "jd_embedding" and v != existing_job.get(k))
        if changed:
            await audit.record(user, "job.updated", existing_job.get("org_id"), target={"job_id": job_id},
                               details={"job_title": update_data.get("job_title") or existing_job.get("job_title"), "fields": changed})
    
    updated_job = await db.jobs.find_one({"_id": obj_id})
    return (await _with_candidate_counts([job_helper(updated_job)]))[0]


@router.put("/{job_id}/team", response_model=JobResponse)
async def set_job_team(job_id: str, body: TeamUpdate, job: dict = Depends(require_job_action("job.assign_team")),
                       user: AuthUser = Depends(get_current_user)):
    """Set the job's hiring team. Every uid must be a member of the job's workspace."""
    uids = list(dict.fromkeys(body.team_uids))
    found = set(await db.org_members.distinct("uid", {"org_id": job["org_id"], "uid": {"$in": uids}}))
    if set(uids) - found:
        raise HTTPException(status_code=400, detail="Everyone on the hiring team must be a member of this workspace")
    await db.jobs.update_one({"_id": job["_id"]}, {"$set": {"team_uids": uids}})
    await audit.record(user, "job.team_changed", job["org_id"], target={"job_id": job_id},
                       details={"team_uids": uids, "previous_team_uids": job.get("team_uids") or []})
    return (await _with_candidate_counts([job_helper({**job, "team_uids": uids})]))[0]


async def _job_to_delete(job_id: str, user: AuthUser = Depends(get_current_user)) -> dict:
    """The job to delete; or, once the job document is gone, its unfinished cleanup so a retry can finish it.
    Both go through access(), so they are refused (409) while the workspace itself is being deleted."""
    try:
        return await require_job_action("job.delete")(job_id, user)
    except HTTPException as e:
        if e.status_code != 404:
            raise
        acc = await access(user)
        left = await db.job_cleanups.find_one({"job_id": job_id, "org_id": acc["org_id"]})
        if not left:
            raise
        require_action(acc, "job.delete")
        return {"_id": None, "org_id": left["org_id"], "job_title": left.get("job_title")}


@router.delete("/{job_id}")
async def delete_job(job_id: str, job: dict = Depends(_job_to_delete),
                     user: AuthUser = Depends(get_current_user)):
    """Delete a job posting with its pipeline, and purge candidates who are in no other job.

    The cleanup is recorded in ``job_cleanups`` before the job document goes, so if it stops
    part-way, calling this again (or scripts/purge_orphan_candidates.py --apply) finishes it.
    """
    reject_api_key(user)  # erases the job's whole pipeline: a signed-in person, not an integration
    purged = await erase_job(job, job_id)
    await audit.record(user, "job.deleted", job.get("org_id"), target={"job_id": job_id},
                       details={"job_title": job.get("job_title"), "candidates_purged": purged})

    return {"message": "Job deleted successfully"}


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
    # ponytail: a few queries per candidate; batch them if jobs get very large.
    purged = 0
    for candidate_id in cleanup.get("candidate_ids") or []:
        purged += (await purge_unused_candidate(candidate_id, cleanup.get("org_id"), True))[0]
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
    # Open scheduling links for the job stop working (already-booked interviews keep their calendar events)
    await db.interviews.update_many({"job_id": job_id, "status": "proposed"},
                                    {"$set": {"status": "cancelled"}, "$unset": {"token_hash": ""}})
    # Leftover resume files; a task still being parsed deletes its own when done
    await delete_task_files({"job_id": job_id, "status": {"$ne": "processing"}})
    # Every task of the job goes, including ones a worker is running: their status
    # updates then find nothing, and _create_application won't save to a deleted job.
    # Waiting cover letters hold the letter text, so they go too.
    await db.tasks.delete_many({"job_id": job_id})


@router.put("/{job_id}/blind-screening", response_model=JobResponse)
async def set_job_blind_screening(job_id: str, body: BlindUpdate, user: AuthUser = Depends(get_current_user),
                                  job: dict = Depends(require_job_action("blind.manage"))):
    """Owners and admins: turn blind screening on or off for this job, or (null) follow the workspace setting."""
    reject_api_key(user)
    await db.jobs.update_one({"_id": job["_id"]}, {"$set": {"blind_screening": body.blind_screening}})
    return (await _with_candidate_counts([job_helper({**job, "blind_screening": body.blind_screening})]))[0]
