import asyncio
import logging
import os
import uuid
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from typing import List, Dict, Optional
from urllib.parse import quote
from datetime import datetime
from fastapi import APIRouter, Depends, File, UploadFile, HTTPException
from app import telemetry
from fastapi.responses import JSONResponse, Response
from app.auth import AuthUser, get_current_user, require_job_action, require_job_owner
from app.database import db
from app.services.coding_profiles import profile_url
from app.services import portfolios as portfolio_checks
from app.utils.fast_json import json_response
from app.utils.file_utils import (content_matches_type)
from app.services.quota import rate_limit, refund_quota, use_quota
from app.org import ensure_org, reject_api_key
from app.services.task_queue import task_queue, TERMINAL_STATUSES, UPLOADS_ONLY
from app.services import blind, cover_letter_service
from app.services import erasure, object_store, retention, upload_store
from app.services.status_history import set_status
from app.services import audit
from app.services import app_resume
from app.utils.work_dates import impossible_dates

logger = logging.getLogger(__name__)

# Gemini concurrency, retries and rate-limit backoff are handled in
# app.services.parser; the number of resumes processed at once is set by
# RESUME_WORKERS in app.services.task_queue.

# Capped at 15: each upload is stored as one MongoDB document (16 MB limit, app.services.upload_store)
MAX_UPLOAD_MB = min(int(os.getenv("MAX_UPLOAD_MB", "10")), 15)
MAX_FILES_PER_UPLOAD = int(os.getenv("MAX_FILES_PER_UPLOAD", "50"))



def _split_skills(skills) -> List[str]:
    if isinstance(skills, list):
        items = skills
    elif isinstance(skills, str):
        items = skills.split(",")
    else:
        return []
    return list(dict.fromkeys(s.strip() for s in items if isinstance(s, str) and s.strip()))


router = APIRouter(prefix="/jobs", tags=["resume"])




from app.services.candidate_removal import IN_FLIGHT, remove_candidate, tasks_of
from app.services.candidate_status import CANDIDATE_STATUSES, normalize_status
from app.services.resume_pipeline import RESUMES_DIR, _verify_task_id


UPLOAD_SAVE_CONCURRENCY = 4  # files written to MongoDB at once per request (memory: up to 4 x MAX_UPLOAD_MB)


async def _file_problem(file: UploadFile, max_bytes: int) -> tuple | None:
    """(HTTP status, reason) when the file can't be a resume, judged by its type, size and first bytes."""
    ext = file.filename.lower().split(".")[-1]
    if ext not in ("pdf", "docx", "doc", "txt"):
        return 400, f"Unsupported file type: {ext[:20]}"
    too_big = (413, f"larger than {MAX_UPLOAD_MB} MB")
    if file.size is not None and file.size > max_bytes:
        return too_big
    # One file in memory at a time; file.size can be None, so never read past the limit
    content = await file.read(max_bytes + 1)
    await file.seek(0)
    if len(content) > max_bytes:
        return too_big
    if not content_matches_type(ext, content):
        return 400, f"not a valid .{ext} file"
    return None


@router.post("/{job_id}/upload")
async def upload_resumes(
    job_id: str,
    files: List[UploadFile] = File(...),
    user: AuthUser = Depends(get_current_user),
    job: dict = Depends(require_job_action("candidate.upload")),
):
    """Upload resumes; each one is queued and processed by the task workers."""
    if (job.get("status") or ("Active" if job.get("is_active", True) else "Closed")) == "Closed":
        raise HTTPException(409, "This job is closed. Reopen it to upload resumes.")
    await rate_limit(user.uid, "upload")
    if len(files) > MAX_FILES_PER_UPLOAD:
        raise HTTPException(400, f"Too many files: upload at most {MAX_FILES_PER_UPLOAD} per request")
    max_bytes = MAX_UPLOAD_MB * 1024 * 1024
    # Files that can't be used are left out and reported; the rest of the batch goes on
    good, skipped = [], []
    for file in files:
        if not file.filename:
            raise HTTPException(400, "Every file needs a filename")
        problem = await _file_problem(file, max_bytes)
        if problem:
            skipped.append({"filename": os.path.basename(file.filename), "reason": problem[1]})
            if len(skipped) == len(files):  # nothing usable: say why
                raise HTTPException(problem[0], " ".join(f'{s["filename"]}: {s["reason"]}.' for s in skipped[:5]))
        else:
            good.append(file)
    files = good

    # The permission check loaded the job from the caller's workspace (and refused one being
    # deleted), so its org_id is the caller's: no second workspace lookup
    org_id = job["org_id"]
    await use_quota(org_id, "resume_upload", len(files), feature="resume_parsing", user=user)

    saved = []
    tasks = []
    slots = asyncio.Semaphore(UPLOAD_SAVE_CONCURRENCY)

    async def store(file: UploadFile, unique_name: str):
        # In the database only, so any instance can process it and deleting it there deletes it everywhere
        async with slots:
            await upload_store.save(unique_name, await file.read())

    writes = []
    for file in files:
        # Generate unique candidate_id using UUID
        candidate_id = str(uuid.uuid4())
        safe_name = os.path.basename(file.filename)
        unique_name = f"{candidate_id}_{safe_name}"
        writes.append(store(file, unique_name))

        tasks.append({
            "task_id": candidate_id,
            "job_id": job_id,
            "org_id": org_id,  # the queue shares workers fairly between workspaces
            "owner_uid": user.uid,
            "filename": unique_name,
            "original_filename": safe_name,
            "type": "parse_and_verify",
            "status": "queued",
            "attempts": 0,
            "created_at": datetime.utcnow(),
            # The worker's spans join this upload's trace
            "trace_context": telemetry.trace_carrier(),
        })
        saved.append({
            "filename": file.filename, 
            "stored_as": unique_name,
            "candidate_id": candidate_id
        })
    async def discard_batch(message: str):
        """Nothing was uploaded: remove the files already stored and give the charged uploads back."""
        for t in tasks:
            try:
                await upload_store.delete(t["filename"], RESUMES_DIR)
            except Exception:  # the TTL index removes it within the day anyway
                logger.warning("Couldn't remove unqueued upload %s", t["filename"], exc_info=True)
        await refund_quota(org_id, "resume_upload", len(files), feature="resume_parsing")
        raise HTTPException(503, message)

    # Every save settles before anything is queued: if one fails, the files already stored
    # are removed and the charged uploads given back, so nothing is left half-uploaded
    results = await asyncio.gather(*writes, return_exceptions=True)
    failed = [r for r in results if isinstance(r, BaseException)]
    if failed:
        logger.error("Upload of %d files failed to store %d", len(files), len(failed), exc_info=failed[0])
        await discard_batch("Couldn't store the files, so nothing was uploaded. Try again shortly.")

    # Queue parsing + verification; workers pick these up immediately
    if tasks:
        try:
            await db.tasks.insert_many(tasks)
        except Exception:
            # insert_many may have queued some before failing: take those back too
            logger.error("Queueing %d uploaded files failed", len(tasks), exc_info=True)
            try:
                await db.tasks.delete_many({"task_id": {"$in": [t["task_id"] for t in tasks]}, "status": "queued"})
            except Exception:
                logger.warning("Couldn't remove partly queued upload tasks", exc_info=True)
            await discard_batch("Couldn't queue the files, so nothing was uploaded. Try again shortly.")
        task_queue.notify()
        await audit.record(user, "candidate.uploaded", org_id, target={"job_id": job_id},
                           details={"task_ids": [t["task_id"] for t in tasks]})
    
    return {"status": "accepted", "saved": saved, "skipped": skipped}


async def _task_status_counts(job_id: str) -> dict:
    """Task count per raw status; covered by the (job_id, status) index, so no documents are read."""
    return {row["_id"]: row["n"] async for row in db.tasks.aggregate([
        {"$match": {"job_id": job_id, **UPLOADS_ONLY}},
        {"$group": {"_id": "$status", "n": {"$sum": 1}}},
    ])}


@router.get("/{job_id}/tasks", dependencies=[Depends(require_job_owner)])
async def get_job_tasks(job_id: str, limit: int = 200):
    """Processing progress for uploaded resumes (the frontend polls this).

    no-store: the task list holds resume file names, which often carry the candidate's name.
    """
    recent_cursor = db.tasks.find(
        {"job_id": job_id, **UPLOADS_ONLY},
        {"_id": 0, "task_id": 1, "original_filename": 1, "filename": 1, "status": 1,
         "error": 1, "created_at": 1, "completed_at": 1, "resolved_candidate_id": 1},
    ).sort("created_at", -1)
    max_items = min(max(limit, 1), 1000)

    by_status, recent = await asyncio.gather(
        _task_status_counts(job_id),
        recent_cursor.to_list(length=max_items),
    )
    if by_status.get(cover_letter_service.PENDING):
        # Rare recovery path: only when a letter is still waiting for its resume
        await cover_letter_service.expire_waiting_letters(job_id)
        by_status = await _task_status_counts(job_id)

    counts = {"queued": 0, "processing": 0, "done": 0, "failed": 0}
    for status, n in by_status.items():
        if status == "queued":
            counts["queued"] += n
        elif status in ("done", "verification_failed", cover_letter_service.ATTACHED, cover_letter_service.UNPAIRED):
            # verification_failed still creates the candidate (with unverified scores)
            counts["done"] += n
        elif status in TERMINAL_STATUSES:
            counts["failed"] += n
        else:  # processing / parsed / verifying / cover letter waiting
            counts["processing"] += n

    # Blind screening: a resume's file name often is the candidate's name. Shown only once the
    # resolved candidate's application here is revealed (not while parsing, failed or unmatched).
    hidden = await blind.hidden_pairs((job_id, t.get("resolved_candidate_id")) for t in recent) if recent else set()
    for t in recent:
        if (job_id, t.pop("resolved_candidate_id", None)) in hidden:
            t["original_filename"] = t["filename"] = None
        for dt_key in ("created_at", "completed_at"):
            val = t.get(dt_key)
            if isinstance(val, datetime):
                t[dt_key] = val.isoformat()

    return JSONResponse({
        "job_id": job_id,
        "counts": {**counts, "total": sum(counts.values())},
        # Included in "done"; these letters need attaching by hand
        "unpaired_cover_letters": by_status.get(cover_letter_service.UNPAIRED, 0),
        "tasks": recent,
    }, headers={"Cache-Control": "no-store"})


@router.put("/{job_id}/candidates/{candidate_id}/status", dependencies=[Depends(require_job_action("candidate.status"))])
async def update_candidate_status(job_id: str, candidate_id: str, status_update: dict,
                                  user: AuthUser = Depends(get_current_user)):
    """Update candidate application status (recorded in its status history)"""
    new_status = normalize_status(status_update.get("status"))
    if not new_status:
        raise HTTPException(400, f"Status must be one of: {', '.join(CANDIDATE_STATUSES)}")

    found, _ = await set_status(job_id, candidate_id, new_status, user, source=audit.source_for(user))
    if not found:
        raise HTTPException(404, "Application not found")
        
    # Rejecting doesn't cancel a booked interview (that emails the candidate): say it is still there
    booked = await db.interviews.find_one({"job_id": job_id, "candidate_id": candidate_id, "status": "scheduled",
                                           "end": {"$gte": datetime.utcnow()}}, {"_id": 1}) if new_status == "Rejected" else None
    return {"status": "success", "new_status": new_status, "interview_still_booked": bool(booked)}


@router.get("/{job_id}/candidates/{candidate_id}/history")
async def get_status_history(job_id: str, candidate_id: str, job: dict = Depends(require_job_owner),
                             user: AuthUser = Depends(get_current_user)):
    """Decision history shown in the candidate dossier, newest first: who or what set each status.

    The dossier loads this when it opens, so it is also where dossier views are recorded."""
    app = await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id}, {"status_history": 1})
    if not app:
        raise HTTPException(404, "Application not found")
    entries = [e for e in app.get("status_history") or [] if isinstance(e, dict)]
    uids = list({e["by"] for e in entries if e.get("by")})
    names = {m["uid"]: m.get("name") or m.get("email")
             async for m in db.org_members.find({"org_id": job.get("org_id"), "uid": {"$in": uids}}, {"uid": 1, "name": 1, "email": 1})}
    await audit.record(user, "candidate.viewed", job.get("org_id"), target={"job_id": job_id, "candidate_id": candidate_id})
    return {"history": [{
        "status": normalize_status(e.get("status")) or e.get("status"), "at": e.get("at"),
        # Recorded before sources were: unknown. A stored `by` doesn't show a person chose it
        # (automatic evaluation moves were stored with the user's id too).
        "source": e.get("source") or (None if e.get("legacy") else "unknown"),
        "by": names.get(e.get("by"), "Former member" if e.get("by") else None), "legacy": bool(e.get("legacy")),
    } for e in reversed(entries)]}


_FILE_TYPES = {"pdf": "application/pdf", "doc": "application/msword", "txt": "text/plain; charset=utf-8",
               "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}


@router.get("/{job_id}/candidates/{candidate_id}/resume-file")
async def download_resume_file(job_id: str, candidate_id: str, job: dict = Depends(require_job_owner),
                               user: AuthUser = Depends(get_current_user)):
    """The original file of the resume this application is scored on (kept when R2 is configured).

    For anyone who can see the candidate's details in this job; recorded in the activity log. Not
    workspace API keys (a copy of personal data goes to a signed-in person), and not while blind
    screening hides who the candidate is: the file can't be masked.
    """
    reject_api_key(user)
    await rate_limit(user.uid, "resume_file")
    app = await erasure.require_active(job_id, candidate_id, {"resume.filename": 1})
    if await blind.masked_pairs([(job_id, candidate_id)]):
        raise HTTPException(403, "Blind screening hides this candidate's identity, so their resume can't be downloaded yet.")
    name = (app.get("resume") or {}).get("filename")
    # The record must be this application's own, whatever file name the application holds
    if not name or not await db.resume_files.find_one({"_id": name, "job_id": job_id, "candidate_id": candidate_id}, {"_id": 1}):
        raise HTTPException(404, "The original file of this resume isn't stored.")
    try:
        content = await upload_store.read(name)
    except upload_store.UploadMissing:
        raise HTTPException(404, "The original file of this resume isn't stored.")
    except object_store.StorageError as e:
        logger.warning("Resume file download failed: %s", e)
        raise HTTPException(503, "Resume files can't be reached right now. Try again shortly.")
    await audit.record(user, "candidate.resume_downloaded", job.get("org_id"),
                       target={"job_id": job_id, "candidate_id": candidate_id})
    shown = upload_store.display_name(name)
    return Response(content, media_type=_FILE_TYPES.get(shown.rsplit(".", 1)[-1].lower(), "application/octet-stream"),
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(shown, safe='')}",
                             "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


@router.delete("/{job_id}/candidates/{candidate_id}")
async def delete_candidate(job_id: str, candidate_id: str, job: dict = Depends(require_job_action("candidate.delete")),
                           user: AuthUser = Depends(get_current_user)):
    """Permanently remove a candidate from a job, with everything stored about that application.

    When the candidate has no application left in any job, their resume data and
    verification results are purged too. Refused (409) while the resume is still being
    screened or an interview is booked, so nothing recreates the data or is left on a calendar.
    The application's removal lease (app.services.erasure) keeps bookings, evaluations and
    scorecards from crossing the removal.
    """
    reject_api_key(user)  # irreversible erasure: a signed-in person, not an integration
    return await remove_candidate(job_id, candidate_id, job.get("org_id"), actor=user)


VERIFY_PATH = "/{job_id}/candidates/{candidate_id}/verify"


@router.post(VERIFY_PATH, status_code=202)
async def start_verification(job_id: str, candidate_id: str, full: bool = False,
                             job: dict = Depends(require_job_action("candidate.verify")),
                             user: AuthUser = Depends(get_current_user)):
    """Verify (or retry verifying) one candidate without re-uploading, through the task queue.

    Re-runs only the sources that couldn't be checked last time; ``full=true`` re-runs all.
    One run per candidate at a time (409 otherwise); rate-limited; counts one verification run.
    """
    if not await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id}, {"_id": 1}):
        raise HTTPException(404, "Candidate not found")
    await rate_limit(user.uid, "verify")
    busy = HTTPException(409, "This candidate is already being checked. Wait for it to finish.")
    if await db.tasks.find_one(tasks_of(candidate_id, status={"$in": IN_FLIGHT}), {"_id": 1}):
        raise busy
    org_id = job.get("org_id") or await ensure_org(user)
    await use_quota(org_id, "verification", feature="verification", user=user)
    task_id = _verify_task_id(candidate_id)
    try:
        # Atomic claim: a finished task is reset, a running one makes the insert hit the unique task_id
        await db.tasks.update_one(
            {"task_id": task_id, "status": {"$in": TERMINAL_STATUSES}},
            {"$set": {"task_id": task_id, "type": "verify", "resolved_candidate_id": candidate_id,
                      "job_id": job_id, "org_id": org_id, "only_failed": not full, "owner_uid": user.uid,
                      "status": "queued", "attempts": 0, "created_at": datetime.utcnow(), "error": None},
             "$unset": {"completed_at": "", "worker_id": ""}},
            upsert=True,
        )
    except DuplicateKeyError:
        await refund_quota(org_id, "verification", feature="verification")
        raise busy
    task_queue.notify()
    return {"status": "queued", "only_failed": not full}


@router.get(VERIFY_PATH, dependencies=[Depends(require_job_owner)])
async def verification_progress(job_id: str, candidate_id: str):
    """State of the candidate's latest Verify run: queued / processing / verifying / done / verification_failed, or None."""
    if not await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id}, {"_id": 1}):
        raise HTTPException(404, "Candidate not found")
    task = await db.tasks.find_one({"task_id": _verify_task_id(candidate_id)}, {"status": 1, "error": 1})
    return {"status": (task or {}).get("status"), "error": (task or {}).get("error")}


async def _verification_by_candidate(collection, candidate_ids: List[str]) -> Dict[str, List[dict]]:
    """Fetch verification docs for many candidates in one query (docs use either id field name),
    every resume version's (app.services.app_resume.pick chooses one)."""
    by_id: Dict[str, List[dict]] = {}
    cursor = db[collection].find(
        {"$or": [{"candidateId": {"$in": candidate_ids}}, {"candidate_id": {"$in": candidate_ids}}]},
        {"candidateId": 1, "candidate_id": 1, "resumeVersion": 1, "verificationStatus": 1, "matchScore": 1,
         "codingProfilesData": 1, "portfoliosData": 1},
    )
    async for doc in cursor:
        cid = doc.get("candidateId") or doc.get("candidate_id")
        by_id.setdefault(cid, []).append(doc)
    return by_id


_CODING_FIELDS = ("platform", "handle", "status", "name", "rating", "max_rating", "title", "max_title",
                  "stars", "problems_solved", "contests", "issues", "checked_at")


def _coding_profiles_summary(candidate: dict | None, verification: dict | None) -> List[dict]:
    """Coding profiles for the dossier: checked results, or the listed handles while pending.

    The profile link is rebuilt from the validated handle, never taken from stored data.
    """
    checked = (verification or {}).get("codingProfilesData") or []
    if not checked:
        checked = [{"platform": p, "handle": h, "status": "pending"}
                   for p, h in ((candidate or {}).get("coding_profiles") or {}).items()]
    out = []
    for p in checked:
        try:
            url = profile_url(p.get("platform"), p.get("handle"))
        except (KeyError, ValueError):
            continue
        out.append({**{k: p.get(k) for k in _CODING_FIELDS}, "issues": p.get("issues") or [], "profile_url": url})
    return out


_PORTFOLIO_FIELDS = ("platform", "handle", "status", "name", "headline", "location", "followers", "appreciations",
                     "reputation", "badges", "top_tags", "tiers", "medals", "competitions", "skills", "experience",
                     "education", "note", "checked_at")


def _portfolios_summary(candidate: dict | None, verification: dict | None) -> List[dict]:
    """Portfolio and community profiles for the dossier: checked results, or the listed ones while pending.

    Profile links are rebuilt from the validated handle or URL; project links are kept only if https and public.
    """
    checked = (verification or {}).get("portfoliosData") or []
    if not checked:
        checked = [{"platform": p, "handle": h, "status": "pending"}
                   for p, h in ((candidate or {}).get("portfolios") or {}).items()]
    out = []
    for p in checked:
        try:
            url = portfolio_checks.profile_url(p.get("platform"), p.get("handle"))
        except (KeyError, ValueError):
            continue
        projects = [{**pr, "url": portfolio_checks.public_url(pr.get("url"), https_only=True)}
                    for pr in p.get("projects") or [] if isinstance(pr, dict)]
        out.append({**{k: p.get(k) for k in _PORTFOLIO_FIELDS}, "projects": projects,
                    "issues": p.get("issues") or [], "profile_url": url})
    return out


def _older(a, b) -> bool:
    return bool(a and b and a < b)


@router.get("/{job_id}/candidates", dependencies=[Depends(require_job_owner)])
async def get_job_candidates_route(job_id: str, skip: int = 0, limit: int = 1000, after: Optional[str] = None):
    """A page of a job's candidates, newest first. ``total`` is the job's application count.
    ``next`` is the ``after`` cursor for the next page, or null after the last one; paging by
    cursor neither skips nor repeats anyone when candidates are added or removed meanwhile.
    ``next_skip`` (offset paging) is kept for older clients."""
    return json_response(await get_job_candidates(job_id, skip, limit, after))


def _page_cursor(app: dict) -> str:
    """Position of an application in the list order (application_date desc, _id desc)."""
    when = app.get("application_date")
    return f"{when.isoformat() if isinstance(when, datetime) else ''}|{app['_id']}"


def _after_filter(cursor: str) -> dict:
    """Applications that come after ``cursor`` in the list order. Ones without a date sort last."""
    try:
        when, _, raw_id = cursor.partition("|")
        last_id = ObjectId(raw_id) if ObjectId.is_valid(raw_id) else raw_id
        if not raw_id:
            raise ValueError
        if not when:
            return {"application_date": None, "_id": {"$lt": last_id}}
        when = datetime.fromisoformat(when)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid page cursor")
    return {"$or": [{"application_date": {"$lt": when}},
                    {"application_date": when, "_id": {"$lt": last_id}},
                    {"application_date": None}]}


async def get_job_candidates(job_id: str, skip: int = 0, limit: int = 1000, after: Optional[str] = None) -> dict:
    """Candidate rows for a job (the list endpoint and the MCP server)."""
    limit = min(max(limit, 1), 5000)
    skip = 0 if after else max(skip, 0)
    query = {"job_id": job_id, **(_after_filter(after) if after else {})}

    async def job_and_policy():
        job_doc = await db.jobs.find_one({"_id": ObjectId(job_id)}, {"required_skills": 1, "org_id": 1})
        return job_doc, await retention.policy_for((job_doc or {}).get("org_id"))

    # Independent reads run together: two database round-trip rounds instead of one per query
    total, applications, (job_doc, policy), blind_ids = await asyncio.gather(
        db.applications.count_documents({"job_id": job_id}),
        db.applications.find(query, {"cover_letter.text": 0}).sort(
            [("application_date", -1), ("_id", -1)]  # _id: stable order across pages for equal dates
        ).skip(skip).limit(limit).to_list(length=limit),
        job_and_policy(),
        blind.blind_job_ids([job_id]),
    )
    candidate_ids = [app.get("candidate_id") for app in applications]
    required_skills = (job_doc or {}).get("required_skills") or []

    async def candidates():
        return {c["candidate_id"]: c async for c in db.candidates.find(
            {"candidate_id": {"$in": candidate_ids}},
            {"candidate_id": 1, "parsed.personal_info": 1, "parsed.skills": 1, "parsed.education": 1,
             "parsed.experience": 1, "parsed.university": 1, "filename": 1, "github_username": 1,
             "linkedin_url": 1, "coding_profiles": 1, "portfolios": 1, "hidden_text": 1, "possible_duplicate": 1},
        )}

    async def evaluations():
        return {e["candidate_id"]: e async for e in db.evaluations.find(
            {"job_id": job_id, "candidate_id": {"$in": candidate_ids}},
            {"candidate_id": 1, "total_score": 1, "submitted_at": 1},
        )}

    async def originals():
        return {f["_id"] async for f in db.resume_files.find(
            {"job_id": job_id, "candidate_id": {"$in": candidate_ids}}, {"_id": 1})}

    # Every version's result per person; each row picks its application's resume version
    candidates_by_id, evaluations_by_id, kept_files, verification_by_id = await asyncio.gather(
        candidates(), evaluations(), originals(), _verification_by_candidate("verification_data", candidate_ids))
    result = []
    for app in applications:
        candidate_id = app.get("candidate_id")
        
        # Get candidate data: the resume this application was scored on, not another job's later upload
        candidate = candidates_by_id.get(candidate_id)
        if candidate:
            candidate = app_resume.overlay(candidate, app)
        parsed = candidate.get("parsed", {}) if candidate else {}
        personal_info = parsed.get("personal_info", {})
        
        verification = app_resume.pick(verification_by_id.get(candidate_id) or [], candidate)

        # Read stored skill_matches from application document (computed at upload time)
        score_details = app.get("score_details") or {}
        skill_matches = score_details.get("skill_matches", [])
        portfolios = _portfolios_summary(candidate, verification)

        result.append({
            "candidate_id": candidate_id,
            "name": personal_info.get("full_name", "Unknown"),
            "email": personal_info.get("email", ""),
            # The parser stores "phone_number"; "phone" kept for older records
            "phone": personal_info.get("phone_number") or personal_info.get("phone", ""),
            "status": normalize_status(app.get("status")) or "Under Review",
            "application_date": app.get("application_date"),
            "score_details": score_details,
            # Real job-description match, 0-100 (scored 0-10 internally). This field
            # used to carry the GitHub score, which the UI showed as "Role Match".
            # None (not 0) while a score is missing, so the UI shows "—" instead of 0%
            "jd_match_score": None if score_details.get("jd_match_score") is None
            else round(float(score_details["jd_match_score"]) * 10, 1),
            # None (not 0) when GitHub wasn't verified or has no stored score, so the UI shows "not analysed"
            "github_score": score_details.get("skills_match_score")
            if ((verification or {}).get("verificationStatus") or {}).get("github") == "verified" else None,
            # None when no source could be checked: "not verified" is not "0% credible"
            "verification_score": None if score_details.get("score_source") in ("unverified", "not_checked")
            else score_details.get("overall_score"),
            # "not_checked": shortlist mode deferred the external checks (Verify runs them)
            "verification_state": score_details.get("score_source"),
            "sources_used": score_details.get("sources_used"),
            "missing_required_skills": score_details.get("missing_required_skills") or [],
            "interview_score": (evaluations_by_id.get(candidate_id) or {}).get("total_score"),
            "interviewed_at": (evaluations_by_id.get(candidate_id) or {}).get("submitted_at"),
            # The resume was replaced after this evaluation, so the score is about an earlier one
            "interview_outdated": _older((evaluations_by_id.get(candidate_id) or {}).get("submitted_at"),
                                         app.get("resume_replaced_at")),
            "possible_duplicate": bool((candidate or {}).get("possible_duplicate")),
            "skills": _split_skills(parsed.get("skills")),
            "education": [e for e in parsed.get("education") or [] if isinstance(e, str)],
            "experience": [e for e in parsed.get("experience") or [] if isinstance(e, str)],
            # Jobs that start in the future or end before they start: shown, and not counted in the scores
            "date_problems": [p for e in parsed.get("experience") or [] for p in impossible_dates(e)],
            "github_url": f"https://github.com/{candidate['github_username']}" if candidate and candidate.get("github_username") else None,
            "linkedin_url": candidate.get("linkedin_url") if candidate else None,
            "filename": candidate.get("filename") if candidate else None,
            # The uploaded file's own name when it can be downloaded (GET .../resume-file), else None
            "original_file": upload_store.display_name(candidate["filename"])
            if candidate and candidate.get("filename") in kept_files else None,
            "verification_status": verification.get("verificationStatus") if verification else None,
            "coding_profiles": _coding_profiles_summary(candidate, verification),
            "portfolios": portfolios,
            # Job skills shown on portfolios or Stack Overflow tags: evidence only, not scored
            "portfolio_skill_evidence": portfolio_checks.skill_evidence(portfolios, required_skills),
            "skill_matches": skill_matches,  # NEW: Real skill matches
            "has_cover_letter": bool(app.get("cover_letter")),
            # {"action": "delete"|"anonymise", "due_at"} when the workspace retention policy applies
            "retention": retention.due(app, policy),
            "anonymized": bool(app.get("anonymized_at")),
            "identity_hidden": False,
            "identity_revealed": app.get("identity_revealed"),
            # Text in the resume file a reader can't see; it was left out of parsing and scoring
            "hidden_text": (candidate or {}).get("hidden_text"),
            # Why there are no scores (the hidden-text check couldn't run), else None
            "score_note": score_details.get("score_note"),
        })

    # Blind screening: masked here, so every caller of this list (UI, MCP) gets the masked view
    is_blind = job_id in blind_ids
    if is_blind:
        masks = await blind.maskers((job_id, row["candidate_id"]) for row in result)
        result = [masks[(job_id, row["candidate_id"])].row(row) if (job_id, row["candidate_id"]) in masks else row
                  for row in result]
    full = len(applications) == limit
    next_skip = skip + len(applications) if not after and skip + len(applications) < total else None
    return {"job_id": job_id, "blind_screening": is_blind, "candidates": result,
            "total": total, "next_skip": next_skip, "next": _page_cursor(applications[-1]) if full else None}


@router.post("/{job_id}/candidates/{candidate_id}/reveal", dependencies=[Depends(require_job_action("blind.manage"))])
async def reveal_identity(job_id: str, candidate_id: str, user: AuthUser = Depends(get_current_user)):
    """Blind screening: show a masked candidate's identity to everyone on this job, recording who and when."""
    reject_api_key(user)
    record = {"by": user.uid, "by_name": user.name or user.email, "at": datetime.utcnow(), "reason": "Reveal identity"}
    app = await db.applications.find_one_and_update(
        {"job_id": job_id, "candidate_id": candidate_id, "identity_revealed": None},
        {"$set": {"identity_revealed": record}}, projection={"_id": 1})
    if app:
        return {"status": "revealed", "identity_revealed": record}
    existing = await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id}, {"identity_revealed": 1})
    if not existing:
        raise HTTPException(404, "Candidate not found")
    return {"status": "revealed", "identity_revealed": existing.get("identity_revealed")}