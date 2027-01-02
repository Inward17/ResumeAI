"""
Resume processing: parse an uploaded resume, verify the candidate and save the job application.

The task queue (app.services.task_queue) runs process_resume_task and process_verify_task,
in the API process or in the standalone worker (app.worker).
"""
import logging
import os
import re
import traceback
import asyncio
from bson import ObjectId
from rapidfuzz import fuzz, process
from typing import List, Dict, Any
from datetime import datetime
from app import telemetry
from app.database import db
from app.services.parser import parse_resume
from app.services.unified_verification import unified_verification_service
from app.services.coding_profiles import detect_claims, extract_coding_profiles
from app.services.embedding_service import EmbeddingUnavailable
from app.services import portfolios as portfolio_checks
from app.services.project_reviews import from_resume as project_links_from_resume
from app.utils.file_utils import (MAX_DOCUMENT_PAGES, UnreadableDocument, extract_document_bounded, hidden_text_flag)
from app.org import verification_settings
from app.services.skill_matching.normalizer import SKILL_ALIASES, normalize_skill
from app.services.skill_matching.pipeline import run_unified_skill_scoring
from app.services.task_queue import claim_taken, claimed
from app.services import cover_letter_service
from app.services import object_store, provider_keys, upload_store
from app.services import erasure
from app.services.status_history import history_entry
from app.services import audit, scoring
from app.services import app_resume
from urllib.parse import urlparse
from app.utils.institutions import institution_from_education
from app.utils.work_dates import without_impossible_jobs

logger = logging.getLogger(__name__)


TEXT_EXTRACT_TIMEOUT_SECONDS = int(os.getenv("TEXT_EXTRACT_TIMEOUT_SECONDS", "60"))


def _names_skill(skill: str, text: str) -> bool:
    """``skill`` as whole words in lowercase ``text``. "+" and "#" are part of a name: "c" isn't in "c++".

    A version ("html5") or, from three letters, a plural ("apis") may follow; ".net" may end a word ("asp.net").
    """
    if not skill:
        return False
    before = r"(?<![\w+#])" if skill[0].isalnum() else ""
    after = r"(?:\d+|s)?" if len(skill) > 2 else r"\d*"
    return bool(re.search(rf"{before}{re.escape(skill)}{after}(?![\w+#])", text))


def _skill_aliases(skill: str) -> set:
    """Other names for the same skill ("reactjs", "react.js" for "react")."""
    canonical = normalize_skill(skill)
    return {canonical, *(alias for alias, name in SKILL_ALIASES.items() if name == canonical)} - {skill}


def _near_skill(skill: str, text: str) -> bool:
    """A near spelling of ``skill`` in lowercase ``text`` ("postgres" for "postgresql").

    Whole words are compared, never parts of one. Names under 5 letters must match exactly:
    one letter apart is another skill ("rust", "trust").
    """
    if len(skill) < 5:
        return False
    words, size = re.findall(r"[\w+#.-]+", text), len(skill.split())
    phrases = {" ".join(words[i:i + n]) for n in {max(1, size - 1), size, size + 1} for i in range(len(words) - n + 1)}
    return process.extractOne(skill, phrases, scorer=fuzz.ratio, score_cutoff=85) is not None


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
       8 — alias or near spelling in skills section (handles "ReactJS" vs "React")
       7 — named in experience text (aliases included)
       6 — named in project descriptions / names (aliases included)
       4 — near spelling anywhere in the resume
       0 — not found

    Skills match whole words only: "Java" is not in "JavaScript", nor "R" in "React".

    This function is pure and stateless — no DB or network access.
    """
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
        skill_lower = skill.lower().strip()
        if not skill_lower:
            results.append({"skill": skill, "score": 0, "found": False, "match_location": "not_found"})
            continue

        # ── Priority 1: exact in skills section ──────────────────────────
        if _names_skill(skill_lower, skills_text):
            results.append({"skill": skill, "score": 10, "found": True,
                            "match_location": "skills_section"})
            continue

        # ── Priority 2: alias or near spelling in skills section ─────────
        if any(_names_skill(a, skills_text) for a in _skill_aliases(skill_lower)) or _near_skill(skill_lower, skills_text):
            results.append({"skill": skill, "score": 8, "found": True,
                            "match_location": "skills_section_fuzzy"})
            continue

        # ── Priority 3: named in experience, under any of its names ──────
        names = {skill_lower, *_skill_aliases(skill_lower)}
        if any(_names_skill(n, exp_text) for n in names):
            results.append({"skill": skill, "score": 7, "found": True,
                            "match_location": "experience"})
            continue

        # ── Priority 4: named in projects ─────────────────────────────────
        if any(_names_skill(n, proj_text) for n in names):
            results.append({"skill": skill, "score": 6, "found": True,
                            "match_location": "projects"})
            continue

        # ── Priority 5: fuzzy anywhere ────────────────────────────────────
        if _near_skill(skill_lower, full_text):
            results.append({"skill": skill, "score": 4, "found": True,
                            "match_location": "fuzzy_anywhere"})
            continue

        # ── Not found ────────────────────────────────────────────────────
        results.append({"skill": skill, "score": 0, "found": False,
                        "match_location": "not_found"})

    return results


RESUMES_DIR = os.getenv("RESUMES_DIR", "resumes")
os.makedirs(RESUMES_DIR, exist_ok=True)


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
        try:
            parsed = urlparse(github_url)
        except ValueError:  # e.g. "https://[github.com"
            return None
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
    try:
        parsed = urlparse(linkedin)
    except ValueError:  # e.g. "https://["
        return None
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


def _phone_key(phone) -> str:
    """The last ten digits, so "+91 90000 00001" and "09000000001" are the same number."""
    digits = re.sub(r"\D", "", str(phone or ""))
    return digits[-10:] if len(digits) >= 7 else ""


async def _same_person(info: dict, candidate_id: str, org_id: str, owner_uid: str | None) -> tuple[dict | None, bool]:
    """(this person's candidate record, whether another record only might be the same person).

    Same person: the same name, and the same email; the phone decides only when one resume has no
    email. The same name and phone with two different emails can be relatives, or someone posing as
    another candidate, so those stay two records.
    """
    name = " ".join(str(info.get("full_name") or "").split())
    email = str(info.get("email") or "").strip().lower()
    phone = _phone_key(info.get("phone_number"))
    if not name or not (email or phone):
        return None, False
    pattern = r"^\s*" + r"\s+".join(re.escape(word) for word in name.split()) + r"\s*$"
    # Candidates saved before org_id was stored only match their own uploader's
    records = db.candidates.find({
        "parsed.personal_info.full_name": {"$regex": pattern, "$options": "i"},
        "candidate_id": {"$ne": candidate_id},
        "$or": [{"org_id": org_id}, {"org_id": {"$exists": False}, "owner_uid": owner_uid}],
    }, {"candidate_id": 1, "parsed.personal_info": 1}).sort("uploaded_at", 1)
    by_phone, emails = None, {email} - {""}
    async for record in records:
        theirs = (record.get("parsed") or {}).get("personal_info") or {}
        their_email = str(theirs.get("email") or "").strip().lower()
        if email and email == their_email:
            return record, False
        if phone and phone == _phone_key(theirs.get("phone_number")):
            by_phone = by_phone or record
            emails |= {their_email} - {""}
    # With two emails among them the phone alone can't tell which person this is
    return (None, True) if by_phone and len(emails) > 1 else (by_phone, False)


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
        possible_duplicate = False
        if org_id:
            # Dedupe within the workspace, so teammates share one candidate record
            # and another workspace's candidate is never reused.
            existing_candidate, possible_duplicate = await _same_person(personal_info, candidate_id, org_id, owner_uid)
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
                old = await db.candidates.find_one_and_update({"candidate_id": real_candidate_id}, {"$set": latest})
                if old and app_resume.version(app_resume.snapshot(old)) != app_resume.version(app_resume.snapshot(latest)):
                    # Applications without their own resume copy (from before copies) show the candidate
                    # record, so this upload just replaced their resume: earlier evaluations are outdated
                    await db.applications.update_many({"candidate_id": real_candidate_id, "resume": None},
                                                      {"$set": {"resume_replaced_at": latest["uploaded_at"]}})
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
            # Someone here has the same name and phone but another email: a person decides, nothing is merged
            "possible_duplicate": possible_duplicate,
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


async def delete_stored_uploads(filenames: list[str]) -> int:
    """Delete uploads and kept originals everywhere; copies on disk or in R2 that could not be removed are queued."""
    if not filenames:
        return 0
    await db.upload_files.delete_many({"_id": {"$in": filenames}})
    paths = [os.path.abspath(os.path.join(RESUMES_DIR, os.path.basename(name))) for name in filenames]
    kept = [r["_id"] async for r in db.resume_files.find({"_id": {"$in": filenames}}, {"_id": 1})]
    pending = await erasure.remove_files(paths + [erasure.R2_PREFIX + upload_store.object_key(name) for name in kept])
    await db.resume_files.delete_many({"_id": {"$in": kept}})  # after: each object is gone or queued
    return pending


async def delete_task_files(query: dict) -> int:
    """Delete the stored resume files of the tasks matching ``query``.

    Files that can't be deleted are kept for retry (app.services.erasure); returns how many.
    """
    filenames = [t["filename"] async for t in db.tasks.find(query, {"filename": 1}) if t.get("filename")]
    return await delete_stored_uploads(filenames)


def _verification_entities(parsed: Dict[str, Any]) -> tuple[List[str], List[str]]:
    """Universities and companies to verify, preferring the parser's clean lists."""
    universities = [u.strip() for u in parsed.get("university") or [] if isinstance(u, str) and u.strip()]
    if not universities:
        universities = [i for i in (institution_from_education(e) for e in parsed.get("education") or []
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
        await drop_verification(candidate_id)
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


async def drop_verification(candidate_id: str) -> int:
    """Delete a candidate's verification results (purge, or results a run wrote after the purge)."""
    return (await db.verification_data.delete_many(
        {"$or": [{"candidateId": candidate_id}, {"candidate_id": candidate_id}]})).deleted_count


class JobDeleted(Exception):
    """The job was deleted while its resume was being screened."""


class CandidateRemoved(Exception):
    """The candidate was removed from every job (and purged) while a resume was being screened."""


UNCHECKED_SCORE_NOTE = ("Not scored: the check for hidden text in this file couldn't run, so read the resume "
                        "itself before deciding.")
MATCHER_DOWN_NOTE = "Role match isn't available: skill matching was down. Re-score the job in Settings > Scoring to try again."
NOTHING_COUNTED_NOTE = ("Role match isn't available: the resume has none of the evidence this job's scoring weights count. "
                        "This says nothing about the candidate's skills.")


@telemetry.traced("resume.score")
async def _create_application(candidate_id: str, job_id: str, verification_data: dict = None, *,
                              not_checked: bool = False, existing_only: bool = False,
                              resume: dict | None = None, rescore: bool = False, _tries: int = 3) -> dict | None:
    """Create application record linking candidate to job with scores; returns its score_details.

    Raises JobDeleted, and leaves no application behind, when the job no longer exists.
    not_checked: verification was deferred (shortlist mode); with no stored result,
    credibility is "not checked yet" rather than "unverified".
    existing_only: only rescore an application that exists (a Verify run must not
    bring back a candidate removed meanwhile); returns None when there is none.
    resume: the upload being added (app.services.app_resume), stored on the application. Without
    it the application is rescored on the resume it already keeps (the candidate record's for
    applications saved before applications kept one).
    rescore: only move an existing application to the job's current weights; returns None when it
    is already on them, so an upload or Verify finishing meanwhile keeps its newer result.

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
    stored = await db.applications.find_one({"candidate_id": candidate_id, "job_id": job_id},
                                            {"resume": 1, "score_details": 1}) or {}
    own = resume if resume is not None else stored.get("resume")
    # A different resume for the same application: evaluations from before are about the earlier one
    replaced = bool(resume and stored.get("resume") and app_resume.version(resume) != app_resume.version(stored["resume"]))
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

    # ── Step 3: Load job requirements ─────────────────────────────────
    job_doc = await db.jobs.find_one({"_id": ObjectId(job_id)})
    if not job_doc:
        raise JobDeleted(job_id)
    # The job's own weights, so everyone in it is scored by the same rules
    weights = scoring.weights_of(job_doc.get("scoring"))

    match_score = scoring.weigh_match_score(verification, weights["credibility"])
    overall_credibility = match_score.get("overallCredibility", 0)
    score_source = "verified" if match_score else ("not_checked" if not_checked and not verification else "unverified")
    
    print(
        f"[APP] Scores for {candidate_id}: "
        f"overallCredibility={overall_credibility}, "
        f"github={github_verification_score}, "
        f"bonus={verification_bonus}, "
        f"source={'verified' if match_score else 'unverified'}"
    )

    parsed_resume = without_impossible_jobs(candidate_doc.get("parsed") or {})  # for every way of scoring below
    required_skills = job_doc.get("required_skills") or []
    preferred_skills = job_doc.get("preferred_skills") or []

    # ── Step 4: Unified skill evidence scoring ────────────────────────
    unchecked = bool(candidate_doc and candidate_doc.get("hidden_text_unchecked"))
    scoring_result = {"skill_scores": [], "jd_match_score": None} if unchecked else await run_unified_skill_scoring(
        required_skills=required_skills,
        preferred_skills=preferred_skills,
        parsed=parsed_resume,
        github_v2_data=github_v2_data,
        weights={section: percent / 100 for section, percent in weights["role_match"].items()},
    )
    skill_scores = scoring_result["skill_scores"]
    jd_match_score = scoring_result["jd_match_score"]

    # FALLBACK: if the embedding pipeline couldn't score (None) or scored 0, use the
    # fuzzy keyword matcher. A job with no skills keeps None: "not available", never 0
    all_skills = required_skills + preferred_skills
    # With its own weights a 0 stands: the matcher ignores weights, so it would count
    # evidence (such as the skills list) this workspace chose not to count
    no_score = jd_match_score is None or (jd_match_score == 0 and weights["role_match"] == scoring.DEFAULTS["role_match"])
    not_available = scoring_result.get("not_available", False)
    matcher_down = jd_match_score is None and bool(all_skills) and not unchecked and not not_available
    if matcher_down and rescore:
        raise EmbeddingUnavailable("Skill matching is unavailable")  # keep the score there is; it can be tried again
    # The keyword matcher ignores weights, so with its own ones a job's candidate stays unscored
    matcher_down = matcher_down and weights["role_match"] != scoring.DEFAULTS["role_match"]
    if no_score and all_skills and not unchecked and not not_available and not matcher_down:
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
        # When these weights couldn't be applied, Re-score finds this candidate whatever the weights are by then
        "weights": scoring.NOT_SCORED if matcher_down else weights,
    }
    if matcher_down:
        score_details["score_note"] = MATCHER_DOWN_NOTE
    if not_available:
        score_details["score_note"] = NOTHING_COUNTED_NOTE
    if unchecked:
        # The hidden-text check failed, so the parsed text may include text a reader can't see:
        # the candidate stays for people to review, with no automated scores
        score_details.update(overall_score=None, skills_match_score=None, experience_match_score=None,
                             verification_bonus=0, score_source="unchecked", score_note=UNCHECKED_SCORE_NOTE)
    now = datetime.utcnow()
    # One atomic upsert, safe to retry: scores refresh, but the recruiter's
    # status and notes on an existing application are left alone
    result = await db.applications.update_one(
        {"candidate_id": candidate_id, "job_id": job_id,
         # A re-score must not put details back on an application being anonymised
         **({"anonymized_at": None, "anonymize_pending": None} if existing_only else {}),
         # ... nor replace a result saved since this one started
         **({"score_details": stored.get("score_details")} if rescore else {})},
        {
            "$set": {"score_details": score_details, "updated_at": now,
                     **({"resume": resume} if resume is not None else {}),
                     **({"resume_replaced_at": now} if replaced else {})},
            "$setOnInsert": {"application_date": now, "status": "Under Review", "recruiter_notes": "",
                             "status_history": [history_entry("Under Review", None, now)]},
        },
        upsert=not existing_only,
    )
    if existing_only and not result.matched_count:
        return None
    # The job may have been deleted while scoring ran, after its applications were
    # cleared: don't leave one pointing at it (it would 404 for good)
    job_now = await db.jobs.find_one({"_id": ObjectId(job_id)}, {"scoring": 1})
    if not job_now:
        await db.applications.delete_one({"candidate_id": candidate_id, "job_id": job_id})
        raise JobDeleted(job_id)
    if scoring.weights_of(job_now.get("scoring")) != weights and _tries > 1:
        # The job moved to other weights while this ran, and its re-score may already have passed this one.
        # Weights that keep changing leave it on the ones it was scored with: Re-score picks it up.
        # No verification passed on: a new resume may have been uploaded meanwhile, and this one is for the old.
        try:
            again = await _create_application(
                candidate_id, job_id, existing_only=True, not_checked=not_checked, rescore=True, _tries=_tries - 1)
            if again:
                return again
        except EmbeddingUnavailable:
            if rescore:
                raise
    # Verification and scoring are the AI's work, not a person's. Status words and counts only:
    # discrepancies quote the resume, and audit events never hold candidate text.
    vstatus = (verification or {}).get("verificationStatus") or {}
    await audit.record("ai", "candidate.scored", job_doc.get("org_id"),
                       target={"job_id": job_id, "candidate_id": candidate_id},
                       details={"new_application": bool(result.upserted_id), "score_source": score_details["score_source"],
                                **({"rescored": True} if rescore else {}),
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
    # Check if parsing succeeded before verification
    task = await db.tasks.find_one({"task_id": task_id})
    parsed_ok = bool(task and task.get("status") != "failed")
    # The candidate is stored (or the parse failed for good): the file isn't needed any more,
    # unless originals are kept (R2). Not in a finally, so a cancelled task keeps its file for the retry.
    keep = parsed_ok and bool(real_candidate_id) and object_store.enabled()
    if keep:
        await upload_store.start_keeping(filename, task_id=task_id, job_id=job_id, candidate_id=real_candidate_id,
                                         org_id=task.get("org_id"))
    else:
        await remove_stored_file(filename)

    if parsed_ok:
        # This upload's resume, kept on the task since parsing (also after a crash and recovery)
        await _run_unified_verification(real_candidate_id, job_id, task_id, resume=task.get("resume_snapshot"))
    # The application has it now (or the task failed): the task needn't hold resume data any more
    await db.tasks.update_one({"task_id": task_id}, {"$unset": {"resume_snapshot": ""}})
    if keep and not await claim_taken(task_id):  # a newer run of this task finishes it instead
        try:
            await upload_store.finish_keeping(filename)
        except Exception as e:  # the resume is screened either way; the dispatcher's sweep retries
            logger.warning("Original resume not moved to R2 yet: %s", type(e).__name__)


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
            await drop_verification(candidate_id)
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
    if task.get("type") == "project_review":
        await _use_job_keys(task.get("job_id"))
        from app.services.project_reviews.runner import process_project_review_task
        await process_project_review_task(task)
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
