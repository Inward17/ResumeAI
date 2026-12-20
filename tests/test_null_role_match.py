"""Issue #93: role match is None ("not available"), never 0, when it can't be scored."""
from unittest.mock import AsyncMock, patch

from app.routes import resume
from app.services import resume_pipeline
from app.services.skill_matching import pipeline
from tests.conftest import create_owned_job

PARSED = {"skills": "Python, Django", "experience": ["Built APIs in Python"]}


async def _score(required, **embed):
    with patch.object(pipeline, "embed_sections", AsyncMock(**embed)):
        return await pipeline.run_unified_skill_scoring(required_skills=required, parsed=PARSED)


class TestPipeline:
    async def test_no_skills(self):
        assert (await _score([], return_value={"skills": [0.1]}))["jd_match_score"] is None

    async def test_no_embeddings(self):
        assert (await _score(["Python"], return_value={}))["jd_match_score"] is None

    async def test_exception(self):
        assert (await _score(["Python"], side_effect=RuntimeError("down")))["jd_match_score"] is None


class TestApplication:
    async def _candidate(self, mock_db, **job):
        job_id = await create_owned_job(mock_db, **job)
        await mock_db.candidates.insert_one({"candidate_id": "c1", "parsed": PARSED})
        await mock_db.applications.insert_one({"candidate_id": "c1", "job_id": job_id})
        return job_id

    async def test_job_without_skills_stores_and_returns_none(self, client, mock_db):
        job_id = await self._candidate(mock_db, required_skills=[], preferred_skills=[])
        await resume_pipeline._create_application("c1", job_id)
        app = await mock_db.applications.find_one({"candidate_id": "c1"})
        assert app["score_details"]["jd_match_score"] is None
        cand = (await client.get(f"/api/v1/jobs/{job_id}/candidates")).json()["candidates"][0]
        assert cand["jd_match_score"] is None

    async def test_failed_embeddings_fall_back_to_keywords(self, mock_db):
        job_id = await self._candidate(mock_db, required_skills=["Python"])
        with patch.object(pipeline, "embed_sections", AsyncMock(return_value={})):
            await resume_pipeline._create_application("c1", job_id)
        app = await mock_db.applications.find_one({"candidate_id": "c1"})
        assert app["score_details"]["jd_match_score"] == 10.0

    async def test_failed_embeddings_and_no_keyword_result_stay_none(self, client, mock_db):
        job_id = await self._candidate(mock_db, required_skills=["Python"])
        with patch.object(pipeline, "embed_sections", AsyncMock(return_value={})), \
                patch.object(resume_pipeline, "compute_skill_matches", return_value=[]):
            await resume_pipeline._create_application("c1", job_id)
        app = await mock_db.applications.find_one({"candidate_id": "c1"})
        assert app["score_details"]["jd_match_score"] is None
        cand = (await client.get(f"/api/v1/jobs/{job_id}/candidates")).json()["candidates"][0]
        assert cand["jd_match_score"] is None
