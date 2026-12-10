"""
The resume each application was scored on.

One person uploaded to two jobs of a workspace is one candidate record (deduplicated by name
and phone), but each application keeps its own copy of the resume under ``applications.resume``:
a later upload to job B must not change what job A shows, scores or sends to the AI, and someone
who can see only job A must not see the job-B upload. The candidate record holds the latest
upload, for matching the next one. Applications saved before this copy existed have none and
fall back to the candidate record.

Verification results (``verification_data``) stay per person: the latest check of the profiles.
"""
from app.database import db

# What one upload produced; identity (candidate_id, org_id, owner_uid) and person-level
# state (verification score, project reviews) stay on the candidate record
FIELDS = ("filename", "uploaded_at", "parsed", "github_username", "linkedin_url", "coding_profiles",
          "coding_claims", "portfolios", "portfolio_claims", "project_links", "hidden_text",
          "hidden_text_unchecked", "education", "experience_companies", "universities", "companies")


def snapshot(candidate: dict | None) -> dict:
    return {k: candidate[k] for k in FIELDS if k in (candidate or {})}


def overlay(candidate: dict | None, application: dict | None) -> dict:
    """The candidate as this application sees them: its own resume over the person record."""
    return {**(candidate or {}), **((application or {}).get("resume") or {})}


async def in_job(candidate: dict | None, job_id: str) -> dict | None:
    """``candidate`` with the resume of its application in ``job_id`` (unchanged when there is none)."""
    if not candidate:
        return candidate
    app = await db.applications.find_one({"job_id": job_id, "candidate_id": candidate["candidate_id"]}, {"resume": 1})
    return overlay(candidate, app)
