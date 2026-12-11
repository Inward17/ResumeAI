"""
Fact Checker Routes — API endpoint for AI-powered claim verification.
Used by the FactCheckerBot frontend component during live interviews.
"""
from fastapi import APIRouter, Depends, HTTPException
from app.auth import AuthUser, get_current_user, refuse_sample, require_candidate_access
from app.database import db
from app.org import ensure_org
from app.services.quota import rate_limit, refund_quota, use_quota
from pydantic import BaseModel, Field

from app.services import blind
from app.services.fact_checker_service import AIServiceUnavailable, fact_check

router = APIRouter(prefix="/fact-checker", tags=["fact-checker"])


class FactCheckRequest(BaseModel):
    """Request body for the fact-check endpoint."""
    message: str = Field(min_length=1, max_length=2000)
    candidate_name: str = Field(default="the candidate", max_length=120)


@router.post("/{candidate_id}", dependencies=[Depends(require_candidate_access)])
async def check_fact(candidate_id: str, body: FactCheckRequest, user: AuthUser = Depends(get_current_user)):
    """
    Run the AI Fact Checker for a candidate.

    The service classifies the interviewer's prompt into one of 4 conditions
    and returns a verification response:
      1. general_qa — Follow-up questions / general discussion.
      2. verify_tech — Tech stack claim verification.
      3. verify_project — Project existence verification.
      4. verify_authenticity — Project ownership / originality check.
    """
    message = body.message.strip()
    if not message:
        raise HTTPException(400, "Message cannot be empty")
    refuse_sample(bool(await db.candidates.find_one({"candidate_id": candidate_id, "is_sample": True}, {"_id": 1})))
    await rate_limit(user.uid, "ai")
    org_id = await ensure_org(user)
    await use_quota(org_id, "ai_call", feature="fact_checker", user=user)

    # Blind screening: the AI gets the pseudonym, and the answer is scrubbed of the candidate's identifiers.
    # ponytail: the resume/GitHub context itself still goes to the AI (ownership checks need the handle)
    masker = await blind.masker_for_candidate(candidate_id, user)
    try:
        result = await fact_check(
            candidate_id=candidate_id,
            user_message=message,
            candidate_name=masker.pseudonym if masker else (body.candidate_name.strip() or "the candidate"),
        )
    except Exception as e:
        # No answer, no charge: give the AI call back however the check failed
        await refund_quota(org_id, "ai_call", feature="fact_checker")
        if isinstance(e, AIServiceUnavailable):
            raise HTTPException(503, "The AI service is down, so the fact checker can't answer right now. Try again later.")
        raise

    return {
        "status": "success",
        "response": masker.text(result["response"]) if masker else result["response"],
        "condition": result["condition"],
        "extracted_query": masker.text(result["extracted_query"]) if masker else result["extracted_query"],
    }
