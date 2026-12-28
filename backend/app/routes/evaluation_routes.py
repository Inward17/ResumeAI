"""
Evaluation routes: how many of the expected points a candidate covered, one evaluation per interviewer.

The score is worked out here from the ticked points; numbers sent by the client are ignored.
A candidate's interview score is the average of the interviewers' scores (resume.py, get_job_candidates).
"""
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException
from app.auth import AuthUser, get_current_user, require_job_action, require_job_owner
from app.org import access
from app.services import audit, erasure
from pydantic import BaseModel, Field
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
    question: str = Field(max_length=2000)
    total_tags: int = Field(ge=0, le=50)
    selected_tags: List[str] = Field(max_length=50)


class EvaluationSubmission(BaseModel):
    candidate_name: str = ""
    job_title: str = ""
    questions: List[QuestionEvaluation] = Field(max_length=50)


def _score(questions: List[QuestionEvaluation]) -> dict:
    """The stored questions and totals, from the ticked points only. 400 when they can't be right."""
    rows, selected, possible = [], 0, 0
    for q in questions:
        tags = list(dict.fromkeys(q.selected_tags))
        if len(tags) > q.total_tags:
            raise HTTPException(400, "More points are ticked than the question has")
        selected, possible = selected + len(tags), possible + q.total_tags
        rows.append({**q.model_dump(), "selected_tags": tags, "score": len(tags) / q.total_tags if q.total_tags else 0})
    if not possible:
        raise HTTPException(400, "There are no points to score")
    return {"questions": rows, "total_selected": selected, "total_possible": possible,
            "total_score": round(100 * selected / possible)}


async def _adopt_unsigned(job_id: str, candidate_id: str, uid: str) -> None:
    """Evaluations saved before the submitter was stored: the activity log says who it was. If it
    was this person, make it theirs, so submitting again replaces it instead of adding a second."""
    pair = {"job_id": job_id, "candidate_id": candidate_id}
    unsigned = await db.evaluations.find_one({**pair, "submitted_by": None}, {"submitted_at": 1})
    if not (unsigned or {}).get("submitted_at"):
        return
    # The event is written right after the evaluation is saved; a later one is another submission
    event = await db.audit_events.find_one(
        {"action": "evaluation.submitted", "target.job_id": job_id, "target.candidate_id": candidate_id,
         "at": {"$gte": unsigned["submitted_at"], "$lte": unsigned["submitted_at"] + timedelta(minutes=1)}}, sort=[("at", 1)])
    if ((event or {}).get("actor") or {}).get("uid") == uid and not await db.evaluations.find_one({**pair, "submitted_by": uid}, {"_id": 1}):
        await db.evaluations.update_one({**pair, "submitted_by": None}, {"$set": {"submitted_by": uid}})


@router.post("/{job_id}/candidates/{candidate_id}/evaluation", dependencies=[Depends(require_job_action("evaluation.write"))])
async def submit_evaluation(job_id: str, candidate_id: str, evaluation: EvaluationSubmission,
                            user: AuthUser = Depends(get_current_user)):
    """
    Store the interviewer's evaluation of a candidate.
    One per interviewer: submitting again replaces only their own.
    """
    await _require_application(job_id, candidate_id)
    totals = _score(evaluation.questions)
    await _adopt_unsigned(job_id, candidate_id, user.uid)
    doc = {
        "job_id": job_id,
        "candidate_id": candidate_id,
        "candidate_name": evaluation.candidate_name,
        "job_title": evaluation.job_title,
        "submitted_by": user.uid,
        "submitted_by_name": user.name or user.email or "Interviewer",
        **totals,
        "submitted_at": datetime.utcnow(),
    }

    result = await db.evaluations.update_one(
        {"job_id": job_id, "candidate_id": candidate_id, "submitted_by": user.uid},
        {"$set": doc},
        upsert=True,
    )
    # A removal that started after the check above must not leave this behind
    await erasure.undo_if_removed(job_id, candidate_id, "evaluations", result)

    await audit.record(user, "evaluation.submitted", target={"job_id": job_id, "candidate_id": candidate_id},
                       details={"total_score": totals["total_score"]})
    # An interviewed candidate is at the Interview stage; later stages are left alone
    moved = await move_to_interview(job_id, candidate_id, user)

    print(f"[Evaluation] ✅ Stored evaluation for {candidate_id} → job {job_id}: {totals['total_score']}%")

    return {
        "status": "success",
        "message": "Evaluation submitted",
        "total_score": totals["total_score"],
        "candidate_status": "Interview" if moved else None,
    }


@router.get("/{job_id}/candidates/{candidate_id}/evaluation", dependencies=[Depends(require_job_owner)])
async def get_evaluation(job_id: str, candidate_id: str, user: AuthUser = Depends(get_current_user)):
    """The caller's own evaluation (404 if there is none and nobody else's to report) and who else submitted one.

    Interviewers don't see the others' scores until they have submitted theirs."""
    await _require_application(job_id, candidate_id)
    await _adopt_unsigned(job_id, candidate_id, user.uid)
    docs = await db.evaluations.find({"job_id": job_id, "candidate_id": candidate_id}, {"_id": 0}).to_list(100)
    mine = next((d for d in docs if d.get("submitted_by") == user.uid), None)
    rest = [d for d in docs if d is not mine]
    if not docs:
        raise HTTPException(404, "No evaluation found")
    hide = not mine and (await access(user))["role"] == "interviewer"
    return {"status": "success", "evaluation": mine, "others": [
        {"name": d.get("submitted_by_name") or "Interviewer not recorded", "submitted_at": d.get("submitted_at"),
         "total_score": None if hide else d.get("total_score")} for d in rest]}
