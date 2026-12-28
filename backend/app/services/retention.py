"""
Data retention: each workspace can have candidates removed or anonymised a set number
of months after their application reached a final status (Rejected, optionally Hired).
Off by default. The policy lives on ``orgs.retention``.

- delete: the same removal as DELETE /api/v1/jobs/{job}/candidates/{candidate}
  (app.services.candidate_removal.remove_candidate).
- anonymise: the application keeps its status, dates, status history and scores, so
  reports still count it; everything that identifies the person (name, contacts, links,
  resume text and file, cover letter, interview notes, raw verification data) goes.

Applications still being screened or with an upcoming interview are skipped and tried
again on the next run, like a manual removal (409). Both actions hold the application's removal
lease (app.services.erasure) while they work, so a booking, an evaluation or scorecard write, or
a manual removal can't cross them: a busy application is skipped (409) and tried on the next run.
A resume file a removal can't delete is queued in ``file_cleanup`` and the removal counts as done,
as for a manual removal.

A run acts on a snapshot, so before acting on an application it re-reads it and re-checks
the current policy (``_still_due``), and the destructive write is conditional on the same
revision (status and updated_at, which every status change sets): a candidate reopened or
moved meanwhile is skipped. Anonymising marks the application ``anonymize_pending`` first and
sets ``anonymized_at`` only once every related record and file is clean, so an interrupted
cleanup is retried by the next run.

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
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.database import db
from app.services import audit, candidate_removal, erasure, resume_pipeline, upload_store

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
    in_flight = candidate_removal.tasks_of(candidate_id, job_id=job_id, status={"$in": candidate_removal.IN_FLIGHT})
    return bool(await db.tasks.find_one(in_flight, {"_id": 1}) or await candidate_removal.upcoming_interview(job_id, candidate_id))


async def preview(org_id: str, policy: dict, now: datetime | None = None) -> dict:
    apps = await due_applications(org_id, {**policy, "enabled": True}, now or datetime.utcnow())
    # ponytail: 2 queries per due application; fine for a settings preview, batch them if workspaces get huge
    skipped = [a for a in apps if await blocked(a["job_id"], a["candidate_id"])]
    ready = [a for a in apps if a not in skipped]
    return {"applications": len(ready), "candidates": len({a["candidate_id"] for a in ready}),
            "skipped": len(skipped), "action": policy["action"]}


def revision(app: dict) -> dict:
    """Filter matching the application only while it is as it was read: every status change sets updated_at."""
    return {"_id": app["_id"], "status": app.get("status"), "updated_at": app.get("updated_at")}


async def _still_due(app: dict, org_id: str, action: str, now: datetime) -> dict | None:
    """The revision filter if the application is unchanged since the scan and still due under the current policy."""
    current = await db.applications.find_one(revision(app), {"status": 1, "status_history": 1, "updated_at": 1,
                                                             "application_date": 1, "anonymized_at": 1})
    if not current or len(current.get("status_history") or []) != len(app.get("status_history") or []):
        return None
    d = due(current, await policy_for(org_id))
    return revision(app) if d and d["action"] == action and d["due_at"] <= now else None


async def _delete_files(filenames) -> bool:
    """Delete stored resume files (database copy and any disk copy); True when every one is gone (a missing file counts)."""
    ok = True
    for name in dict.fromkeys(f for f in filenames if f):
        try:
            await upload_store.delete(name, resume_pipeline.RESUMES_DIR)
        except (OSError, PyMongoError) as e:
            logger.warning("Retention could not delete a stored resume file: %s", type(e).__name__)
            ok = False
    return ok


async def _scrub_task_files(query: dict) -> bool:
    """Delete the tasks' files, then forget their names; names stay (for the retry) while a file can't be deleted."""
    names = [t.get("filename") async for t in db.tasks.find(query, {"filename": 1})]
    if not await _delete_files(names):
        return False
    await db.tasks.update_many(query, {"$unset": {"filename": "", "original_filename": "", "cover_letter_text": "",
                                                "resume_snapshot": ""}})
    return True


def _pick(doc: dict, keys) -> dict:
    return {k: doc[k] for k in keys if k in doc}


_APP_KEEP = ("_id", "job_id", "candidate_id", "status", "status_history", "application_date", "updated_at")
_SCORE_KEEP = ("overall_score", "score_source", "jd_match_score", "skills_match_score", "experience_match_score",
               "verification_bonus")
_EVAL_KEEP = ("_id", "job_id", "candidate_id", "submitted_by", "total_score", "total_selected", "total_possible", "submitted_at")
_CARD_KEEP = ("_id", "job_id", "candidate_id", "author_uid", "status", "recommendation", "submitted_at",
              "created_at", "updated_at")
_STATUS_KEYS = ("github", "linkedin", "webCheck", "codingProfiles", "portfolios")


def anonymised_verification(v: dict, now: datetime) -> dict:
    """Only what reports read: per-source outcome, discrepancy severities, whether GitHub raised red flags."""
    status = v.get("verificationStatus") or {}
    github = v.get("githubData") or {}
    return {
        "_id": v["_id"], "candidateId": v.get("candidateId") or v.get("candidate_id"), "anonymized_at": now,
        # Kept (a hash, no personal data): one result per resume version, and the unique index needs it
        **({"resumeVersion": v["resumeVersion"]} if v.get("resumeVersion") else {}),
        "verificationStatus": {
            **{k: status[k] for k in _STATUS_KEYS if isinstance(status.get(k), str)},
            "discrepancies": [{"severity": d.get("severity")} for d in status.get("discrepancies") or [] if isinstance(d, dict)],
        },
        "githubData": {"success": bool(github.get("success")), "redFlags": len(github.get("redFlags") or [])},
    }


async def scrub_records(job_id: str, candidate_id: str, now: datetime | None = None) -> None:
    """Strip evaluations and scorecards of an anonymised application down to what reports read."""
    pair = {"job_id": job_id, "candidate_id": candidate_id}
    now = now or datetime.utcnow()
    async for e in db.evaluations.find(pair):
        await db.evaluations.replace_one({"_id": e["_id"]}, {**_pick(e, _EVAL_KEEP), "anonymized_at": e.get("anonymized_at") or now})
    async for c in db.scorecards.find(pair):
        ratings = [_pick(r, ("competency_id", "rating", "name", "weight")) for r in c.get("ratings") or [] if isinstance(r, dict)]
        await db.scorecards.replace_one({"_id": c["_id"]}, {**_pick(c, _CARD_KEEP), "ratings": ratings,
                                                            "anonymized_at": c.get("anonymized_at") or now})


class CleanupIncomplete(Exception):
    """Some personal data couldn't be removed yet; the application stays pending and the next run retries."""


async def anonymise_candidate(job_id: str, candidate_id: str, org_id: str | None, expect: dict | None = None) -> dict:
    """Strip personal data from one application; from the candidate too once none of their applications needs it.

    ``expect``: the revision the caller checked (``revision``); 409 if the application changed since.
    Holds the application's removal lease throughout (409 while it is busy).
    """
    if await blocked(job_id, candidate_id):
        raise HTTPException(409, "Still being screened or has an upcoming interview")
    token = await erasure.start_removal(job_id, candidate_id, "retention", expect=expect)
    if not token:
        raise HTTPException(409, erasure.CHANGED) if expect else HTTPException(404, "Candidate not found")
    try:
        return await _anonymise(job_id, candidate_id, org_id, token, expect)
    finally:
        await erasure.end_removal(job_id, candidate_id, token)  # a no-op once _anonymise has released it


async def _anonymise(job_id: str, candidate_id: str, org_id: str | None, token: str, expect: dict | None) -> dict:
    pair = {"job_id": job_id, "candidate_id": candidate_id}
    await erasure.renew_removal(job_id, candidate_id, token)
    # Open self-scheduling links stop working, as on removal
    await db.interviews.update_many({**pair, "status": "proposed"},
                                    {"$set": {"status": "cancelled"}, "$unset": {"token_hash": ""}})
    if await candidate_removal.upcoming_interview(job_id, candidate_id):
        raise HTTPException(409, "Has an upcoming interview")
    now = datetime.utcnow()
    app = await db.applications.find_one({**erasure.owned(job_id, candidate_id, token), **(expect or {})})
    if not app:
        raise HTTPException(409, erasure.CHANGED if expect else erasure.LOST_LEASE)
    # Fenced and conditional on the revision just read, so a status change in between wins. Pending
    # until everything below is clean; status and updated_at are kept, so a retry still matches.
    replaced = await db.applications.replace_one({**erasure.owned(job_id, candidate_id, token), **revision(app)}, {
        **_pick(app, _APP_KEEP), "score_details": _pick(app.get("score_details") or {}, _SCORE_KEEP),
        "removing": app["removing"], "anonymize_pending": app.get("anonymize_pending") or now})
    if not replaced.matched_count:
        raise HTTPException(409, erasure.CHANGED)
    await scrub_records(job_id, candidate_id, now)
    # Past and cancelled interviews (upcoming ones were refused above); an event left on a calendar keeps a tombstone
    await erasure.keep_calendar_tombstones(pair)
    await db.interviews.delete_many(pair)
    clean = await _scrub_task_files(candidate_removal.tasks_of(candidate_id, job_id=job_id))

    await erasure.renew_removal(job_id, candidate_id, token)

    # The person: once every other application of theirs is anonymised and nothing is screening them
    candidate = await db.candidates.find_one({"candidate_id": candidate_id})
    person = bool(
        candidate and candidate.get("org_id") in (org_id, None)
        and not await db.applications.find_one(
            {"candidate_id": candidate_id, "anonymized_at": None, "_id": {"$ne": app["_id"]}}, {"_id": 1})
        and not await db.tasks.find_one(candidate_removal.tasks_of(candidate_id, status={"$in": candidate_removal.IN_FLIGHT}), {"_id": 1})
    )
    if person:
        clean &= await _delete_files([candidate.get("filename")])
        clean &= await _scrub_task_files(candidate_removal.tasks_of(candidate_id))
        async for v in db.verification_data.find({"$or": [{"candidateId": candidate_id}, {"candidate_id": candidate_id}],
                                                  "anonymized_at": None}):  # a retry skips the ones already done
            await db.verification_data.replace_one({"_id": v["_id"]}, anonymised_verification(v, now))
        if clean:  # last: the candidate keeps its file name for the retry until the file is gone
            await db.candidates.replace_one({"_id": candidate["_id"]}, {
                **_pick(candidate, ("_id", "candidate_id", "org_id", "owner_uid", "uploaded_at")),
                "parsed": {"personal_info": {"full_name": ANONYMISED_NAME}}, "anonymized_at": now})
    if not clean:
        raise CleanupIncomplete(f"{candidate_id} in job {job_id}")
    # Writes that checked before the lease and landed during it are stripped again (later ones are
    # refused: the application is no longer active); then done, releasing the lease in the same write
    await scrub_records(job_id, candidate_id, now)
    done = await db.applications.update_one(erasure.owned(job_id, candidate_id, token), {
        "$set": {"anonymized_at": now}, "$unset": {"anonymize_pending": "", "removing": ""}})
    if not done.matched_count:
        raise HTTPException(409, erasure.LOST_LEASE)
    return {"status": "anonymised", "candidate_anonymised": person}


async def apply_policy(org_id: str, policy: dict, now: datetime) -> dict:
    counts = {"removed": 0, "anonymised": 0, "skipped": 0, "failed": 0}
    for app in await due_applications(org_id, policy, now):
        job_id, cid = app["job_id"], app["candidate_id"]
        try:
            # The scan is a snapshot: act only if the application and the policy still say so
            expect = await _still_due(app, org_id, policy["action"], now)
            if not expect:
                counts["skipped"] += 1
                continue
            if policy["action"] == "delete":
                await candidate_removal.remove_candidate(job_id, cid, org_id, expect=expect)
                counts["removed"] += 1
            else:
                result = await anonymise_candidate(job_id, cid, org_id, expect=expect)
                counts["anonymised"] += 1
                await audit.record("system", "candidate.anonymised", org_id,
                                   target={"job_id": job_id, "candidate_id": cid},
                                   details={"reason": "retention", "candidate_anonymised": result["candidate_anonymised"]})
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
