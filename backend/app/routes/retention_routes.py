"""
Data protection: the workspace retention policy (app.services.retention) and a candidate's
data export for subject access requests.

GET  /api/org/retention                                  policy and the last run (any member)
PUT  /api/org/retention                                  save the policy (owner/admin)
POST /api/org/retention/preview                          what a policy would do now, nothing changed (owner/admin)
GET  /api/v1/jobs/{job_id}/candidates/{candidate_id}/export   zip of everything stored about the candidate
"""
import asyncio
import io
import json
import os
import re
import zipfile
from contextlib import AsyncExitStack
from datetime import datetime

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response

from app.auth import AuthUser, get_current_user, require_job_action
from app.database import db
from app.org import access, job_filter, membership, reject_api_key, require_manager
from app.services import audit, blind, object_store, retention, upload_store
from app.services.retention import RetentionPolicy

router = APIRouter(tags=["data protection"])


@router.get("/org/retention")
async def get_retention(user: AuthUser = Depends(get_current_user)):
    reject_api_key(user)
    m = await membership(user)
    org = await db.orgs.find_one({"_id": ObjectId(m["org_id"])}, {"retention_last_run": 1}) or {}
    return {"policy": await retention.policy_for(m["org_id"]), "last_run": org.get("retention_last_run"),
            "can_manage": m["role"] in ("owner", "admin")}


@router.put("/org/retention")
async def save_retention(body: RetentionPolicy, user: AuthUser = Depends(get_current_user)):
    m = await require_manager(user)
    await db.orgs.update_one({"_id": ObjectId(m["org_id"])}, {"$set": {"retention": body.model_dump()}})
    await audit.record(user, "retention.policy_changed", m["org_id"], details=body.model_dump())
    return {"policy": body.model_dump()}


@router.post("/org/retention/preview")
async def preview_retention(body: RetentionPolicy, user: AuthUser = Depends(get_current_user)):
    m = await require_manager(user)
    return await retention.preview(m["org_id"], body.model_dump())


# ── Subject access export ───────────────────────────────────────────────

def _clean(doc: dict, drop=()) -> dict:
    return {k: v for k, v in doc.items() if k != "_id" and k not in drop}


def _zip(data: dict, files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("candidate.json", json.dumps(data, default=str, indent=2, ensure_ascii=False))
        for name, path in files.items():
            if os.path.isfile(path):
                z.write(path, f"files/{name}")
    return buf.getvalue()


@router.get("/v1/jobs/{job_id}/candidates/{candidate_id}/export")
async def export_candidate(job_id: str, candidate_id: str, job: dict = Depends(require_job_action("candidate.export")),
                           user: AuthUser = Depends(get_current_user)):
    """Everything stored about the candidate in this workspace, as JSON plus any resume file still kept.

    Owners, admins and recruiters only (they see every job in the workspace); not workspace API keys.
    """
    reject_api_key(user)  # a bulk copy of personal data: a signed-in person, not an integration
    if not await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id}, {"_id": 1}):
        raise HTTPException(404, "Candidate not found")
    from app.services.candidate_removal import tasks_of
    from app.services.resume_pipeline import RESUMES_DIR

    job_ids = [str(j["_id"]) async for j in db.jobs.find(job_filter(await access(user)), {"_id": 1})]
    if await blind.masked_pairs((jid, candidate_id) for jid in job_ids):
        raise HTTPException(403, "Reveal this candidate’s identity before exporting their data.")
    titles = {str(j["_id"]): j.get("job_title") async for j in db.jobs.find(
        {"_id": {"$in": [ObjectId(j) for j in job_ids]}}, {"job_title": 1})}
    in_ours = {"candidate_id": candidate_id, "job_id": {"$in": job_ids}}
    candidate = await db.candidates.find_one({"candidate_id": candidate_id}) or {}
    if candidate.get("org_id") not in (job.get("org_id"), None):
        candidate = {}  # never another workspace's record
    tasks = await db.tasks.find(tasks_of(candidate_id, job_id={"$in": job_ids})).to_list(500)

    data = {
        "exported_at": datetime.utcnow(),
        "candidate_id": candidate_id,
        "note": "Everything HireCert stores about this candidate in this workspace. Numeric embeddings are left out.",
        "candidate": _clean(candidate, ("skills_embedding",)) if candidate else None,
        "verification": [_clean(v) async for v in db.verification_data.find(
            {"$or": [{"candidateId": candidate_id}, {"candidate_id": candidate_id}]})] if candidate else [],
        "applications": [{**_clean(a), "job_title": titles.get(a["job_id"])}
                         async for a in db.applications.find(in_ours)],
        "evaluations": [_clean(e) async for e in db.evaluations.find(in_ours)],
        "scorecards": [_clean(s) async for s in db.scorecards.find(in_ours)],
        "interviews": [_clean(i, ("token_hash",)) async for i in db.interviews.find(in_ours)],
        "uploads": [_clean(t, ("worker_id",)) for t in tasks],
    }
    names = dict.fromkeys(name for name in [candidate.get("filename"), *(t.get("filename") for t in tasks)] if name)
    async with AsyncExitStack() as copies:
        files = {}
        for name in names:
            try:
                files[os.path.basename(name)] = await copies.enter_async_context(upload_store.local_copy(name, RESUMES_DIR))
            except upload_store.UploadMissing:
                continue
            except object_store.StorageError:  # never an export that silently lacks the resume
                raise HTTPException(503, "Resume files can't be reached right now, so the export would be incomplete. "
                                         "Try again shortly.")
        content = await asyncio.to_thread(_zip, data, files)
    await audit.record(user, "candidate.exported", job.get("org_id"),
                       target={"job_id": job_id, "candidate_id": candidate_id})
    safe = re.sub(r"[^A-Za-z0-9_-]", "", candidate_id)[:64] or "candidate"
    return Response(content, media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="candidate-{safe}.zip"', "Cache-Control": "no-store"})
