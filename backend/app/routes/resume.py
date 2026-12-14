import logging
import os
import re
import traceback
import asyncio
import uuid
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from typing import List, Dict, Any, Optional
from datetime import datetime
from fastapi import APIRouter, Depends, File, UploadFile, HTTPException
from app import telemetry
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from app.auth import AuthUser, get_current_user, require_job_action, require_job_owner
from app.database import db
from app.services.parser import parse_resume
from app.services.unified_verification import unified_verification_service
from app.services.coding_profiles import detect_claims, extract_coding_profiles, profile_url
from app.services import portfolios as portfolio_checks
from app.services.project_reviews import from_resume as project_links_from_resume
from app.utils.fast_json import json_response
from app.utils.file_utils import (MAX_DOCUMENT_PAGES, UnreadableDocument, content_matches_type,
                                  extract_document_bounded, hidden_text_flag)
from app.services.quota import rate_limit, refund_quota, use_quota
from app.org import ensure_org, reject_api_key, verification_settings
from app.services.skill_matching.pipeline import run_unified_skill_scoring
from app.services.task_queue import task_queue, claim_taken, claimed, IN_PROGRESS_STATUSES, TERMINAL_STATUSES, UPLOADS_ONLY
from app.services import blind, cover_letter_service
from app.services import provider_keys, retention, upload_store
from app.services import erasure, scheduling
from app.services.status_history import history_entry, set_status
from app.services import audit
from app.services import app_resume

logger = logging.getLogger(__name__)

# Gemini concurrency, retries and rate-limit backoff are handled in
# app.services.parser; the number of resumes processed at once is set by
# RESUME_WORKERS in app.services.task_queue.

# Capped at 15: each upload is stored as one MongoDB document (16 MB limit, app.services.upload_store)
MAX_UPLOAD_MB = min(int(os.getenv("MAX_UPLOAD_MB", "10")), 15)
MAX_FILES_PER_UPLOAD = int(os.getenv("MAX_FILES_PER_UPLOAD", "50"))
TEXT_EXTRACT_TIMEOUT_SECONDS = int(os.getenv("TEXT_EXTRACT_TIMEOUT_SECONDS", "60"))

# The one list of application statuses shared with the frontend
CANDIDATE_STATUSES = ["Under Review", "Shortlisted", "Interview", "Offer", "Hired", "Rejected"]
_STATUS_LOOKUP = {s.lower(): s for s in CANDIDATE_STATUSES}
# Values written by older UI versions
_STATUS_LOOKUP.update({"new": "Under Review", "reviewing": "Under Review", "pending review": "Under Review"})


def normalize_status(status) -> str | None:
    """Canonical status for any accepted spelling, or None if unknown."""
    if not isinstance(status, str):
        return None
    return _STATUS_LOOKUP.get(status.strip().lower())


def _split_skills(skills) -> List[str]:
    if isinstance(skills, list):
        items = skills
    elif isinstance(skills, str):
        items = skills.split(",")
    else:
        return []
    return list(dict.fromkeys(s.strip() for s in items if isinstance(s, str) and s.strip()))


router = APIRouter(prefix="/jobs", tags=["resume"])


def compute_skill_matches(
    required_skills: List[str],
    parsed: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """
    Compute a stable 0–10 score for each required skill against the full
    parsed resume.  Checks multiple sections with decreasing weights so the
    score reflects *where* the skill appears, not just whether it exists.

    Score table:
      10 — exact match in skills section
       8 — fuzzy match (≥85%) in skills section (handles "ReactJS" vs "React")
       7 — exact match in experience text
       6 — exact match in project descriptions / names
       4 — fuzzy match (≥75%) anywhere in the resume
       0 — not found

    This function is pure and stateless — no DB or network access.
    """
    try:
        from rapidfuzz import fuzz
    except ImportError:
        # Graceful degradation: binary scoring if rapidfuzz unavailable
        fuzz = None

    # ── Build searchable text from each resume section ───────────────────
    raw_skills = parsed.get("skills", "") or ""
    if isinstance(raw_skills, list):
        raw_skills = ", ".join(raw_skills)
    skills_text = raw_skills.lower()

    exp_entries = parsed.get("experience", []) or []
    if isinstance(exp_entries, list):
        exp_text = " ".join(
            str(e) if isinstance(e, str)
            else f"{e.get('title','')} {e.get('company','')} {e.get('description','')}"
            for e in exp_entries
        ).lower()
    else:
        exp_text = str(exp_entries).lower()

    proj_entries = parsed.get("projects", []) or []
    if isinstance(proj_entries, list):
        proj_text = " ".join(
            f"{p.get('name','')} {p.get('description','')} {' '.join(p.get('technologies',[]) or [])}"
            if isinstance(p, dict) else str(p)
            for p in proj_entries
        ).lower()
    else:
        proj_text = str(proj_entries).lower()

    full_text = f"{skills_text} {exp_text} {proj_text}"

    results = []
    for skill in required_skills:
        skill_lower = skill.lower()

        # ── Priority 1: exact in skills section ──────────────────────────
        if skill_lower in skills_text:
            results.append({"skill": skill, "score": 10, "found": True,
                            "match_location": "skills_section"})
            continue

        # ── Priority 2: fuzzy in skills section ──────────────────────────
        if fuzz and fuzz.partial_ratio(skill_lower, skills_text) >= 85:
            results.append({"skill": skill, "score": 8, "found": True,
                            "match_location": "skills_section_fuzzy"})
            continue

        # ── Priority 3: exact in experience ──────────────────────────────
        if skill_lower in exp_text:
            results.append({"skill": skill, "score": 7, "found": True,
                            "match_location": "experience"})
            continue

        # ── Priority 4: exact in projects ─────────────────────────────────
        if skill_lower in proj_text:
            results.append({"skill": skill, "score": 6, "found": True,
                            "match_location": "projects"})
            continue

        # ── Priority 5: fuzzy anywhere ────────────────────────────────────
        if fuzz and fuzz.partial_ratio(skill_lower, full_text) >= 75:
            results.append({"skill": skill, "score": 4, "found": True,
                            "match_location": "fuzzy_anywhere"})
            continue

        # ── Not found ────────────────────────────────────────────────────
        results.append({"skill": skill, "score": 0, "found": False,
                        "match_location": "not_found"})

    return results

RESUMES_DIR = os.getenv("RESUMES_DIR", "resumes")
os.makedirs(RESUMES_DIR, exist_ok=True)


from urllib.parse import urlparse

_GITHUB_USER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_LINKEDIN_SLUG = re.compile(r"[A-Za-z0-9_-]{1,100}")


def extract_github_username(github_url: str) -> str | None:
    """GitHub username from a github.com URL or a bare username; None if it isn't valid.

    The username ends up in GitHub API paths, so only GitHub's own username
    characters are accepted.
    """
    if not github_url:
        return None
    github_url = github_url.strip()
    if "github.com" in github_url.lower():
        if "://" not in github_url:
            github_url = "https://" + github_url
        parsed = urlparse(github_url)
        if (parsed.hostname or "") not in ("github.com", "www.github.com"):
            return None
        github_url = parsed.path.strip("/").split("/")[0]
    return github_url if _GITHUB_USER.fullmatch(github_url) else None


def extract_linkedin_url(linkedin: str) -> str | None:
    """https URL on linkedin.com (or a subdomain), else None.

    The dossier links to it, so it must not point anywhere else.
    """
    if not linkedin:
        return None
    linkedin = linkedin.strip()
    if "://" not in linkedin:
        if "linkedin.com" in linkedin.lower():
            linkedin = "https://" + linkedin
        elif _LINKEDIN_SLUG.fullmatch(linkedin):
            return f"https://linkedin.com/in/{linkedin}"
        else:
            return None
    parsed = urlparse(linkedin)
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() not in ("http", "https") or not (host == "linkedin.com" or host.endswith(".linkedin.com")):
        return None
    # Plain http links are upgraded so the dossier only ever links over https
    return parsed._replace(scheme="https").geturl()


def extract_pdf_hyperlinks(filepath: str) -> dict:
    """Extract GitHub and LinkedIn URLs from PDF hyperlink annotations.

    Many resumes embed URLs as clickable hyperlinks rather than visible text.
    pdfminer can read PDF annotations to find these embedded URIs.
    "uris" holds every link target (used to find coding-profile handles).
    """
    result = {"github": None, "linkedin": None, "uris": []}
    try:
        from pdfminer.pdfpage import PDFPage
        from pdfminer.pdfparser import PDFParser
        from pdfminer.pdfdocument import PDFDocument

        with open(filepath, "rb") as f:
            parser = PDFParser(f)
            doc = PDFDocument(parser)
            for number, page in enumerate(PDFPage.create_pages(doc)):
                if number >= MAX_DOCUMENT_PAGES:
                    break
                if page.annots:
                    annots = page.annots
                    if hasattr(annots, 'resolve'):
                        annots = annots.resolve()
                    if not isinstance(annots, list):
                        continue
                    for annot_ref in annots:
                        try:
                            annot = annot_ref.resolve() if hasattr(annot_ref, 'resolve') else annot_ref
                            if not isinstance(annot, dict):
                                continue
                            uri_obj = annot.get("A", {})
                            if hasattr(uri_obj, 'resolve'):
                                uri_obj = uri_obj.resolve()
                            uri = uri_obj.get("URI") if isinstance(uri_obj, dict) else None
                            if uri:
                                if isinstance(uri, bytes):
                                    uri = uri.decode("utf-8", errors="ignore")
                                if len(result["uris"]) < 200:
                                    result["uris"].append(uri)
                                uri_lower = uri.lower()
                                if "github.com" in uri_lower and not result["github"]:
                                    # Skip org/repo URLs — only keep profile URLs
                                    parts = uri.rstrip("/").split("/")
                                    if len(parts) <= 4:  # https://github.com/username
                                        result["github"] = uri
                                elif "linkedin.com" in uri_lower and not result["linkedin"]:
                                    result["linkedin"] = uri
                        except Exception:
                            continue
    except Exception as e:
        print(f"[PARSE] Hyperlink extraction warning: {e}")
    return result


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


@telemetry.traced("resume.parse")
async def _parse_and_store(filename: str, task_id: str, owner_uid: str | None = None, org_id: str | None = None,
                           text: str | None = None, path: str | None = None, extracted=None) -> str:
    """Background task to parse resume and store in candidates collection. Returns the resolved candidate ID.

    org_id is the workspace of the job the resume was uploaded to; duplicates are matched within it.
    text, when given, is the resume part of a combined cover letter + resume PDF.
    path is the worker's temporary copy of the upload; without it the file is read from RESUMES_DIR.
    extracted is the file's Extracted text (or the error that ended reading it) when already read.
    The task keeps this upload's resume (``resume_snapshot``, app.services.app_resume) until its
    application has it: the candidate record may be replaced by another job's upload meanwhile,
    and a task recovered after a crash must not take that one.
    """
    candidate_id = task_id
    try:
        filepath = path or os.path.join(RESUMES_DIR, filename)
        
        if isinstance(extracted, Exception):
            raise extracted
        if extracted is None:
            # Open and read in a thread to avoid blocking the event loop
            content = await asyncio.to_thread(_read_bytes, filepath)
            # Runs in a child process that is stopped at the deadline
            extracted = await extract_document_bounded(filename, content, TEXT_EXTRACT_TIMEOUT_SECONDS)
        # Hidden text (invisible, white, tiny) is never parsed or scored; it is shown as a warning
        hidden_text = hidden_text_flag(extracted.hidden)
        # The check couldn't run, so hidden text may be in what's parsed: no automated scores (_create_application)
        hidden_text_unchecked = not extracted.checked
        if text is None:
            text = extracted.text
        if not text.strip():
            raise UnreadableDocument("No readable text was found in this file. Upload a text PDF or DOCX.")
        
        print(f"Parsing resume for {candidate_id}...")
        parsed = await parse_resume(text)
        print(f"Parsing completed for {candidate_id}")
        
        # Extract personal info for verification
        personal_info = parsed.get("personal_info", {})
        github_url = personal_info.get("github")
        linkedin_url = personal_info.get("linkedin")
        
        # Validate URLs — parser sometimes extracts display text (e.g. "GitHub") not actual URLs
        github_valid = github_url and "github.com" in github_url.lower()
        linkedin_valid = linkedin_url and "linkedin.com" in linkedin_url.lower()
        
        is_pdf = filepath.lower().endswith(".pdf")
        hyperlinks = await asyncio.to_thread(extract_pdf_hyperlinks, filepath) if is_pdf else {}
        # Competitive-programming handles and claims, from the text and link targets
        coding_profiles = extract_coding_profiles([text, *hyperlinks.get("uris", [])])
        coding_claims = detect_claims(text) if coding_profiles else []
        # Behance, Dribbble, Kaggle, Stack Overflow and one personal website
        portfolios = portfolio_checks.extract_portfolios(
            [text, *hyperlinks.get("uris", [])], name=personal_info.get("full_name"))
        portfolio_claims = portfolio_checks.detect_claims(text) if portfolios else []
        # Deployed project links and the resume line that mentions them (reviewed on demand)
        project_links = project_links_from_resume(text, hyperlinks.get("uris", []), parsed, portfolios.get("website"))

        # Fallback: extract URLs from PDF hyperlinks if not found or invalid
        if (not github_valid or not linkedin_valid) and is_pdf:
            if not github_valid and hyperlinks.get("github"):
                github_url = hyperlinks["github"]
                personal_info["github"] = github_url
                parsed["personal_info"] = personal_info
                print(f"[PARSE] Found GitHub URL from PDF hyperlink: {github_url}")
            elif not github_valid and github_url:
                # Parser returned display text like "GitHub" — clear it
                print(f"[PARSE] Clearing invalid github value: '{github_url}' (not a URL)")
                github_url = None
                personal_info["github"] = None
            if not linkedin_valid and hyperlinks.get("linkedin"):
                linkedin_url = hyperlinks["linkedin"]
                personal_info["linkedin"] = linkedin_url
                parsed["personal_info"] = personal_info
                print(f"[PARSE] Found LinkedIn URL from PDF hyperlink: {linkedin_url}")
            elif not linkedin_valid and linkedin_url:
                print(f"[PARSE] Clearing invalid linkedin value: '{linkedin_url}' (not a URL)")
                linkedin_url = None
                personal_info["linkedin"] = None
        
        # Extract education and experience for verification
        education = parsed.get("education") or []
        experience = parsed.get("experience") or []
        
        # Extract company names from experience strings
        experience_companies = []
        for exp in experience:
            if isinstance(exp, str):
                # Try to extract company name (usually after "at" or before "|")
                if " at " in exp.lower():
                    company = exp.lower().split(" at ")[-1].split("|")[0].strip()
                    experience_companies.append(company)
                elif "|" in exp:
                    company = exp.split("|")[0].strip()
                    experience_companies.append(company)
                else:
                    experience_companies.append(exp.split(",")[0].strip())
        
        # Generate skills embedding for JD matching
        from app.services.embedding_service import generate_embedding
        skills_text = parsed.get("skills", "") or ""
        # CPU-bound — keep it off the event loop so other workers keep running
        skills_embedding = await asyncio.to_thread(generate_embedding, skills_text)
        
        # TASK 1: DEDUPLICATION CHECK
        full_name = personal_info.get("full_name")
        phone_number = personal_info.get("phone_number")
        
        if full_name and phone_number and org_id:
            # Dedupe within the workspace, so teammates share one candidate record
            # and another workspace's candidate is never reused. Candidates saved
            # before org_id was stored only match their own uploader's.
            existing_candidate = await db.candidates.find_one({
                "parsed.personal_info.full_name": full_name,
                "parsed.personal_info.phone_number": phone_number,
                "candidate_id": {"$ne": candidate_id},
                "$or": [
                    {"org_id": org_id},
                    {"org_id": {"$exists": False}, "owner_uid": owner_uid},
                ],
            })
            if existing_candidate:
                print(f"Candidate match found! Reusing candidate_id: {existing_candidate['candidate_id']}")
                real_candidate_id = existing_candidate["candidate_id"]
                
                # The candidate record keeps the latest upload (for matching the next one); each
                # application keeps the resume it was scored on (app.services.app_resume)
                latest = {
                    "org_id": org_id,
                    "filename": filename,
                    "uploaded_at": datetime.utcnow(),
                    "parsed": parsed,
                    "github_username": extract_github_username(github_url),
                    "linkedin_url": extract_linkedin_url(linkedin_url),
                    "coding_profiles": coding_profiles,
                    "coding_claims": coding_claims,
                    "portfolios": portfolios,
                    "portfolio_claims": portfolio_claims,
                    "project_links": project_links,
                    "hidden_text": hidden_text,
                    "hidden_text_unchecked": hidden_text_unchecked,
                    "education": education,
                    "experience_companies": experience_companies,
                    "universities": parsed.get("university") or [],
                    "companies": parsed.get("company") or [],
                    "skills_embedding": skills_embedding
                }
                await db.candidates.update_one({"candidate_id": real_candidate_id}, {"$set": latest})
                # Update task with resolved candidate ID so other operations can track it
                await db.tasks.update_one(
                    claimed(task_id),
                    {"$set": {"status": "parsed", "parsed_at": datetime.utcnow(), "resolved_candidate_id": real_candidate_id,
                              "resume_snapshot": app_resume.snapshot(latest)}}
                )
                return real_candidate_id
        
        # Store in candidates collection
        candidate_doc = {
            "candidate_id": candidate_id,
            "owner_uid": owner_uid,
            "org_id": org_id,
            "filename": filename,
            "uploaded_at": datetime.utcnow(),
            "parsed": parsed,
            "status": "parsed",
            "jd_match_score": None,
            "verification_score": None,
            "verification_evidence": None,
            # Store extracted identifiers for linking
            "github_username": extract_github_username(github_url),
            "linkedin_url": extract_linkedin_url(linkedin_url),
            # {platform: handle} for LeetCode, Codeforces, etc., and the resume's claims about them
            "coding_profiles": coding_profiles,
            "coding_claims": coding_claims,
            # {platform: handle} for Behance, Dribbble, Kaggle, Stack Overflow, plus "website": url
            "portfolios": portfolios,
            "portfolio_claims": portfolio_claims,
            "project_links": project_links,
            # {"chars", "excerpt"} when the file had text a reader can't see, else None
            "hidden_text": hidden_text,
            "hidden_text_unchecked": hidden_text_unchecked,
            # Store education and experience for verification
            "education": education,
            "experience_companies": experience_companies,
            # NEW: Extracted entity names for verification
            "universities": parsed.get("university") or [],
            "companies": parsed.get("company") or [],
            # NEW: Skills embedding for JD matching
            "skills_embedding": skills_embedding
        }
        # Upsert so a task re-run after a worker crash doesn't create a duplicate
        await db.candidates.update_one(
            {"candidate_id": candidate_id}, {"$set": candidate_doc}, upsert=True
        )
        
        # Update task status
        await db.tasks.update_one(
            claimed(task_id),
            {"$set": {"status": "parsed", "parsed_at": datetime.utcnow(), "resolved_candidate_id": candidate_id,
                      "resume_snapshot": app_resume.snapshot(candidate_doc)}}
        )
        return candidate_id
        
    except Exception as e:
        print(f"[PARSE] ❌ FAILED for {task_id}: {e!r}")
        traceback.print_exc()
        # The tasks API returns this, so no raw exception text (it can hold provider URLs and request details)
        await db.tasks.update_one(
            claimed(task_id),
            {"$set": {"status": "failed", "completed_at": datetime.utcnow(), "error": _parse_error_message(e)}}
        )


VERIFICATION_FAILED = "Some checks couldn't be completed, so the candidate was saved without them."
# Per-source verification statuses (VerificationStatusModel) kept in the candidate.scored audit event
_VERIFICATION_STATUS_KEYS = {"github", "linkedin", "webCheck", "codingProfiles", "portfolios"}


def _parse_error_message(e: Exception) -> str:
    """Plain words for the upload list; the exception itself goes to the server log only."""
    if isinstance(e, UnreadableDocument):
        return str(e)
    if isinstance(e, asyncio.TimeoutError):
        return "Reading this file took too long. It may be damaged or very large; check it opens normally and upload it again."
    return "This resume couldn't be processed. Check the file opens normally and upload it again."


async def remove_stored_file(filename: str | None):
    """Delete an uploaded resume from the database and the local cache; a missing file is fine."""
    try:
        await upload_store.delete(filename, RESUMES_DIR)
    except OSError as e:
        # No file name in logs: it usually carries the candidate's name
        logger.warning("Could not delete a stored resume file: %s", type(e).__name__)


async def _delete_stored_uploads(filenames: list[str]) -> int:
    """Delete database uploads and queue any legacy disk files that could not be removed."""
    if not filenames:
        return 0
    await db.upload_files.delete_many({"_id": {"$in": filenames}})
    paths = [os.path.abspath(os.path.join(RESUMES_DIR, os.path.basename(name))) for name in filenames]
    return await erasure.remove_files(paths)


async def delete_task_files(query: dict) -> int:
    """Delete the stored resume files of the tasks matching ``query``.

    Files that can't be deleted are kept for retry (app.services.erasure); returns how many.
    """
    filenames = [t["filename"] async for t in db.tasks.find(query, {"filename": 1}) if t.get("filename")]
    return await _delete_stored_uploads(filenames)


_INSTITUTION_WORDS = ("university", "institute", "college", "school", "academy", "polytechnic")
_INSTITUTION_ACRONYMS = {"iit", "nit", "iiit", "bits", "mit"}


def _institution_from_education(line: str) -> str | None:
    """Pick the institution out of a free-text education line."""
    for part in line.replace("|", ",").split(","):
        part = re.sub(r"\s*\(.*?\)", "", part).strip()
        lower = part.lower()
        if any(w in lower for w in _INSTITUTION_WORDS) or _INSTITUTION_ACRONYMS & set(re.findall(r"[a-z]+", lower)):
            # Drop a leading "B.Tech in CS from ..." style prefix
            return part.split(" from ")[-1].split(" at ")[-1].strip()
    return None


def _verification_entities(parsed: Dict[str, Any]) -> tuple[List[str], List[str]]:
    """Universities and companies to verify, preferring the parser's clean lists."""
    universities = [u.strip() for u in parsed.get("university") or [] if isinstance(u, str) and u.strip()]
    if not universities:
        universities = [i for i in (_institution_from_education(e) for e in parsed.get("education") or []
                                    if isinstance(e, str)) if i]

    companies = [c.strip() for c in parsed.get("company") or [] if isinstance(c, str) and c.strip()]
    if not companies:
        for exp in parsed.get("experience") or []:
            if isinstance(exp, str) and " at " in exp:
                company = exp.split(" at ", 1)[1].split("(")[0].split("|")[0].split(" - ")[0].strip()
                if company:
                    companies.append(company)

    # Keep order, drop duplicates
    return list(dict.fromkeys(universities)), list(dict.fromkeys(companies))


@telemetry.traced("resume.verify")
async def _verify_candidate(candidate: dict, previous: dict = None) -> dict | None:
    """Run the external checks for a stored candidate; the verification doc as a dict, or None
    when the resume gives nothing to check. ``previous``: reuse its sources that were checked fine."""
    candidate_id = candidate["candidate_id"]
    github_username = candidate.get("github_username")
    linkedin_url = candidate.get("linkedin_url")
    coding_profiles = candidate.get("coding_profiles") or {}
    portfolios = candidate.get("portfolios") or {}
    parsed = candidate.get("parsed", {})

    # Build profile data for web search verification
    # Use LinkedIn-like structure for compatibility with verifier.
    # Search the institution/company names, not whole resume lines
    # ("B.Tech in CS, IIT Delhi, 2021" used to be searched as "B.Tech in CS").
    profile_data = None
    if parsed:
        universities, companies = _verification_entities(parsed)
        if universities or companies:
            profile_data = {
                "publicIdentifier": candidate_id,
                "educations": [{"schoolName": u} for u in universities],
                "experiences": [{"companyName": c} for c in companies],
            }

    if not (github_username or linkedin_url or profile_data or coding_profiles or portfolios):
        print(f"[VERIFY] No verification sources for {candidate_id} (no github/linkedin/profile)")
        return None

    print(f"[VERIFY] Running verification for {candidate_id}")
    result = await unified_verification_service.run_unified_verification(
        candidate_id=candidate_id,
        github_username=github_username,
        linkedin_url=linkedin_url,
        profile_data=profile_data,
        parsed_resume=parsed,
        coding_profiles=coding_profiles,
        coding_claims=candidate.get("coding_claims") or [],
        portfolios=portfolios,
        portfolio_claims=candidate.get("portfolio_claims") or [],
        previous=previous,
        # Stored for this resume version only (app.services.app_resume)
        resume_version=app_resume.version(candidate),
    )
    print(f"[VERIFY] Verification complete for {candidate_id}")
    if result is None:
        return None
    match_score = getattr(result, "matchScore", None)
    await db.candidates.update_one(
        {"candidate_id": candidate_id},
        # None when no source could be checked
        {"$set": {"verification_score": match_score.overallCredibility if match_score else None,
                  "status": "verified"}}
    )
    try:
        return result.to_mongo_dict()
    except Exception:
        return result.model_dump() if hasattr(result, 'model_dump') else None


def _shortlisted(details: dict, threshold: int) -> bool:
    """Shortlist mode: role match (0-10 stored) reaches the threshold (0-100) and no required skill is missing."""
    role = details.get("jd_match_score")
    return role is not None and role * 10 >= threshold and not details.get("missing_required_skills")


async def _defer_verification(candidate_id: str, job_id: str, resume: dict | None = None) -> bool:
    """In shortlist mode, save the application with the cheap scores and say whether to stop there.

    True: verification waits for the threshold or a Verify click (credibility shows "Not checked yet").
    """
    try:
        job = await db.jobs.find_one({"_id": ObjectId(job_id)}, {"org_id": 1})
    except Exception:  # not an ObjectId: _create_application reports the missing job
        job = None
    settings = await verification_settings((job or {}).get("org_id"))
    if settings["mode"] != "shortlist":
        return False
    details = await _create_application(candidate_id, job_id, not_checked=True, resume=resume)
    return not _shortlisted(details, settings["threshold"])


async def _run_unified_verification(candidate_id: str, job_id: str, task_id: str = None, *, resume: dict | None = None):
    """Background task to run unified verification after parsing.

    resume: this upload's resume (app.services.app_resume), which the application keeps. Without it
    (a task from before uploads kept one) an application's existing copy is left alone; one with
    no copy gets the candidate record's latest resume."""
    if not task_id:
        task_id = candidate_id

    verification_dict = None
    verification_error = None
    task_result = {"verified": False, "reason": "No verification sources"}

    try:
        # Get candidate data
        candidate = await db.candidates.find_one({"candidate_id": candidate_id})
        if not candidate:
            print(f"Candidate {candidate_id} not found for verification")
            await db.tasks.update_one(
                claimed(task_id),
                {"$set": {"status": "failed", "completed_at": datetime.utcnow(),
                          "error": "The parsed candidate could not be found. Re-upload the resume to retry."}}
            )
            return
        view = resume
        if resume is None:
            view = ((await db.applications.find_one({"candidate_id": candidate_id, "job_id": job_id},
                                                    {"resume": 1})) or {}).get("resume")
            resume = None if view else app_resume.snapshot(candidate)
        candidate = {**candidate, **(view or resume)}

        if await _defer_verification(candidate_id, job_id, resume):
            await db.tasks.update_one(
                claimed(task_id),
                {"$set": {"status": "done", "completed_at": datetime.utcnow(),
                          "result": {"verified": False, "reason": "Below the shortlist threshold: not checked yet"}}}
            )
            return
        
        # Update task status
        await db.tasks.update_one(
            claimed(task_id),
            {"$set": {"status": "verifying", "verification_started_at": datetime.utcnow()}}
        )
        
        verification_dict = await _verify_candidate(candidate)
        if verification_dict is not None:
            task_result = {"verified": True}

    except Exception as e:
        print(f"[VERIFY] Verification failed for {candidate_id}: {e}")
        traceback.print_exc()
        # The tasks API returns this: plain words only, the detail is in the log above
        verification_error = VERIFICATION_FAILED
        # The application is still created, with scores re-read from the DB
        verification_dict = None

    # This run's task was re-queued and picked up again (it stopped heartbeating): the newer run saves the result.
    # A task that is gone was removed with its candidate or job: carry on, so the cleanup below runs.
    if await claim_taken(task_id):
        print(f"[APP] Task {task_id} was taken over by another run; dropping this result")
        return

    # Create application record AFTER verification has fully resolved.
    # The task only reports success once the candidate is saved to the job's pipeline.
    try:
        await _create_application(candidate_id, job_id, verification_data=verification_dict, resume=resume)
    except JobDeleted:
        # The job was deleted while this resume was screened (its tasks went with it)
        print(f"[APP] Job {job_id} was deleted; {candidate_id} not added to it")
        return
    except CandidateRemoved:
        # The candidate was removed (and purged) while this resume was screened: don't keep
        # verification results this run wrote for them, and don't add them back to the job
        await _drop_verification(candidate_id)
        await db.tasks.update_one(
            claimed(task_id),
            {"$set": {"status": "failed", "completed_at": datetime.utcnow(),
                      "error": "This candidate was removed while the resume was being screened. Re-upload it to add them again."}}
        )
        return
    except Exception as e:
        print(f"[APP] FAILED to save application for {candidate_id}: {e}")
        traceback.print_exc()
        # Exception type only: the task's error is returned by the API, and driver
        # messages can contain database hosts
        await db.tasks.update_one(
            claimed(task_id),
            {"$set": {"status": "failed", "completed_at": datetime.utcnow(),
                      "error": "Could not save this candidate to the job. Re-upload the resume to retry."}}
        )
        return

    if verification_error is not None:
        await db.tasks.update_one(
            claimed(task_id),
            {"$set": {"status": "verification_failed", "completed_at": datetime.utcnow(), "error": verification_error}}
        )
    else:
        await db.tasks.update_one(
            claimed(task_id),
            {"$set": {"status": "done", "completed_at": datetime.utcnow(), "result": task_result}}
        )


async def _drop_verification(candidate_id: str) -> int:
    """Delete a candidate's verification results (purge, or results a run wrote after the purge)."""
    return (await db.verification_data.delete_many(
        {"$or": [{"candidateId": candidate_id}, {"candidate_id": candidate_id}]})).deleted_count


class JobDeleted(Exception):
    """The job was deleted while its resume was being screened."""


class CandidateRemoved(Exception):
    """The candidate was removed from every job (and purged) while a resume was being screened."""


UNCHECKED_SCORE_NOTE = ("Not scored: the check for hidden text in this file couldn't run, so read the resume "
                        "itself before deciding.")


@telemetry.traced("resume.score")
async def _create_application(candidate_id: str, job_id: str, verification_data: dict = None, *,
                              not_checked: bool = False, existing_only: bool = False,
                              resume: dict | None = None) -> dict | None:
    """Create application record linking candidate to job with scores; returns its score_details.

    Raises JobDeleted, and leaves no application behind, when the job no longer exists.
    not_checked: verification was deferred (shortlist mode); with no stored result,
    credibility is "not checked yet" rather than "unverified".
    existing_only: only rescore an application that exists (a Verify run must not
    bring back a candidate removed meanwhile); returns None when there is none.
    resume: the upload being added (app.services.app_resume), stored on the application. Without
    it the application is rescored on the resume it already keeps (the candidate record's for
    applications saved before applications kept one).

    Args:
        candidate_id: The candidate's unique ID
        job_id: The job's ObjectId string
        verification_data: Pre-computed verification dict (from VerificationDataModel.to_mongo_dict()).
                          If provided, used directly instead of re-querying MongoDB.
                          If None, falls back to querying the verification_data collection.

    Raises on any scoring or database failure: the caller decides how the task ends,
    so a candidate is never reported as processed without being saved to the job.
    """
    # The resume this application is scored on: never another job's later upload
    candidate_doc = await db.candidates.find_one({"candidate_id": candidate_id})
    if not candidate_doc:
        raise CandidateRemoved(candidate_id)
    own = resume if resume is not None else ((await db.applications.find_one(
        {"candidate_id": candidate_id, "job_id": job_id}, {"resume": 1})) or {}).get("resume")
    candidate_doc = {**candidate_doc, **(own or {})}

    # ── Step 1: Get verification data ──────────────────────────────────
    verification = verification_data  # Use passed-in data if available
    
    if verification is None:
        # Fallback: the stored result, only if it was made for the resume on file
        verification = await _current_verification(candidate_id, candidate_doc)

        print(f"[APP] DB fallback query for {candidate_id}: found={'yes' if verification else 'NO'}")
    else:
        print(f"[APP] Using pre-computed verification data for {candidate_id}")
    
    # ── Step 2: Extract verification scores ───────────────────────────
    verification_bonus = 0
    if verification and verification.get("verificationStatus"):
        status = verification["verificationStatus"]
        if status.get("github") == "verified":
            verification_bonus += 5
        if status.get("linkedin") == "verified":
            verification_bonus += 5
        if status.get("webCheck") == "verified":
            verification_bonus += 5
    
    github_verification_score = 0
    github_v2_data: Dict[str, Any] = {}
    if verification and verification.get("githubData"):
        github_data = verification["githubData"]
        github_verification_score = github_data.get("score", 0) or github_data.get("score100", 0)
        github_v2_data = github_data.get("github_v2_data") or {}

    match_score = (verification.get("matchScore") or {}) if verification else {}
    overall_credibility = match_score.get("overallCredibility", 0)
    score_source = "verified" if match_score else ("not_checked" if not_checked and not verification else "unverified")
    
    print(
        f"[APP] Scores for {candidate_id}: "
        f"overallCredibility={overall_credibility}, "
        f"github={github_verification_score}, "
        f"bonus={verification_bonus}, "
        f"source={'verified' if match_score else 'unverified'}"
    )

    # ── Step 3: Load candidate resume + job requirements ──────────────
    parsed_resume = candidate_doc.get("parsed", {})
    job_doc = await db.jobs.find_one({"_id": ObjectId(job_id)})
    if not job_doc:
        raise JobDeleted(job_id)
    required_skills = job_doc.get("required_skills", [])
    preferred_skills = job_doc.get("preferred_skills", [])

    # ── Step 4: Unified skill evidence scoring ────────────────────────
    unchecked = bool(candidate_doc and candidate_doc.get("hidden_text_unchecked"))
    scoring_result = {"skill_scores": [], "jd_match_score": None} if unchecked else await run_unified_skill_scoring(
        required_skills=required_skills,
        preferred_skills=preferred_skills,
        parsed=parsed_resume,
        github_v2_data=github_v2_data,
    )
    skill_scores = scoring_result["skill_scores"]
    jd_match_score = scoring_result["jd_match_score"]

    # FALLBACK: if the embedding pipeline couldn't score (None) or scored 0, use the
    # fuzzy keyword matcher. A job with no skills keeps None: "not available", never 0
    all_skills = required_skills + preferred_skills
    if not jd_match_score and all_skills and not unchecked:
        fallback_results = compute_skill_matches(all_skills, parsed_resume)
        if fallback_results:
            skill_scores = fallback_results
            jd_match_score = round(sum(s["score"] for s in fallback_results) / len(all_skills), 2)

    # Knockout check: required skills the resume shows no sign of
    required = {s.lower() for s in required_skills if isinstance(s, str)}
    missing_required = [m.get("skill") for m in skill_scores
                        if str(m.get("skill", "")).lower() in required and not m.get("found")]

    # ── Step 5: Save the application ──────────────────────────────────
    score_details = {
        "overall_score": overall_credibility,
        "skills_match_score": github_verification_score,
        "experience_match_score": match_score.get("experienceMatch", 0),
        "verification_bonus": verification_bonus,
        "score_source": score_source,
        "jd_match_score": jd_match_score,
        "skill_matches": skill_scores,
        "missing_required_skills": missing_required,
        # Sources the credibility was computed from
        "sources_used": match_score.get("sourcesUsed") or [],
    }
    if unchecked:
        # The hidden-text check failed, so the parsed text may include text a reader can't see:
        # the candidate stays for people to review, with no automated scores
        score_details.update(overall_score=None, skills_match_score=None, experience_match_score=None,
                             verification_bonus=0, score_source="unchecked", score_note=UNCHECKED_SCORE_NOTE)
    now = datetime.utcnow()
    # One atomic upsert, safe to retry: scores refresh, but the recruiter's
    # status and notes on an existing application are left alone
    result = await db.applications.update_one(
        {"candidate_id": candidate_id, "job_id": job_id},
        {
            "$set": {"score_details": score_details, "updated_at": now,
                     **({"resume": resume} if resume is not None else {})},
            "$setOnInsert": {"application_date": now, "status": "Under Review", "recruiter_notes": "",
                             "status_history": [history_entry("Under Review", None, now)]},
        },
        upsert=not existing_only,
    )
    if existing_only and not result.matched_count:
        return None
    # The job may have been deleted while scoring ran, after its applications were
    # cleared: don't leave one pointing at it (it would 404 for good)
    if not await db.jobs.find_one({"_id": ObjectId(job_id)}, {"_id": 1}):
        await db.applications.delete_one({"candidate_id": candidate_id, "job_id": job_id})
        raise JobDeleted(job_id)
    # Verification and scoring are the AI's work, not a person's. Status words and counts only:
    # discrepancies quote the resume, and audit events never hold candidate text.
    vstatus = (verification or {}).get("verificationStatus") or {}
    await audit.record("ai", "candidate.scored", job_doc.get("org_id"),
                       target={"job_id": job_id, "candidate_id": candidate_id},
                       details={"new_application": bool(result.upserted_id), "score_source": score_details["score_source"],
                                "verification": {
                                    **{k: v for k, v in vstatus.items() if k in _VERIFICATION_STATUS_KEYS and isinstance(v, str)},
                                    "sources": {k: v for k, v in (vstatus.get("sources") or {}).items()
                                                if k in _VERIFICATION_STATUS_KEYS and isinstance(v, str)},
                                    "discrepancies": len(vstatus.get("discrepancies") or []),
                                }})
    print(
        f"[APP] {'CREATED' if result.upserted_id else 'UPDATED'} application {candidate_id} → job {job_id} "
        f"| overall={overall_credibility} | github={github_verification_score}% "
        f"| bonus={verification_bonus} | jd_match={'n/a' if jd_match_score is None else f'{jd_match_score:.2f}/10'} | source={score_source}"
    )
    return score_details


async def _parse_and_verify(filename: str, task_id: str, job_id: str, owner_uid: str | None = None,
                            resolved_candidate_id: str | None = None, text: str | None = None,
                            path: str | None = None, extracted=None):
    """Combined background task: parse resume, then run verification"""
    # A task re-queued after a crash during verification was already parsed and its file deleted
    if resolved_candidate_id:
        real_candidate_id = resolved_candidate_id
    else:
        try:
            job = await db.jobs.find_one({"_id": ObjectId(job_id)}, {"org_id": 1})
        except Exception:
            job = None
        real_candidate_id = await _parse_and_store(filename, task_id, owner_uid, (job or {}).get("org_id"),
                                                   **({"text": text} if text is not None else {}), path=path,
                                                   **({"extracted": extracted} if extracted is not None else {}))
    # The candidate is stored (or the parse failed for good): the file isn't needed any more.
    # Not in a finally, so a cancelled task keeps its file for the retry.
    await remove_stored_file(filename)
    
    # Check if parsing succeeded before verification
    task = await db.tasks.find_one({"task_id": task_id})
    if task and task.get("status") != "failed":
        # This upload's resume, kept on the task since parsing (also after a crash and recovery)
        await _run_unified_verification(real_candidate_id, job_id, task_id, resume=task.get("resume_snapshot"))
    # The application has it now (or the task failed): the task needn't hold resume data any more
    await db.tasks.update_one({"task_id": task_id}, {"$unset": {"resume_snapshot": ""}})


async def _use_job_keys(job_id: str | None):
    """AI and verification calls for a task use its workspace's provider keys."""
    if provider_keys.enabled():
        try:
            job = await db.jobs.find_one({"_id": ObjectId(job_id)}, {"org_id": 1})
        except Exception:
            job = None
        await provider_keys.use_org((job or {}).get("org_id"))


def _verify_task_id(candidate_id: str) -> str:
    # One task per candidate: tasks.task_id is unique, so at most one run is in flight
    return f"verify:{candidate_id}"


async def _current_verification(candidate_id: str, candidate: dict | None = None) -> dict | None:
    """The stored verification result for this resume version (``candidate``: as the application
    sees them, app.services.app_resume). A result from before versions counts only for an application
    from before resume copies, and only if it isn't older than the resume (a replacement upload may
    list other profiles)."""
    if candidate is None:
        candidate = await db.candidates.find_one({"candidate_id": candidate_id})
    verification = await app_resume.verification(candidate_id, candidate)
    if verification and not verification.get("resumeVersion"):
        uploaded = (candidate or {}).get("uploaded_at")
        if uploaded and (verification.get("updatedAt") or datetime.min) < uploaded:
            return None
    return verification


async def _verify_origin(task: dict) -> tuple[str | None, str | None]:
    """(org_id, None) while the job, the application and the workspace the run was started
    from all still exist; else (None, why). Checked before any provider call, so a queued
    run never sends data out for a removed job, and never on the server's keys."""
    job_id, candidate_id = task.get("job_id"), task["resolved_candidate_id"]
    try:
        job = await db.jobs.find_one({"_id": ObjectId(job_id)}, {"org_id": 1, "is_sample": 1})
    except Exception:
        job = None
    if not job:
        return None, "The job this check was started from no longer exists."
    if job.get("is_sample"):  # fictional candidates: never looked up (the route refuses too)
        return None, "This is the sample job: its candidates are fictional and aren't verified."
    if not await db.applications.find_one({"job_id": job_id, "candidate_id": candidate_id}, {"_id": 1}):
        return None, "The candidate is no longer in this job."
    org_id = job.get("org_id")
    try:
        org = org_id and await db.orgs.find_one({"_id": ObjectId(org_id)}, {"_id": 1})
    except Exception:
        org = None
    if not org:
        return None, "The job's workspace no longer exists."
    return org_id, None


async def process_verify_task(task: dict):
    """Queue handler for Verify / Retry on one candidate: re-runs the external checks
    (only the sources that failed, unless a full run was asked for), then refreshes
    the scores of every application the candidate still has."""
    candidate_id = task["resolved_candidate_id"]
    verification = None
    org_id, error = await _verify_origin(task)
    candidate = None if error else await db.candidates.find_one({"candidate_id": candidate_id})
    if not error and not candidate:
        error = "The candidate no longer exists."
    if not error:
        person = candidate
        # The resume of the job the check was started from (each application keeps its own)
        candidate = await app_resume.in_job(candidate, task.get("job_id"))
        checked = app_resume.version(candidate)
        await provider_keys.use_org(org_id)
        previous = None
        if task.get("only_failed"):
            # A result older than the resume on file belongs to an earlier upload: re-run everything
            previous = await _current_verification(candidate_id, candidate)
        await db.tasks.update_one(claimed(task["task_id"]),
                                  {"$set": {"status": "verifying", "verification_started_at": datetime.utcnow()}})
        try:
            verification = await _verify_candidate(candidate, previous)
        except Exception as e:
            print(f"[VERIFY] Verification failed for {candidate_id}: {e!r}")
            traceback.print_exc()
            error = f"Verification failed ({type(e).__name__}). Try again later."
        if await claim_taken(task["task_id"]):
            return  # taken over by a newer run, which saves the result
        if not await db.candidates.find_one({"candidate_id": candidate_id}, {"_id": 1}):
            # Purged while the checks ran (their job was deleted or they were removed): the
            # results this run just saved belong to no one, so they go too. Checked after the
            # save, so whichever runs first, nothing is left behind.
            await _drop_verification(candidate_id)
            error = "The candidate no longer exists."
        # Only applications with the resume version just checked: another version may list other profiles
        apps = await db.applications.find({"candidate_id": candidate_id}, {"job_id": 1, "resume": 1}).to_list(None)
        matching = [a["job_id"] for a in apps if app_resume.version(app_resume.overlay(person, a)) == checked]
        if not matching:
            # The application(s) with this version were removed while it ran: its result goes with them
            await db.verification_data.delete_many({**app_resume.of_candidate(candidate_id), "resumeVersion": checked})
        for job_id in matching:
            try:
                await _create_application(candidate_id, job_id, verification_data=verification, existing_only=True)
            except JobDeleted:
                pass
            except Exception as e:
                traceback.print_exc()
                error = error or f"Could not update this candidate's scores ({type(e).__name__})."
    await db.tasks.update_one(claimed(task["task_id"]), {"$set": {
        "status": "verification_failed" if error else "done", "completed_at": datetime.utcnow(), "error": error}})


async def process_resume_task(task: dict):
    """Queue handler (see app.services.task_queue): runs one uploaded resume end to end.

    Cover letters in the upload are recognised first: they never become candidates,
    and are paired with a resume of the same job instead.
    """
    if task.get("type") == "verify":
        await process_verify_task(task)
        return
    await _use_job_keys(task["job_id"])
    resolved = task.get("resolved_candidate_id")
    if resolved:
        # A retried task was already classified and parsed, and its file is gone.
        # ponytail: a letter split from a combined PDF is lost on that rare retry;
        # store letter_text on the task if it ever matters.
        await _parse_and_verify(task["filename"], task["task_id"], task["job_id"], task.get("owner_uid"), resolved)
        await cover_letter_service.after_resume(task, None)
        return
    # Uploads live in the database, so any instance can run the task; the local copy is
    # temporary and removed when this block ends (app.services.upload_store)
    try:
        async with upload_store.local_copy(task["filename"], RESUMES_DIR) as path:
            with telemetry.span("resume.extract"):
                doc = await cover_letter_service.prepare_upload(task, path)
            if doc["kind"] == "cover_letter":
                await remove_stored_file(task["filename"])  # the letter text is on the task
                await cover_letter_service.after_resume(task, None)
                return
            split = {"text": doc["resume_text"]} if doc["resume_text"] else {}
            if doc.get("extracted") is not None:
                split["extracted"] = doc["extracted"]
            await _parse_and_verify(task["filename"], task["task_id"], task["job_id"], task.get("owner_uid"),
                                    path=path, **split)
    except upload_store.UploadMissing:
        await db.tasks.update_one(claimed(task["task_id"]), {"$set": {
            "status": "failed", "completed_at": datetime.utcnow(),
            "error": "The uploaded file is no longer available (the server restarted before it was processed). "
                     "Re-upload this resume."}})
        return
    await cover_letter_service.after_resume(task, doc["letter_text"])


@router.post("/{job_id}/upload", dependencies=[Depends(require_job_action("candidate.upload"))])
async def upload_resumes(
    job_id: str,
    files: List[UploadFile] = File(...),
    user: AuthUser = Depends(get_current_user),
):
    """Upload resumes; each one is queued and processed by the task workers."""
    await rate_limit(user.uid, "upload")
    if len(files) > MAX_FILES_PER_UPLOAD:
        raise HTTPException(400, f"Too many files: upload at most {MAX_FILES_PER_UPLOAD} per request")
    max_bytes = MAX_UPLOAD_MB * 1024 * 1024
    # Validate the whole batch first so a bad file doesn't leave half a batch queued
    for file in files:
        if not file.filename:
            raise HTTPException(400, "Every file needs a filename")
        ext = file.filename.lower().split(".")[-1]
        if ext not in ("pdf", "docx", "doc", "txt"):
            raise HTTPException(400, f"Unsupported file type: {ext}")
        if file.size is not None and file.size > max_bytes:
            raise HTTPException(413, f"{file.filename} is larger than {MAX_UPLOAD_MB} MB")
        # One file in memory at a time; file.size can be None, so never read past the limit
        content = await file.read(max_bytes + 1)
        await file.seek(0)
        if len(content) > max_bytes:
            raise HTTPException(413, f"{file.filename} is larger than {MAX_UPLOAD_MB} MB")
        if not content_matches_type(ext, content):
            raise HTTPException(400, f"{file.filename} is not a valid .{ext} file")

    org_id = await ensure_org(user)
    await use_quota(org_id, "resume_upload", len(files), feature="resume_parsing", user=user)

    saved = []
    tasks = []
    for file in files:
        # Generate unique candidate_id using UUID
        candidate_id = str(uuid.uuid4())
        safe_name = os.path.basename(file.filename)
        unique_name = f"{candidate_id}_{safe_name}"
        # In the database only, so any instance can process it and deleting it there deletes it everywhere
        content = await file.read()
        await upload_store.save(unique_name, content)
        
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
    
    # Queue parsing + verification; workers pick these up immediately
    if tasks:
        await db.tasks.insert_many(tasks)
        task_queue.notify()
        await audit.record(user, "candidate.uploaded", org_id, target={"job_id": job_id},
                           details={"task_ids": [t["task_id"] for t in tasks]})
    
    return {"status": "accepted", "saved": saved}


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
    by_status = await _task_status_counts(job_id)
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

    recent = await db.tasks.find(
        {"job_id": job_id, **UPLOADS_ONLY},
        {"_id": 0, "task_id": 1, "original_filename": 1, "filename": 1, "status": 1,
         "error": 1, "created_at": 1, "completed_at": 1, "resolved_candidate_id": 1},
    ).sort("created_at", -1).to_list(length=min(max(limit, 1), 1000))
    # Blind screening: a resume's file name often is the candidate's name. Shown only once the
    # resolved candidate's application here is revealed (not while parsing, failed or unmatched).
    hidden = await blind.hidden_pairs((job_id, t.get("resolved_candidate_id")) for t in recent)
    for t in recent:
        if (job_id, t.pop("resolved_candidate_id", None)) in hidden:
            t["original_filename"] = t["filename"] = None

    return JSONResponse(jsonable_encoder({
        "job_id": job_id,
        "counts": {**counts, "total": sum(counts.values())},
        # Included in "done"; these letters need attaching by hand
        "unpaired_cover_letters": by_status.get(cover_letter_service.UNPAIRED, 0),
        "tasks": recent,
    }), headers={"Cache-Control": "no-store"})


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
        
    return {"status": "success", "new_status": new_status}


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


_IN_FLIGHT = ["queued", *IN_PROGRESS_STATUSES]


def _tasks_of(candidate_id: str, **extra) -> dict:
    """Tasks that produced or belong to this candidate (resume tasks and attached cover letters)."""
    return {"$or": [{"task_id": candidate_id}, {"resolved_candidate_id": candidate_id}], **extra}


async def _upcoming_interview(job_id: str, candidate_id: str):
    """An interview being booked or booked for the future: it has a calendar event and an invited candidate.
    A booking claim abandoned by a crashed attempt (older than BOOKING_CLAIM_TIMEOUT) doesn't count."""
    return await db.interviews.find_one({"job_id": job_id, "candidate_id": candidate_id, "$or": [
        {"status": "booking", "booking_started_at": {"$gte": scheduling.claim_cutoff()}},
        {"status": "scheduled", "end": {"$gte": datetime.utcnow()}}]}, {"_id": 1})


_UPCOMING_MSG = ("This candidate has an upcoming interview. Cancel it on the Interviews page first, so the "
                 "calendar event is removed and the candidate is told, then remove the candidate.")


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


async def remove_candidate(job_id: str, candidate_id: str, org_id: str | None, expect: dict | None = None,
                           *, actor: AuthUser | None = None) -> dict:
    """The removal behind DELETE .../candidates/{id}; retention policies (app.services.retention) use it too.

    ``expect``: extra conditions the application must still meet (retention's revision); 409 if it doesn't.
    """
    await erasure.retry_file_cleanup()  # files an earlier removal couldn't delete
    pair = {"job_id": job_id, "candidate_id": candidate_id}
    if await db.tasks.find_one(_tasks_of(candidate_id, job_id=job_id, status={"$in": _IN_FLIGHT}), {"_id": 1}):
        raise HTTPException(409, "This resume is still being screened. Try again when it has finished.")
    # None when there is no application (a retry of a removal that stopped part-way)
    token = await erasure.start_removal(job_id, candidate_id, actor.uid if actor else "retention", expect=expect)
    if expect and not token:
        raise HTTPException(409, erasure.CHANGED)
    try:
        removed, purged, pending, kept = await _remove(org_id, job_id, candidate_id, pair, token, expect)
    except BaseException:
        if token:
            await erasure.end_removal(job_id, candidate_id, token)
        raise
    print(f"[DELETE] Candidate {candidate_id} removed from job {job_id} (purged={purged}, files pending={pending}): {removed}")
    details = {"candidate_purged": purged and not pending, "removed": removed}
    if actor is None:
        details["reason"] = "retention"
    await audit.record(actor or "system", "candidate.deleted", org_id,
                       target={"job_id": job_id, "candidate_id": candidate_id}, details=details)
    return {"status": "deleted", "candidate_purged": purged and not pending, "removed": removed,
            "files_pending_cleanup": pending, "calendar_events_left": kept}


async def _remove(org_id: str | None, job_id: str, candidate_id: str, pair: dict,
                  token: str | None, expect: dict | None) -> tuple:
    if token:  # fenced: stop if our lease expired and something else took the application over
        await erasure.renew_removal(job_id, candidate_id, token)
    if await _upcoming_interview(job_id, candidate_id):
        raise HTTPException(409, _UPCOMING_MSG)
    # Close open self-scheduling links first, so no pick can book once we've looked;
    # then look again in case a pick claimed its link in between. Signed-in bookings
    # can't start: they need the application's booking lease, which the removal lease excludes.
    await db.interviews.update_many({"$and": [pair, {"$or": [{"status": "proposed"}, scheduling.stuck_booking()]}]},
                                    {"$set": {"status": "cancelled"}, "$unset": {"token_hash": ""}})
    if await _upcoming_interview(job_id, candidate_id):
        raise HTTPException(409, _UPCOMING_MSG)

    # Remove the application only while the lease and retention revision match.
    query = erasure.owned(job_id, candidate_id, token) if token else pair
    if expect:
        query = {"$and": [query, expect]}
    removed = {"applications": (await db.applications.delete_one(query)).deleted_count}
    if not removed["applications"]:
        if expect:
            raise HTTPException(409, erasure.CHANGED)
        if token:
            raise HTTPException(409, erasure.LOST_LEASE)
    removed["evaluations"] = (await db.evaluations.delete_many(pair)).deleted_count
    removed["scorecards"] = (await db.scorecards.delete_many(pair)).deleted_count
    # Past and cancelled interviews; upcoming ones were refused above. A cancelled one whose
    # calendar event couldn't be deleted leaves a tombstone without the candidate's details.
    kept = await erasure.keep_calendar_tombstones(pair)
    removed["interviews"] = (await db.interviews.delete_many(pair)).deleted_count
    tasks = _tasks_of(candidate_id, job_id=job_id)
    pending = await delete_task_files(tasks)
    removed["tasks"] = (await db.tasks.delete_many(tasks)).deleted_count

    purged, more, purge_pending = await purge_unused_candidate(candidate_id, org_id, bool(removed["applications"]))
    removed["tasks"] += more.pop("tasks")
    removed.update(more)
    pending += purge_pending

    if not any(removed.values()) and not pending:
        raise HTTPException(404, "Candidate not found")
    return removed, purged, pending, kept


async def purge_unused_candidate(candidate_id: str, org_id: str | None, removed_application: bool) -> tuple:
    """Purge a person once no job holds them: candidate record (resume, project reviews), resume
    file, verification data (coding profiles, portfolios) and their remaining tasks (cover letters).

    Only a candidate of this workspace (or one whose application the caller just removed), and
    not while any job still has an application for them or is screening them. Applications under
    a removal or booking lease still exist, so those candidates are left to that removal.
    Used by candidate removal, job deletion and scripts/purge_orphan_candidates.py.
    Returns (purged, removed counts, files pending cleanup).
    """
    removed = {"tasks": 0, "candidates": 0, "verification_data": 0}
    candidate = await db.candidates.find_one({"candidate_id": candidate_id}, {"org_id": 1, "filename": 1})
    purged = bool(
        candidate
        and (removed_application or candidate.get("org_id") == org_id)
        and not await db.applications.find_one({"candidate_id": candidate_id}, {"_id": 1})
        and not await db.tasks.find_one(_tasks_of(candidate_id, status={"$in": _IN_FLIGHT}), {"_id": 1})
    )
    pending = 0
    if purged:
        if candidate.get("filename"):
            pending += await _delete_stored_uploads([candidate["filename"]])
        others = _tasks_of(candidate_id)  # finished tasks in jobs it was removed from earlier
        pending += await delete_task_files(others)
        removed["tasks"] = (await db.tasks.delete_many(others)).deleted_count
        removed["candidates"] = (await db.candidates.delete_many({"candidate_id": candidate_id})).deleted_count
        removed["verification_data"] = await _drop_verification(candidate_id)
    elif candidate and removed_application:
        # Results for resume versions no remaining application has go with the removed application
        person = await db.candidates.find_one({"candidate_id": candidate_id})
        left = [app_resume.version(app_resume.overlay(person, a))
                async for a in db.applications.find({"candidate_id": candidate_id}, {"resume": 1})]
        removed["verification_data"] = (await db.verification_data.delete_many(
            {**app_resume.of_candidate(candidate_id), "resumeVersion": {"$exists": True, "$nin": left}})).deleted_count
    return purged, removed, pending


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
    if await db.tasks.find_one(_tasks_of(candidate_id, status={"$in": _IN_FLIGHT}), {"_id": 1}):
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
    total = await db.applications.count_documents({"job_id": job_id})
    query = {"job_id": job_id, **(_after_filter(after) if after else {})}
    applications = await db.applications.find(query, {"cover_letter.text": 0}).sort(
        [("application_date", -1), ("_id", -1)]  # _id: stable order across pages for equal dates
    ).skip(skip).limit(limit).to_list(length=limit)
    candidate_ids = [app.get("candidate_id") for app in applications]

    candidates_by_id = {
        c["candidate_id"]: c
        async for c in db.candidates.find(
            {"candidate_id": {"$in": candidate_ids}},
            {"candidate_id": 1, "parsed.personal_info": 1, "parsed.skills": 1, "parsed.education": 1,
             "parsed.experience": 1, "parsed.university": 1, "filename": 1, "github_username": 1,
             "linkedin_url": 1, "coding_profiles": 1, "portfolios": 1, "hidden_text": 1},
        )
    }
    job_doc = await db.jobs.find_one({"_id": ObjectId(job_id)}, {"required_skills": 1, "org_id": 1})
    required_skills = (job_doc or {}).get("required_skills") or []
    policy = await retention.policy_for((job_doc or {}).get("org_id"))

    evaluations_by_id = {
        e["candidate_id"]: e
        async for e in db.evaluations.find(
            {"job_id": job_id, "candidate_id": {"$in": candidate_ids}},
            {"candidate_id": 1, "total_score": 1, "submitted_at": 1},
        )
    }
    # Every version's result per person; each row picks its application's resume version
    verification_by_id = await _verification_by_candidate("verification_data", candidate_ids)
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
            "skills": _split_skills(parsed.get("skills")),
            "education": [e for e in parsed.get("education") or [] if isinstance(e, str)],
            "experience": [e for e in parsed.get("experience") or [] if isinstance(e, str)],
            "github_url": f"https://github.com/{candidate['github_username']}" if candidate and candidate.get("github_username") else None,
            "linkedin_url": candidate.get("linkedin_url") if candidate else None,
            "filename": candidate.get("filename") if candidate else None,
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
    is_blind = job_id in await blind.blind_job_ids([job_id])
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