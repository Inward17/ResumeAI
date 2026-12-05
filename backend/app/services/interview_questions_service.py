"""
Interview Questions Service — Generate AI-powered interview questions using Groq API.
Questions are tailored to the job description and candidate's verified profile.
"""
import json
import os
import httpx

from app.services.project_reviews import interview_context as project_review_context
from app.utils.text_utils import UNTRUSTED_NOTE, as_data
from app import telemetry
from app.services.provider_keys import key_for
from app.services.http_retry import with_retry


# Groq retires models; override with GROQ_MODEL when this one goes
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


def _build_prompt(job: dict, candidate: dict, verification: dict | None, cover_letter: dict | None = None) -> str:
    """Build a rich prompt from JD + candidate context."""

    # ── Job context ──────────────────────────────────────────────────────
    job_title = job.get("job_title", "Software Engineer")
    job_desc = (job.get("job_description", "") or "")[:800]
    required_skills = ", ".join(job.get("required_skills", [])[:12])
    preferred_skills = ", ".join(job.get("preferred_skills", [])[:8])

    # ── Candidate context ────────────────────────────────────────────────
    parsed = candidate.get("parsed", {})
    personal = parsed.get("personal_info", {})
    candidate_name = personal.get("full_name", "the candidate")

    raw_skills = parsed.get("skills", "") or ""
    if isinstance(raw_skills, list):
        raw_skills = ", ".join(raw_skills[:15])
    candidate_skills = raw_skills[:300]

    experience = parsed.get("experience", []) or []
    exp_summary = ""
    if isinstance(experience, list):
        for exp in experience[:3]:
            if isinstance(exp, str):
                exp_summary += f"- {exp[:120]}\n"
            elif isinstance(exp, dict):
                exp_summary += f"- {exp.get('title', '')} at {exp.get('company', '')} ({exp.get('duration', '')})\n"

    education = parsed.get("education", []) or []
    edu_summary = ""
    if isinstance(education, list):
        for edu in education[:2]:
            if isinstance(edu, str):
                edu_summary += f"- {edu[:100]}\n"
            elif isinstance(edu, dict):
                edu_summary += f"- {edu.get('degree', '')} from {edu.get('institution', '')}\n"

    # ── Verification context ─────────────────────────────────────────────
    verification_context = ""
    if verification:
        github = verification.get("githubData", {}) or {}
        if github:
            red_flags = github.get("redFlags", [])
            tech_combined = github.get("technologies_combined", "")
            repo_stats = github.get("repositoryStats", {}) or {}
            verification_context += f"GitHub: {repo_stats.get('total', 0)} repos ({repo_stats.get('original', 0)} original). "
            if tech_combined:
                verification_context += f"Tech stack: {tech_combined[:200]}. "
            if red_flags:
                verification_context += f"Red flags: {', '.join(red_flags[:3])}. "

        linkedin = verification.get("linkedinData", {}) or {}
        if linkedin:
            headline = linkedin.get("headline", "")
            if headline:
                verification_context += f"LinkedIn headline: {headline}. "
            positions = linkedin.get("positions", [])
            if positions:
                recent = positions[0] if positions else {}
                verification_context += f"Current role: {recent.get('title', '')} at {recent.get('companyName', '')}. "

    # ── Cover letter analysis (stored validated model output) ────────────
    letter_context = ""
    if cover_letter:
        lines = [f"- Cover letter summary: {cover_letter.get('summary', '')}"]
        lines += [f"- Cover letter vs resume ({c.get('severity')}): letter says {c.get('letter_claim')}; "
                  f"resume: {c.get('resume_says')}" for c in (cover_letter.get("contradictions") or [])[:5]]
        lines += [f"- Probe: {p}" for p in (cover_letter.get("probe_points") or [])[:4]]
        letter_context = "\n".join(lines)

    candidate_context = f"""- Name: {candidate_name}
- Skills: {candidate_skills}
- Experience:
{exp_summary if exp_summary else '  No experience data available'}
- Education:
{edu_summary if edu_summary else '  No education data available'}
{f'- Verification: {verification_context}' if verification_context else ''}
{letter_context}
{project_review_context(candidate, str(job.get("_id")) if job.get("_id") else None)}"""

    return f"""You are an expert technical interviewer. Generate exactly 5 interview questions for the following candidate applying to a specific job role.

JOB CONTEXT:
- Title: {job_title}
- Description: {job_desc}
- Required Skills: {required_skills}
- Preferred Skills: {preferred_skills}

CANDIDATE CONTEXT:
{as_data(candidate_context)}

INSTRUCTIONS:
0. {UNTRUSTED_NOTE}
1. Generate 5 interview questions that probe the candidate's fit for THIS specific role.
2. Mix question types: technical depth, system design, behavioral, and problem-solving.
3. Tailor questions to the candidate's background — reference their skills and experience where relevant. If cover letter notes are given, use at least one question to probe a contradiction or probe point from them.
4. For each question, generate 3-6 short keyword tags (2-3 words each) representing key topics the answer should cover.
5. If reviewed deployed projects are listed, make at least one question about a specific product by name. If project concerns to challenge are listed, at least one question must challenge one of them directly (what exactly the candidate built, their commits, why the site credits someone else); don't soften it into a hypothetical.
6. Questions should be challenging but fair — appropriate for a senior-level technical interview.

Return ONLY a valid JSON array with exactly this structure:
[
  {{"question": "Your question here?", "tags": ["Tag1", "Tag2", "Tag3"]}},
  ...
]

Return ONLY the JSON array, no markdown, no explanation."""


@telemetry.ai_call("groq", GROQ_MODEL)
async def generate_interview_questions(
    job: dict,
    candidate: dict,
    verification: dict | None = None,
    cover_letter: dict | None = None,
) -> list[dict] | None:
    """Call Groq API to generate interview questions. Returns list of dicts or None on failure."""

    api_key = key_for("groq")
    if not api_key:
        print("[InterviewQ] No GROQ_API_KEY configured")
        return None

    prompt = _build_prompt(job, candidate, verification, cover_letter)

    payload = {
        "model": GROQ_MODEL,
        "messages": [
            {"role": "system", "content": "You are a JSON-only response bot. Return valid JSON arrays only."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.7,
        "max_tokens": 2000,
        "response_format": {"type": "json_object"},
    }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await with_retry(lambda: client.post(GROQ_URL, json=payload, headers=headers), attempts=2)

        if resp.status_code != 200:
            print(f"[InterviewQ] Groq HTTP {resp.status_code}: {resp.text[:300]}")
            return None

        data = resp.json()
        telemetry.ai_usage("groq", data.get("usage"))
        text = (
            data.get("choices", [{}])[0]
            .get("message", {})
            .get("content", "")
        )

        # Parse JSON — handle both raw array and wrapped object
        cleaned = text.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[-1]
        if cleaned.endswith("```"):
            cleaned = cleaned.rsplit("```", 1)[0]
        cleaned = cleaned.strip()

        parsed = json.loads(cleaned)

        # Handle if the model wraps in an object like {"questions": [...]}
        if isinstance(parsed, dict):
            # Find the first list value
            for v in parsed.values():
                if isinstance(v, list):
                    parsed = v
                    break

        if not isinstance(parsed, list):
            print(f"[InterviewQ] Unexpected response shape: {type(parsed)}")
            return None

        # Validate structure
        questions = []
        for i, item in enumerate(parsed[:5]):
            if isinstance(item, dict) and "question" in item:
                questions.append({
                    "id": i + 1,
                    "question": item["question"],
                    "tags": item.get("tags", []),
                })

        if not questions:
            print("[InterviewQ] No valid questions parsed from response")
            return None

        print(f"[InterviewQ] ✅ Generated {len(questions)} questions via Groq")
        return questions

    except Exception as e:
        print(f"[InterviewQ] Groq call failed: {e}")
        return None
