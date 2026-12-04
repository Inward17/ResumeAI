"""
Data retention: each workspace can have candidates removed or anonymised a set number
of months after their application reached a final status (Rejected, optionally Hired).
Off by default. The policy lives on ``orgs.retention``.

- delete: the same removal as DELETE /api/v1/jobs/{job}/candidates/{candidate}
  (app.routes.resume.remove_candidate).
- anonymise: the application keeps its status, dates, status history and scores, so
  reports still count it; everything that identifies the person (name, contacts, links,
  resume text and file, cover letter, interview notes, raw verification data) goes.

Applications still being screened or with an upcoming interview are skipped and tried
again on the next run, like a manual removal (409).

Every API process runs ``run_forever``; a lease document in ``locks`` makes sure only
one of them does a run in each interval (see ``take_lease``).
"""
import asyncio
import calendar
import logging
import os
import socket
import uuid
from datetime import datetime, timedelta
from typing import List, Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError

from app.database import db

logger = logging.getLogger(__name__)

RETENTION_CHECK_SECONDS = int(os.getenv("RETENTION_CHECK_SECONDS", "3600"))  # 0 turns the background run off
LEASE_ID = "retention"
HOLDER = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
ANONYMISED_NAME = "Anonymised candidate"


class RetentionPolicy(BaseModel):
    enabled: bool = False
    months: int = Field(default=12, ge=1, le=120)
    action: Literal["delete", "anonymise"] = "delete"
    statuses: List[Literal["Rejected", "Hired"]] = Field(default_factory=lambda: ["Rejected"], min_length=1)


async def policy_for(org_id: str | None) -> dict:
    from bson import ObjectId
    try:
        org = await db.orgs.find_one({"_id": ObjectId(org_id)}, {"retention": 1}) if org_id else None
    except Exception:
        org = None
    return RetentionPolicy(**((org or {}).get("retention") or {})).model_dump()


def add_months(when: datetime, months: int) -> datetime:
    m = when.month - 1 + months
    year, month = when.year + m // 12, m % 12 + 1
    return when.replace(year=year, month=month, day=min(when.day, calendar.monthrange(year, month)[1]))


def final_since(app: dict) -> datetime | None:
    """When the application moved into its current status."""
    history = app.get("status_history") or []
    last = history[-1] if history else None
    if last and str(last.get("status", "")).lower() == str(app.get("status", "")).lower() and last.get("at"):
        return last["at"]
    return app.get("updated_at") or app.get("application_date")


def due(app: dict, policy: dict) -> dict | None:
    """{"action", "due_at"} when the policy applies to this application, else None."""
    if not policy.get("enabled"):
        return None
    if str(app.get("status", "")).lower() not in {s.lower() for s in policy["statuses"]}:
        return None
    if policy["action"] == "anonymise" and app.get("anonymized_at"):
        return None  # already done
    since = final_since(app)
    return {"action": policy["action"], "due_at": add_months(since, policy["months"])} if since else None


async def due_applications(org_id: str, policy: dict, now: datetime) -> list:
    """Applications of the workspace that the policy would process now."""
    job_ids = [str(j["_id"]) async for j in db.jobs.find({"org_id": org_id}, {"_id": 1})]
    statuses = [v for s in policy["statuses"] for v in (s, s.lower())]
    out = []
    async for app in db.applications.find(
            {"job_id": {"$in": job_ids}, "status": {"$in": statuses}},
            {"job_id": 1, "candidate_id": 1, "status": 1, "status_history": 1, "updated_at": 1,
             "application_date": 1, "anonymized_at": 1}):
        d = due(app, policy)
        if d and d["due_at"] <= now:
            out.append(app)
    return out


async def blocked(job_id: str, candidate_id: str) -> bool:
    """Same refusal rules as a manual removal: still screening, or an interview being booked or upcoming."""
    from app.routes import resume
    in_flight = resume._tasks_of(candidate_id, job_id=job_id, status={"$in": resume._IN_FLIGHT})
    return bool(await db.tasks.find_one(in_flight, {"_id": 1}) or await resume._upcoming_interview(job_id, candidate_id))


async def preview(org_id: str, policy: dict, now: datetime | None = None) -> dict:
    apps = await due_applications(org_id, {**policy, "enabled": True}, now or datetime.utcnow())
    # ponytail: 2 queries per due application; fine for a settings preview, batch them if workspaces get huge
    skipped = [a for a in apps if await blocked(a["job_id"], a["candidate_id"])]
    ready = [a for a in apps if a not in skipped]
    return {"applications": len(ready), "candidates": len({a["candidate_id"] for a in ready}),
            "skipped": len(skipped), "action": policy["action"]}


def _pick(doc: dict, keys) -> dict:
    return {k: doc[k] for k in keys if k in doc}


_APP_KEEP = ("_id", "job_id", "candidate_id", "status", "status_history", "application_date", "updated_at")
_SCORE_KEEP = ("overall_score", "score_source", "jd_match_score", "skills_match_score", "experience_match_score",
               "verification_bonus")
_EVAL_KEEP = ("_id", "job_id", "candidate_id", "total_score", "total_selected", "total_possible", "submitted_at")
_CARD_KEEP = ("_id", "job_id", "candidate_id", "author_uid", "status", "recommendation", "submitted_at",
              "created_at", "updated_at")
_STATUS_KEYS = ("github", "linkedin", "webCheck", "codingProfiles", "portfolios")


def anonymised_verification(v: dict, now: datetime) -> dict:
    """Only what reports read: per-source outcome, discrepancy severities, whether GitHub raised red flags."""
    status = v.get("verificationStatus") or {}
    github = v.get("githubData") or {}
    return {
        "_id": v["_id"], "candidateId": v.get("candidateId") or v.get("candidate_id"), "anonymized_at": now,
        "verificationStatus": {
            **{k: status[k] for k in _STATUS_KEYS if isinstance(status.get(k), str)},
            "discrepancies": [{"severity": d.get("severity")} for d in status.get("discrepancies") or [] if isinstance(d, dict)],
        },
        "githubData": {"success": bool(github.get("success")), "redFlags": len(github.get("redFlags") or [])},
    }


async def anonymise_candidate(job_id: str, candidate_id: str, org_id: str | None) -> dict:
    """Strip personal data from one application; from the candidate too once none of their applications needs it."""
    from app.routes import resume
    if await blocked(job_id, candidate_id):
        raise HTTPException(409, "Still being screened or has an upcoming interview")
    pair = {"job_id": job_id, "candidate_id": candidate_id}
    # Open self-scheduling links stop working, as on removal
    await db.interviews.update_many({**pair, "status": "proposed"},
                                    {"$set": {"status": "cancelled"}, "$unset": {"token_hash": ""}})
    if await resume._upcoming_interview(job_id, candidate_id):
        raise HTTPException(409, "Has an upcoming interview")
    now = datetime.utcnow()
    app = await db.applications.find_one(pair)
    if not app:
        raise HTTPException(404, "Candidate not found")
    await db.applications.replace_one({"_id": app["_id"]}, {
        **_pick(app, _APP_KEEP), "score_details": _pick(app.get("score_details") or {}, _SCORE_KEEP), "anonymized_at": now})
    async for e in db.evaluations.find(pair):
        await db.evaluations.replace_one({"_id": e["_id"]}, {**_pick(e, _EVAL_KEEP), "anonymized_at": now})
    async for c in db.scorecards.find(pair):
        ratings = [_pick(r, ("competency_id", "rating")) for r in c.get("ratings") or [] if isinstance(r, dict)]
        await db.scorecards.replace_one({"_id": c["_id"]}, {**_pick(c, _CARD_KEEP), "ratings": ratings, "anonymized_at": now})
    await db.interviews.delete_many(pair)  # past and cancelled; upcoming ones were refused above
    tasks = resume._tasks_of(candidate_id, job_id=job_id)
    await resume.delete_task_files(tasks)
    await db.tasks.update_many(tasks, {"$unset": {"filename": "", "original_filename": "", "cover_letter_text": ""}})

    # The person: once every application of theirs is anonymised and nothing is screening them
    candidate = await db.candidates.find_one({"candidate_id": candidate_id})
    person = bool(
        candidate and candidate.get("org_id") in (org_id, None)
        and not await db.applications.find_one({"candidate_id": candidate_id, "anonymized_at": None}, {"_id": 1})
        and not await db.tasks.find_one(resume._tasks_of(candidate_id, status={"$in": resume._IN_FLIGHT}), {"_id": 1})
    )
    if person:
        await asyncio.to_thread(resume._remove_stored_file, candidate.get("filename"))
        others = resume._tasks_of(candidate_id)
        await resume.delete_task_files(others)
        await db.tasks.update_many(others, {"$unset": {"filename": "", "original_filename": "", "cover_letter_text": ""}})
        await db.candidates.replace_one({"_id": candidate["_id"]}, {
            **_pick(candidate, ("_id", "candidate_id", "org_id", "owner_uid", "uploaded_at")),
            "parsed": {"personal_info": {"full_name": ANONYMISED_NAME}}, "anonymized_at": now})
        async for v in db.verification_data.find({"$or": [{"candidateId": candidate_id}, {"candidate_id": candidate_id}]}):
            await db.verification_data.replace_one({"_id": v["_id"]}, anonymised_verification(v, now))
    return {"status": "anonymised", "candidate_anonymised": person}


async def apply_policy(org_id: str, policy: dict, now: datetime) -> dict:
    from app.routes import resume
    counts = {"removed": 0, "anonymised": 0, "skipped": 0, "failed": 0}
    for app in await due_applications(org_id, policy, now):
        job_id, cid = app["job_id"], app["candidate_id"]
        try:
            if policy["action"] == "delete":
                await resume.remove_candidate(job_id, cid, org_id)
                counts["removed"] += 1
            else:
                await anonymise_candidate(job_id, cid, org_id)
                counts["anonymised"] += 1
        except HTTPException as exc:
            counts["skipped" if exc.status_code == 409 else "failed"] += 1
        except Exception:
            logger.exception("Retention failed for candidate %s in job %s", cid, job_id)
            counts["failed"] += 1
    return counts


async def take_lease(now: datetime, seconds: int) -> bool:
    """At most one run per interval across every process sharing the database.

    One document, ``locks/{_id: "retention"}``, holds ``until``. The update only matches
    when the lease has expired; when it is still held the upsert tries to insert a second
    document with the same _id and Mongo refuses it (DuplicateKeyError), so exactly one
    caller wins, atomically. The lease is never released early: it lasts the whole
    interval, so other instances skip until the next one.
    """
    try:
        await db.locks.find_one_and_update(
            {"_id": LEASE_ID, "until": {"$lte": now}},
            {"$set": {"until": now + timedelta(seconds=seconds), "holder": HOLDER, "taken_at": now}},
            upsert=True)
        return True
    except DuplicateKeyError:
        return False


async def run_once(now: datetime | None = None, lease_seconds: int | None = None) -> dict | None:
    """Apply every enabled policy, if this process wins the lease. Returns {org_id: counts}, or None."""
    now = now or datetime.utcnow()
    if not await take_lease(now, max(lease_seconds or RETENTION_CHECK_SECONDS, 60)):
        return None
    # ponytail: if a run outlasts the lease another instance may start one; every step is idempotent
    results = {}
    async for org in db.orgs.find({"retention.enabled": True}, {"retention": 1}):
        org_id = str(org["_id"])
        policy = RetentionPolicy(**org["retention"]).model_dump()
        counts = await apply_policy(org_id, policy, now)
        await db.orgs.update_one({"_id": org["_id"]}, {"$set": {"retention_last_run": {"at": now, **counts}}})
        results[org_id] = counts
        if any(counts.values()):
            logger.info("Retention for workspace %s: %s", org_id, counts)
    return results


async def run_forever():
    while True:
        try:
            await run_once()
        except Exception:
            logger.exception("Retention run failed")
        await asyncio.sleep(RETENTION_CHECK_SECONDS)


def start():
    """Background task for the API lifespan, or None when RETENTION_CHECK_SECONDS=0."""
    return asyncio.create_task(run_forever()) if RETENTION_CHECK_SECONDS > 0 else None
