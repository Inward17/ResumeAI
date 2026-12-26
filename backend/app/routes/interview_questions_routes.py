"""
Interview Questions Routes — API endpoint for generating AI-powered interview questions.
Uses Groq API, caches results in the applications collection.
"""
import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from app.auth import AuthUser, get_current_user, refuse_sample, require_job_action
from app.org import ensure_org
from app.services.quota import rate_limit, refund_quota, use_quota
from bson import ObjectId

from app.database import db
from app.services import app_resume, blind
from app.services.interview_questions_service import generate_interview_questions

router = APIRouter(prefix="/jobs", tags=["interview-questions"])

# One run per candidate and job at a time; a run whose server died frees the next one after this long.
# Longer than the AI calls can take (services/llm.py: 30 s and 60 s, two attempts each).
RUN_LIMIT = timedelta(minutes=4)
WAIT_STEP_SECONDS = 1
RUNNING = "interview_questions_run_at"
DONE_RUN = "interview_questions_run"  # id of the run that made the saved questions
AI_DOWN = "The AI service is down or at its usage limit, so interview questions can't be generated right now. Try again later."


async def _claim_run(application: dict) -> datetime | None:
    """Reserve the AI run for this application, or None while another request has it."""
    now = datetime.utcnow().replace(microsecond=0)
    claimed = await db.applications.update_one(
        {"_id": application["_id"], "$or": [{RUNNING: None}, {RUNNING: {"$lt": now - RUN_LIMIT}}]},
        {"$set": {RUNNING: now}})
    return now if claimed.modified_count else None


async def _wait_for_run(application_id) -> dict | None:
    """The application once the other request's run is over (None if the candidate was removed meanwhile)."""
    for _ in range(int(RUN_LIMIT.total_seconds() / WAIT_STEP_SECONDS)):
        await asyncio.sleep(WAIT_STEP_SECONDS)
        application = await db.applications.find_one({"_id": application_id})
        if not application or not application.get(RUNNING):
            return application
    raise HTTPException(503, AI_DOWN)


@router.get("/{job_id}/candidates/{candidate_id}/interview-questions", dependencies=[Depends(require_job_action("interview.questions"))])
async def get_interview_questions(job_id: str, candidate_id: str, regenerate: bool = False,
                                  user: AuthUser = Depends(get_current_user)):
    """
    Get AI-generated interview questions for a candidate + job pair.
    Generates via Groq on first call, then caches in applications collection.

    Cached questions are "stale" when the cover letter analysis changed since they
    were generated; they are only regenerated when the caller asks (regenerate=true).
    """
    await rate_limit(user.uid, "ai")

    # ── 1. Check cache ───────────────────────────────────────────────────
    application = await db.applications.find_one({
        "job_id": job_id,
        "candidate_id": candidate_id,
    })

    # Only candidates who applied to this job; 404 so other workspaces' ids aren't revealed
    if not application:
        raise HTTPException(404, "Candidate not found")
    letter = application.get("cover_letter") or {}
    letter_at = letter.get("analyzed_at") if letter.get("analysis_status") == "done" else None
    cached = application.get("interview_questions")
    # Blind screening: questions shown masked, and generated without the name, school or contact details
    masker = await blind.masker(job_id, candidate_id)
    hide = masker.redact if masker else (lambda v: v)
    if cached and not regenerate:
        stale = application.get("interview_questions_cover_letter_at") != letter_at
        return {"status": "success", "questions": hide(cached), "cached": True, "stale": stale}

    # ── 2. Fetch context data ────────────────────────────────────────────
    # Job
    try:
        job = await db.jobs.find_one({"_id": ObjectId(job_id)})
    except Exception:
        raise HTTPException(400, "Invalid job ID")
    if not job:
        raise HTTPException(404, "Job not found")

    # Candidate
    candidate = await db.candidates.find_one({"candidate_id": candidate_id})
    if not candidate:
        raise HTTPException(404, "Candidate not found")
    # The resume this application was scored on, not another job's later upload
    candidate = app_resume.overlay(candidate, application)

    # Verification data (optional — may not exist)
    verification = await app_resume.verification(candidate_id, candidate)

    # ── 3. Generate questions via Groq ───────────────────────────────────
    # Only uncached requests reach Groq, so only they count against the daily quota
    refuse_sample(application.get("is_sample"))
    org_id = await ensure_org(user)
    run = await _claim_run(application)
    # A repeated click, a second tab or a colleague: take the answer already on its way, so it's paid for once.
    # Re-read after claiming too, for a run that ended between the first read and the claim.
    try:
        now = await (db.applications.find_one({"_id": application["_id"]}) if run else _wait_for_run(application["_id"]))
        if not now:
            raise HTTPException(404, "Candidate not found")
        fresh = now.get("interview_questions")
        # By run, not by content: a new run may well come back with the same questions
        if fresh and (now.get(DONE_RUN) != application.get(DONE_RUN) or not cached):
            return {"status": "success", "questions": hide(fresh), "cached": True,
                    "stale": now.get("interview_questions_cover_letter_at") != letter_at}
        if not run:
            raise HTTPException(503, AI_DOWN)  # the run we waited for failed

        await use_quota(org_id, "ai_call", feature="interview_questions", user=user)
        print(f"[InterviewQ] Generating questions for candidate={candidate_id}, job={job_id}...")
        try:
            questions = await generate_interview_questions(
                job=dict(job),
                candidate=hide(dict(candidate)),
                verification=dict(verification) if verification else None,
                cover_letter=letter.get("analysis") if letter_at else None,
            )
        except Exception:
            await refund_quota(org_id, "ai_call", feature="interview_questions")
            raise

        if questions:
            # ── 4. Cache on the existing application (never create one) ──────
            await db.applications.update_one(
                {"_id": application["_id"]},
                {"$set": {"interview_questions": questions, "interview_questions_cover_letter_at": letter_at,
                          DONE_RUN: uuid4().hex}},
            )
            print(f"[InterviewQ] ✅ Cached {len(questions)} questions for {candidate_id}")
            return {"status": "success", "questions": hide(questions), "cached": False, "stale": False}
        # No made-up fallback: the interviewer should know the AI part isn't working
        await refund_quota(org_id, "ai_call", feature="interview_questions")
        raise HTTPException(503, AI_DOWN)
    finally:
        if run:  # only our own claim: a run that took too long may have been replaced
            await db.applications.update_one({"_id": application["_id"], RUNNING: run}, {"$unset": {RUNNING: ""}})
