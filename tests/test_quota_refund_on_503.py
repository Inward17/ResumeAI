"""Regression tests: AI routes refund daily ai_call quota when the AI service fails (503 / unavailable)."""
from unittest.mock import AsyncMock, patch

from app.services.fact_checker_service import AIServiceUnavailable


async def _quota_count(mock_db) -> int:
    doc = await mock_db.usage_quotas.find_one({"kind": "ai_call"})
    return doc["count"] if doc else 0


async def test_jd_generation_refunds_quota_on_503(client, mock_db, monkeypatch):
    monkeypatch.setenv("QUOTA_AI_CALLS_PER_DAY", "5")
    with patch("app.routes.jd_routes._call_groq", new=AsyncMock(side_effect=AIServiceUnavailable("down"))):
        resp = await client.post("/api/jobs/generate-description", json={"job_title": "Backend Engineer"})
    assert resp.status_code == 503
    assert await _quota_count(mock_db) == 0


async def test_jd_generation_refunds_quota_on_bad_ai_json(client, mock_db, monkeypatch):
    monkeypatch.setenv("QUOTA_AI_CALLS_PER_DAY", "5")
    with patch("app.routes.jd_routes._call_groq", new=AsyncMock(return_value="not json")):
        resp = await client.post("/api/jobs/generate-description", json={"job_title": "Backend Engineer"})
    assert resp.status_code == 503
    assert await _quota_count(mock_db) == 0


async def test_interview_questions_refunds_quota_on_503(client, mock_db, owned_job_id, monkeypatch):
    monkeypatch.setenv("QUOTA_AI_CALLS_PER_DAY", "5")
    await mock_db.applications.insert_one({"job_id": owned_job_id, "candidate_id": "c1"})
    await mock_db.candidates.insert_one({"candidate_id": "c1", "parsed": {"skills": ["Python"]}})
    with patch("app.routes.interview_questions_routes.generate_interview_questions", new=AsyncMock(return_value=None)):
        resp = await client.get(f"/api/jobs/{owned_job_id}/candidates/c1/interview-questions")
    assert resp.status_code == 503
    assert await _quota_count(mock_db) == 0


async def test_scorecard_suggest_refunds_quota_on_503(client, mock_db, owned_job_id, monkeypatch):
    monkeypatch.setenv("QUOTA_AI_CALLS_PER_DAY", "5")
    with patch("app.routes.scorecard_routes._call_groq", new=AsyncMock(side_effect=AIServiceUnavailable("down"))):
        resp = await client.post(f"/api/jobs/{owned_job_id}/scorecard/suggest")
    assert resp.status_code == 503
    assert await _quota_count(mock_db) == 0


async def test_scorecard_brief_refunds_quota_on_503(client, mock_db, owned_job_id, monkeypatch):
    monkeypatch.setenv("QUOTA_AI_CALLS_PER_DAY", "5")
    await mock_db.applications.insert_one({"job_id": owned_job_id, "candidate_id": "c1"})
    await mock_db.scorecards.insert_one({
        "job_id": owned_job_id,
        "candidate_id": "c1",
        "author_uid": "test-user-123",
        "author_name": "Tester",
        "status": "submitted",
        "ratings": [],
        "summary": "Strong Python skills",
    })
    with patch("app.routes.scorecard_routes._call_groq", new=AsyncMock(side_effect=AIServiceUnavailable("down"))):
        resp = await client.post(f"/api/jobs/{owned_job_id}/candidates/c1/scorecards/brief")
    assert resp.status_code == 503
    assert await _quota_count(mock_db) == 0


async def test_cover_letter_retry_refunds_quota_when_ai_unavailable(client, mock_db, owned_job_id, monkeypatch):
    monkeypatch.setenv("QUOTA_AI_CALLS_PER_DAY", "5")
    await mock_db.applications.insert_one({
        "job_id": owned_job_id,
        "candidate_id": "c1",
        "cover_letter": {"text": "Hello", "analysis_status": "unavailable"},
    })
    with patch(
        "app.routes.cover_letter_routes.cl.analyze_and_store",
        new=AsyncMock(return_value={"text": "Hello", "analysis_status": "unavailable"}),
    ):
        resp = await client.post(f"/api/v1/jobs/{owned_job_id}/candidates/c1/cover-letter/analysis")
    assert resp.status_code == 200
    assert resp.json()["cover_letter"]["analysis_status"] == "unavailable"
    assert await _quota_count(mock_db) == 0


async def test_fact_checker_refunds_quota_on_503(client, mock_db, owned_job_id, monkeypatch):
    monkeypatch.setenv("QUOTA_AI_CALLS_PER_DAY", "5")
    await mock_db.applications.insert_one({"job_id": owned_job_id, "candidate_id": "c1"})
    await mock_db.candidates.insert_one({"candidate_id": "c1", "parsed": {}})
    with patch("app.routes.fact_checker_routes.fact_check", new=AsyncMock(side_effect=AIServiceUnavailable("down"))):
        resp = await client.post("/api/fact-checker/c1", json={"message": "Did they build this?"})
    assert resp.status_code == 503
    assert await _quota_count(mock_db) == 0


async def test_fact_checker_keeps_charge_when_answered(client, mock_db, owned_job_id, monkeypatch):
    monkeypatch.setenv("QUOTA_AI_CALLS_PER_DAY", "5")
    await mock_db.applications.insert_one({"job_id": owned_job_id, "candidate_id": "c1"})
    await mock_db.candidates.insert_one({"candidate_id": "c1", "parsed": {}})
    answer = {"response": "Yes", "condition": "general_qa", "extracted_query": ""}
    with patch("app.routes.fact_checker_routes.fact_check", new=AsyncMock(return_value=answer)):
        resp = await client.post("/api/fact-checker/c1", json={"message": "Did they build this?"})
    assert resp.status_code == 200
    assert await _quota_count(mock_db) == 1
