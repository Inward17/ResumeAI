"""
Evaluation Routes — Store interview evaluation scores in the evaluations collection.
"""
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from app.auth import AuthUser, get_current_user, require_job_action, require_job_owner
from app.services import audit, erasure
from pydantic import BaseModel, Field, model_validator
from typing import List

from app.database import db
from app.services.status_history import move_to_interview

router = APIRouter(prefix="/jobs", tags=["evaluations"])


async def _require_application(job_id: str, candidate_id: str) -> None:
    """404 unless the candidate applied to this job and isn't being removed (the job's workspace is checked by require_job_owner)."""
    await erasure.require_active(job_id, candidate_id)


# Bounded, so NaN and Infinity (which JSON pages can't show) and values MongoDB can't store are refused
MAX_COUNT = 100_000


class QuestionEvaluation(BaseModel):
    question_id: int = Field(ge=-MAX_COUNT, le=MAX_COUNT)
    question: str
    total_tags: int = Field(ge=0, le=MAX_COUNT)
    selected_tags: List[str]
    score: float = Field(ge=0, le=1)  # selected / total


class EvaluationSubmission(BaseModel):
    candidate_name: str = ""
    job_title: str = ""
    questions: List[QuestionEvaluation]
    total_score: float = Field(ge=0, le=100)  # aggregate percentage
    total_selected: int = Field(ge=0, le=MAX_COUNT)
    total_possible: int = Field(ge=0, le=MAX_COUNT)

    @model_validator(mode="after")
    def _selected_within_possible(self):
        if self.total_selected > self.total_possible:
            raise ValueError("total_selected can't be more than total_possible")
        return self


@router.post("/{job_id}/candidates/{candidate_id}/evaluation", dependencies=[Depends(require_job_action("evaluation.write"))])
async def submit_evaluation(job_id: str, candidate_id: str, evaluation: EvaluationSubmission,
                            user: AuthUser = Depends(get_current_user)):
    """
    Store the interviewer's evaluation of a candidate.
    Saves per-question keyword scores and the aggregate score.
    """
    await _require_application(job_id, candidate_id)
    doc = {
        "job_id": job_id,
        "candidate_id": candidate_id,
        "candidate_name": evaluation.candidate_name,
        "job_title": evaluation.job_title,
        "questions": [q.model_dump() for q in evaluation.questions],
        "total_score": evaluation.total_score,
        "total_selected": evaluation.total_selected,
        "total_possible": evaluation.total_possible,
        "submitted_at": datetime.utcnow(),
    }

    # Upsert: one evaluation per candidate+job pair
    result = await db.evaluations.update_one(
        {"job_id": job_id, "candidate_id": candidate_id},
        {"$set": doc},
        upsert=True,
    )
    # A removal that started after the check above must not leave this behind
    await erasure.undo_if_removed(job_id, candidate_id, "evaluations", result)

    await audit.record(user, "evaluation.submitted", target={"job_id": job_id, "candidate_id": candidate_id},
                       details={"total_score": evaluation.total_score})
    # An interviewed candidate is at the Interview stage; later stages are left alone
    moved = await move_to_interview(job_id, candidate_id, user)

    print(f"[Evaluation] ✅ Stored evaluation for {candidate_id} → job {job_id}: {evaluation.total_score:.1f}%")

    return {
        "status": "success",
        "message": "Evaluation submitted",
        "total_score": evaluation.total_score,
        "candidate_status": "Interview" if moved else None,
    }


@router.get("/{job_id}/candidates/{candidate_id}/evaluation", dependencies=[Depends(require_job_owner)])
async def get_evaluation(job_id: str, candidate_id: str):
    """Retrieve a stored evaluation for a candidate+job pair."""
    await _require_application(job_id, candidate_id)
    doc = await db.evaluations.find_one(
        {"job_id": job_id, "candidate_id": candidate_id}
    )
    if not doc:
        raise HTTPException(404, "No evaluation found")

    doc.pop("_id", None)
    return {"status": "success", "evaluation": doc}
