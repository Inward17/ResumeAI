"""
Job Routes - CRUD operations for job postings
"""
import asyncio
import logging
from datetime import datetime
from typing import Annotated, List, Literal, Optional
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import AfterValidator, BaseModel, Field, StringConstraints
from pymongo.errors import DuplicateKeyError

from app.auth import AuthUser, get_current_user, require_job_action, visible_job
from app.database import db
from app.org import access, job_filter, reject_api_key, require_action
from app.services.quota import rate_limit
from app.services import audit
from app.services.candidate_status import SHORTLISTED_STATUSES
from app.services.job_deletion import remove_job

logger = logging.getLogger(__name__)

JobStatus = Literal["Active", "Draft", "Closed"]

EDITED_MEANWHILE = ("Someone else changed this job after you opened it, so your changes weren't saved. "
                    "Copy anything you want to keep, then close this and open the job again.")
MAX_SALARY = 10**12  # MongoDB stores at most 8-byte integers

router = APIRouter(prefix="/jobs", tags=["jobs"])


def _clean_skills(skills: List[str]) -> List[str]:
    """Without blanks and repeats (in any letter case): a blank skill matches every resume."""
    seen = {}
    for s in skills:
        if s:
            seen.setdefault(s.lower(), s)
    return list(seen.values())


Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
# Sent with every jobs list and to the AI, so it can't be endless
Description = Annotated[str, StringConstraints(max_length=20000)]
Short = Annotated[str, StringConstraints(max_length=200)]
Skills = Annotated[List[Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)]],
                   Field(max_length=100), AfterValidator(_clean_skills)]
SALARY_ORDER = "The minimum salary is higher than the maximum"


# Pydantic models
class JobCreate(BaseModel):
    job_title: Title
    job_description: Description
    required_skills: Skills
    preferred_skills: Optional[Skills] = []
    experience_level: Optional[Short] = None
    employment_type: Optional[Short] = None
    location: Optional[Short] = None
    is_active: bool = True
    # "Draft" jobs used to be saved as active (is_active was the only field)
    status: Optional[JobStatus] = None
    department: Optional[Short] = None
    salary_min: Optional[int] = Field(default=None, ge=0, le=MAX_SALARY)
    salary_max: Optional[int] = Field(default=None, ge=0, le=MAX_SALARY)


class JobUpdate(BaseModel):
    job_title: Optional[Title] = None
    job_description: Optional[Description] = None
    required_skills: Optional[Skills] = None
    preferred_skills: Optional[Skills] = None
    experience_level: Optional[Short] = None
    employment_type: Optional[Short] = None
    location: Optional[Short] = None
    is_active: Optional[bool] = None
    status: Optional[JobStatus] = None
    department: Optional[Short] = None
    salary_min: Optional[int] = Field(default=None, ge=0, le=MAX_SALARY)
    salary_max: Optional[int] = Field(default=None, ge=0, le=MAX_SALARY)
    # The version the edit started from (JobResponse.version); without it the last write wins
    version: Optional[int] = Field(default=None, ge=0, le=2**31)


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
    # Goes up with every edit; send it back in PUT so an edit can't overwrite one it hasn't seen
    version: int = 0


class BlindUpdate(BaseModel):
    blind_screening: Optional[bool] = None


def job_helper(job: dict) -> dict:
    """Convert MongoDB document to response format"""
    return {
        "id": str(job["_id"]),
        "job_title": job.get("job_title", ""),
        "job_description": job.get("job_description", ""),
        "required_skills": job.get("required_skills") or [],
        "preferred_skills": job.get("preferred_skills") or [],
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
        "version": job.get("version") or 0,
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


def _check_salary(job: dict) -> None:
    if job.get("salary_min") is not None and job.get("salary_max") is not None and job["salary_min"] > job["salary_max"]:
        raise HTTPException(400, SALARY_ORDER)


async def _jd_embedding(jd_text: str) -> list:
    """The job description's embedding; 503 when the embedding model can't be reached."""
    from app.services.embedding_service import EmbeddingUnavailable, generate_embedding
    try:
        return await asyncio.to_thread(generate_embedding, jd_text)
    except EmbeddingUnavailable:
        logger.warning("Job description embedding unavailable", exc_info=True)
        raise HTTPException(503, "Skill matching is unavailable right now, so the job couldn't be saved. Try again shortly.")


@router.post("", response_model=JobResponse)
async def create_job(job: JobCreate, user: AuthUser = Depends(get_current_user),
                     idempotency_key: Optional[str] = Header(default=None, max_length=100)):
    """Create a new job posting.

    With an ``Idempotency-Key`` header, sending the same request again (its answer got lost)
    returns the job the first one made instead of a second job.
    """
    acc = await access(user)
    require_action(acc, "job.create")
    same_request = {"org_id": acc["org_id"], "owner_uid": user.uid, "create_key": idempotency_key}
    if idempotency_key and (made := await db.jobs.find_one(same_request)):
        return (await _with_candidate_counts([job_helper(made)]))[0]
    await rate_limit(user.uid, "job_create")
    job_data = _sync_status(job.model_dump())
    job_data["preferred_skills"] = job.preferred_skills or []  # null means none
    _check_salary(job_data)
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
    job_data["jd_embedding"] = await _jd_embedding(jd_text)
    
    if idempotency_key:
        job_data["create_key"] = idempotency_key
    try:
        result = await db.jobs.insert_one(job_data)
    except DuplicateKeyError:  # the same request, sent twice at once
        made = await db.jobs.find_one(same_request)
        if not made:
            raise
        return (await _with_candidate_counts([job_helper(made)]))[0]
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
    version = update_data.pop("version", None)
    for key in ("job_title", "job_description", "required_skills", "preferred_skills", "status", "is_active"):
        if update_data.get(key) is None:
            update_data.pop(key, None)
    update_data = _sync_status(update_data)
    if {"salary_min", "salary_max"} & update_data.keys():
        _check_salary({**existing_job, **update_data})

    # Candidates are scored against the embedding, so keep it in step with the text
    # (the frontend sends every field, so compare values rather than keys)
    if any(key in update_data and update_data[key] != existing_job.get(key)
           for key in ("job_title", "job_description", "required_skills", "preferred_skills")):
        merged = {**existing_job, **update_data}
        jd_text = f"{merged.get('job_title', '')} {merged.get('job_description', '')} " + \
                  f"required skills: {', '.join(merged.get('required_skills') or [])} " + \
                  f"preferred skills: {', '.join(merged.get('preferred_skills') or [])}"
        update_data["jd_embedding"] = await _jd_embedding(jd_text)

    if update_data:
        # A job saved before versions existed has none, which counts as 0
        seen = {} if version is None else {"version": version or {"$in": [0, None]}}
        saved = await db.jobs.update_one({"_id": obj_id, **seen}, {"$set": update_data, "$inc": {"version": 1}})
        if not saved.matched_count:
            now = await db.jobs.find_one({"_id": obj_id})
            if not now:
                raise HTTPException(404, "Job not found")
            # Already as asked: this is the same edit sent again after its answer got lost
            if any(now.get(k) != v for k, v in update_data.items() if k != "jd_embedding"):
                raise HTTPException(409, EDITED_MEANWHILE)
            return (await _with_candidate_counts([job_helper(now)]))[0]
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
    await remove_job(job, job_id, user)
    return {"message": "Job deleted successfully"}


@router.put("/{job_id}/blind-screening", response_model=JobResponse)
async def set_job_blind_screening(job_id: str, body: BlindUpdate, user: AuthUser = Depends(get_current_user),
                                  job: dict = Depends(require_job_action("blind.manage"))):
    """Owners and admins: turn blind screening on or off for this job, or (null) follow the workspace setting."""
    reject_api_key(user)
    await db.jobs.update_one({"_id": job["_id"]}, {"$set": {"blind_screening": body.blind_screening}})
    await audit.record(user, "job.blind_changed", job["org_id"], target={"job_id": job_id},
                       details={"enabled": body.blind_screening})  # null: follows the workspace
    return (await _with_candidate_counts([job_helper({**job, "blind_screening": body.blind_screening})]))[0]
