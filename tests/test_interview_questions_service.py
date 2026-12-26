"""Unit tests for interview_questions_service (Issue #216)."""
import json
from unittest.mock import AsyncMock, patch

from app.services.interview_questions_service import _build_prompt, generate_interview_questions
from app.services.llm import AIServiceUnavailable


def test_build_prompt_includes_dict_experience_verification_and_cover_letter():
    job = {
        "_id": "job-1",
        "job_title": "Senior Backend Engineer",
        "job_description": "Build resilient Python APIs",
        "required_skills": ["Python", "FastAPI"],
        "preferred_skills": ["MongoDB"],
    }
    candidate = {
        "parsed": {
            "personal_info": {"full_name": "Asha Example"},
            "skills": ["Python", "Docker", "Kubernetes"],
            "experience": [
                {"title": "Engineer", "company": "Acme", "duration": "2y"},
                "Lead at Northwind",
            ],
            "education": [
                {"degree": "B.Tech", "institution": "IIT"},
                "M.Sc CS",
            ],
        }
    }
    verification = {
        "githubData": {
            "repositoryStats": {"total": 10, "original": 8},
            "technologies_combined": "Python, Docker",
            "redFlags": ["Fork-heavy profile"],
        },
        "linkedinData": {
            "headline": "Backend Engineer",
            "positions": [{"title": "SWE", "companyName": "Acme"}],
        },
    }
    cover_letter = {
        "summary": "Strong systems background",
        "contradictions": [{"severity": "major", "letter_claim": "5y Go", "resume_says": "1y Go"}],
        "probe_points": ["Verify distributed tracing ownership"],
    }

    prompt = _build_prompt(job, candidate, verification, cover_letter)
    assert "Senior Backend Engineer" in prompt
    assert "Asha Example" in prompt
    assert "Engineer at Acme (2y)" in prompt
    assert "B.Tech from IIT" in prompt
    assert "Fork-heavy profile" in prompt
    assert "5y Go" in prompt
    assert "Verify distributed tracing ownership" in prompt
    assert "<candidate_data>" in prompt


async def test_generate_interview_questions_handles_raw_array_and_markdown_fences():
    payload = [
        {"question": f"Q{i}?", "tags": ["Python", "Design"]}
        for i in range(1, 7)
    ]
    fenced = f"```json\n{json.dumps(payload)}\n```"
    with patch("app.services.interview_questions_service.groq_chat", new=AsyncMock(return_value=fenced)):
        result = await generate_interview_questions({"job_title": "Dev"}, {"parsed": {}})

    assert result is not None
    assert len(result) == 5
    assert result[0] == {"id": 1, "question": "Q1?", "tags": ["Python", "Design"]}
    assert result[4]["id"] == 5


async def test_generate_interview_questions_unwraps_dict_response():
    wrapped = json.dumps({"questions": [{"question": "Explain GIL?", "tags": ["Python"]}]})
    with patch("app.services.interview_questions_service.groq_chat", new=AsyncMock(return_value=wrapped)):
        result = await generate_interview_questions({"job_title": "Dev"}, {"parsed": {}})

    assert result == [{"id": 1, "question": "Explain GIL?", "tags": ["Python"]}]


async def test_generate_interview_questions_returns_none_on_ai_unavailable():
    with patch(
        "app.services.interview_questions_service.groq_chat",
        new=AsyncMock(side_effect=AIServiceUnavailable("Groq down")),
    ):
        assert await generate_interview_questions({"job_title": "Dev"}, {"parsed": {}}) is None


async def test_generate_interview_questions_returns_none_on_malformed_or_empty_shapes():
    for bad in ("not json", json.dumps({"error": "none"}), json.dumps([]), json.dumps([{"wrong": 1}])):
        with patch("app.services.interview_questions_service.groq_chat", new=AsyncMock(return_value=bad)):
            assert await generate_interview_questions({"job_title": "Dev"}, {"parsed": {}}) is None
