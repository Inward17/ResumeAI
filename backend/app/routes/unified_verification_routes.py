"""
Unified Verification Routes - read a candidate's stored verification result.
Verification itself runs inside the upload pipeline.
"""
from bson import ObjectId
from fastapi import APIRouter, Depends
from app.auth import AuthUser, get_current_user, require_candidate_access
from pydantic import BaseModel

from app.database import db
from app.org import access, job_filter
from app.services import app_resume, blind

router = APIRouter(prefix="/verification", tags=["unified-verification"])


async def _latest(candidate_id: str, user: AuthUser) -> dict | None:
    """The latest check of a resume kept by an application the caller can see: another job's upload
    may be about details this caller has no access to."""
    apps = await db.applications.find({"candidate_id": candidate_id}, {"job_id": 1, "resume": 1}).to_list(None)
    ids = [ObjectId(a["job_id"]) for a in apps if ObjectId.is_valid(a["job_id"])]
    jobs = {str(j["_id"]) async for j in db.jobs.find({"_id": {"$in": ids}, **job_filter(await access(user))}, {"_id": 1})}
    visible = [a.get("resume") for a in apps if a["job_id"] in jobs]
    versions = [app_resume.version(r) for r in visible if r]
    if not all(visible):
        # From before applications kept a resume: they show the candidate record, whose checks may
        # have been stored with or without a version
        versions += [None, app_resume.version(await db.candidates.find_one({"candidate_id": candidate_id}))]
    return await db.verification_data.find_one({"candidateId": candidate_id, "resumeVersion": {"$in": versions}},
                                               sort=[("updatedAt", -1)])


async def _shown(candidate_id: str, user: AuthUser, result: dict) -> dict:
    """Blind screening: only statuses, scores and scrubbed discrepancies; the raw GitHub, LinkedIn,
    web and profile data name the person in too many places to scrub."""
    masker = await blind.masker_for_candidate(candidate_id, user)
    if not masker:
        return result
    keep = ("candidateId", "createdAt", "updatedAt", "verificationStatus", "matchScore")
    return {**masker.redact({k: result.get(k) for k in keep}), "candidateId": candidate_id, "identity_hidden": True}


class VerificationStatusRequest(BaseModel):
    """Request to check verification status"""
    candidate_id: str


@router.post("/verification-status")
async def get_verification_status(request: VerificationStatusRequest, user: AuthUser = Depends(get_current_user)):
    """
    Check verification status for a candidate
    
    - **candidate_id**: Unique candidate identifier
    
    Returns verification status and data if available.
    """
    await require_candidate_access(request.candidate_id, user)
    
    result = await _latest(request.candidate_id, user)
    
    if not result:
        return {
            "status": "not_found",
            "candidateId": request.candidate_id,
            "message": "No verification data found"
        }
    
    # Remove MongoDB _id from response
    result.pop("_id", None)
    return {"status": "found", "data": await _shown(request.candidate_id, user, result)}


@router.get("/verification-status/{candidate_id}", dependencies=[Depends(require_candidate_access)])
async def get_verification_status_get(candidate_id: str, user: AuthUser = Depends(get_current_user)):
    """GET endpoint for verification status (for easy testing)"""
    result = await _latest(candidate_id, user)
    
    if not result:
        return {
            "status": "not_found",
            "candidateId": candidate_id,
            "message": "No verification data found"
        }
    
    result.pop("_id", None)
    return {"status": "found", "data": await _shown(candidate_id, user, result)}
