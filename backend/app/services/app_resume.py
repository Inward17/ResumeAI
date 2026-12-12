"""
The resume each application was scored on.

One person uploaded to two jobs of a workspace is one candidate record (deduplicated by name
and phone), but each application keeps its own copy of the resume under ``applications.resume``:
a later upload to job B must not change what job A shows, scores or sends to the AI, and someone
who can see only job A must not see the job-B upload. The candidate record holds the latest
upload, for matching the next one. Applications saved before this copy existed have none and
fall back to the candidate record.

Verification results (``verification_data``) are kept per resume version (``resumeVersion``,
see version()): a check started from job A checks A's resume and rescores only applications with
the same version. Results from before versions have no resumeVersion: only applications from
before resume copies (no stored version) read them; they can't be tied to any one upload.
"""
import hashlib
import json

from app.database import db

# What one upload produced; identity (candidate_id, org_id, owner_uid) and person-level
# state (verification score, project reviews) stay on the candidate record
FIELDS = ("filename", "uploaded_at", "parsed", "github_username", "linkedin_url", "coding_profiles",
          "coding_claims", "portfolios", "portfolio_claims", "project_links", "hidden_text",
          "hidden_text_unchecked", "education", "experience_companies", "universities", "companies")


# What verification checks: two uploads that agree on these share one verification result
_VERSION_FIELDS = ("parsed", "github_username", "linkedin_url", "coding_profiles", "coding_claims", "portfolios",
                   "portfolio_claims")


def version(candidate: dict | None) -> str:
    """The resume version: stored on the copy, else computed (applications from before copies)."""
    candidate = candidate or {}
    if candidate.get("version"):
        return candidate["version"]
    data = json.dumps({k: candidate.get(k) for k in _VERSION_FIELDS}, sort_keys=True, default=str)
    return hashlib.sha256(data.encode()).hexdigest()[:16]


def snapshot(candidate: dict | None) -> dict:
    out = {k: candidate[k] for k in FIELDS if k in (candidate or {})}
    out["version"] = version(out)
    return out


def of_candidate(candidate_id: str) -> dict:
    """verification_data docs of a person (they use either id field name)."""
    return {"$or": [{"candidateId": candidate_id}, {"candidate_id": candidate_id}]}


def pick(docs, candidate: dict | None) -> dict | None:
    """From one person's verification docs, the one for ``candidate``'s resume version (``candidate``
    as the application sees them, see overlay). None when that version wasn't checked yet: a result
    from before versions is used only by an application from before resume copies (no stored version)."""
    docs = list(docs)
    resume_version = version(candidate)
    exact = next((d for d in docs if d.get("resumeVersion") == resume_version), None)
    if exact or (candidate or {}).get("version"):
        return exact
    return next((d for d in docs if not d.get("resumeVersion")), None)


async def verification(candidate_id: str, candidate: dict | None, projection: dict | None = None) -> dict | None:
    """The verification result for ``candidate``'s resume version (see pick)."""
    if projection:
        projection = {**projection, "resumeVersion": 1}
    return pick(await db.verification_data.find(of_candidate(candidate_id), projection).to_list(None), candidate)


def overlay(candidate: dict | None, application: dict | None) -> dict:
    """The candidate as this application sees them: its own resume over the person record."""
    return {**(candidate or {}), **((application or {}).get("resume") or {})}


async def in_job(candidate: dict | None, job_id: str) -> dict | None:
    """``candidate`` with the resume of its application in ``job_id`` (unchanged when there is none)."""
    if not candidate:
        return candidate
    app = await db.applications.find_one({"job_id": job_id, "candidate_id": candidate["candidate_id"]}, {"resume": 1})
    return overlay(candidate, app)
