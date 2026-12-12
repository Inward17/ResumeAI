"""
Unified Verification Routes - read a candidate's stored verification result.
Verification itself runs inside the upload pipeline.
"""
from fastapi import APIRouter, Depends
from app.auth import AuthUser, get_current_user, require_candidate_access
from pydantic import BaseModel

from app.services import blind

router = APIRouter(prefix="/verification", tags=["unified-verification"])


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
    from app.database import db
    
    await require_candidate_access(request.candidate_id, user)
    
    # Not tied to a job: the latest check of any resume version
    result = await db.verification_data.find_one(
        {"candidateId": request.candidate_id}, sort=[("updatedAt", -1)]
    )
    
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
    from app.database import db
    
    # Not tied to a job: the latest check of any resume version
    result = await db.verification_data.find_one(
        {"candidateId": candidate_id}, sort=[("updatedAt", -1)]
    )
    
    if not result:
        return {
            "status": "not_found",
            "candidateId": candidate_id,
            "message": "No verification data found"
        }
    
    result.pop("_id", None)
    return {"status": "found", "data": await _shown(candidate_id, user, result)}
