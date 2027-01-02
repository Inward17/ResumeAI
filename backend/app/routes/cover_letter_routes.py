"""Cover letter attached to one application (job + candidate) from the candidate dossier."""
import asyncio
import json
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.datastructures import UploadFile

from app.auth import AuthUser, get_current_user, require_job_action, require_job_owner
from app.database import db
from app.org import ensure_org, reject_api_key
from app.services import audit
from app.services import blind, cover_letter_service as cl
from app.services.quota import rate_limit, refund_quota, use_quota
from app.utils.file_utils import UnreadableDocument, extract_document_bounded, type_error

MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "10"))
MAX_JSON_BYTES = 1024 * 1024  # pasted letters are cut to MAX_LETTER_CHARS anyway

router = APIRouter(prefix="/jobs", tags=["cover-letter"])
PATH = "/{job_id}/candidates/{candidate_id}/cover-letter"


async def _shown(job_id: str, candidate_id: str, letter):
    """Blind screening: the letter as everyone may see it (the name, contacts and schools scrubbed)."""
    masker = await blind.masker(job_id, candidate_id) if letter else None
    return {"cover_letter": masker.redact(letter) if masker else letter}


async def _require_application(job_id: str, candidate_id: str) -> dict:
    app = await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id}, {"cover_letter": 1})
    if not app:
        # 404 so other workspaces' candidate ids aren't revealed
        raise HTTPException(404, "Candidate not found")
    return app


async def _letter_from_request(request: Request) -> dict:
    if request.headers.get("content-type", "").startswith("multipart/form-data"):
        form = await request.form()
        file = form.get("file")
        if not isinstance(file, UploadFile) or not file.filename:
            raise HTTPException(400, "Attach a file named 'file'")
        name = os.path.basename(file.filename)
        ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
        if ext not in cl.ALLOWED_EXTENSIONS:
            raise HTTPException(400, f"Unsupported file type: {ext or 'none'}")
        content = await file.read(MAX_UPLOAD_MB * 1024 * 1024 + 1)
        if len(content) > MAX_UPLOAD_MB * 1024 * 1024:
            raise HTTPException(413, f"{name} is larger than {MAX_UPLOAD_MB} MB")
        if not await asyncio.to_thread(cl.content_matches_extension, ext, content):
            raise HTTPException(400, type_error(name, ext, content))
        # Read in memory: the upload never touches the disk
        try:
            text = (await extract_document_bounded(name, content, cl.TEXT_EXTRACT_TIMEOUT_SECONDS)).text
        except TimeoutError:
            raise HTTPException(400, f"{name} took too long to read")
        except UnreadableDocument as e:
            raise HTTPException(400, str(e))
        source, filename = "uploaded", name
    else:
        raw = bytearray()
        async for chunk in request.stream():  # bounded read: never buffer more than the cap
            raw += chunk
            if len(raw) > MAX_JSON_BYTES:
                raise HTTPException(413, f"Pasted text is larger than {MAX_JSON_BYTES // 1024} KB")
        try:
            body = json.loads(raw)
        except Exception:
            raise HTTPException(400, "Send a file (multipart) or JSON {\"text\": \"...\"}")
        text = body.get("text") if isinstance(body, dict) else None
        if not isinstance(text, str):
            raise HTTPException(400, "Send a file (multipart) or JSON {\"text\": \"...\"}")
        try:
            text.encode()
        except UnicodeEncodeError:  # half a surrogate pair
            raise HTTPException(422, "Text contains characters that can't be saved")
        source, filename = "pasted", None
    if not (text or "").strip():
        raise HTTPException(400, "No text could be read from this cover letter")
    return cl.new_letter(text, source, filename)


@router.get(PATH, dependencies=[Depends(require_job_owner)])
async def get_cover_letter(job_id: str, candidate_id: str):
    app = await _require_application(job_id, candidate_id)
    return await _shown(job_id, candidate_id, app.get("cover_letter"))


@router.post(PATH, dependencies=[Depends(require_job_action("candidate.verify"))])
async def attach_cover_letter(job_id: str, candidate_id: str, request: Request,
                              user: AuthUser = Depends(get_current_user)):
    """Attach (or replace) the letter from a file upload or pasted text, then analyse it."""
    await rate_limit(user.uid, "ai")
    await _require_application(job_id, candidate_id)
    letter = await _letter_from_request(request)
    org_id = await ensure_org(user)
    await use_quota(org_id, "ai_call", feature="cover_letters", user=user)
    await cl.attach(job_id, candidate_id, letter)
    await audit.record(user, "cover_letter.attached", target={"job_id": job_id, "candidate_id": candidate_id},
                       details={"source": letter.get("source")})
    analyzed = await cl.analyze_and_store(job_id, candidate_id)
    if not analyzed or analyzed.get("analysis_status") == "unavailable":
        await refund_quota(org_id, "ai_call", feature="cover_letters")
    return await _shown(job_id, candidate_id, analyzed)


@router.post(PATH + "/analysis", dependencies=[Depends(require_job_action("ai.run"))])
async def retry_cover_letter_analysis(job_id: str, candidate_id: str, user: AuthUser = Depends(get_current_user)):
    await rate_limit(user.uid, "ai")
    app = await _require_application(job_id, candidate_id)
    if not app.get("cover_letter"):
        raise HTTPException(404, "No cover letter attached")
    org_id = await ensure_org(user)
    await use_quota(org_id, "ai_call", feature="cover_letters", user=user)
    await audit.record(user, "ai.cover_letter_analysis_requested", target={"job_id": job_id, "candidate_id": candidate_id})
    analyzed = await cl.analyze_and_store(job_id, candidate_id)
    if not analyzed or analyzed.get("analysis_status") == "unavailable":
        await refund_quota(org_id, "ai_call", feature="cover_letters")
    return await _shown(job_id, candidate_id, analyzed)


@router.delete(PATH, dependencies=[Depends(require_job_action("candidate.verify"))])
async def delete_cover_letter(job_id: str, candidate_id: str, user: AuthUser = Depends(get_current_user)):
    reject_api_key(user)  # permanent removal of candidate data: a signed-in person, not an integration
    await _require_application(job_id, candidate_id)
    await db.applications.update_one({"job_id": job_id, "candidate_id": candidate_id},
                                     {"$unset": {"cover_letter": ""}})
    return {"status": "deleted"}
