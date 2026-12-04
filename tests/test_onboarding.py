"""
"Try a sample pipeline" and the onboarding checklist (app/routes/onboarding_routes.py).
"""
from unittest.mock import patch

import pytest

from tests.conftest import TEST_USER_UID, create_owned_job


def _sign_in_as(user):
    from app.main import app
    from app.auth import get_current_user
    app.dependency_overrides[get_current_user] = lambda: user


def _user(uid, provider="google.com", org_id=None):
    from app.auth import AuthUser
    return AuthUser(uid=uid, email=f"{uid}@example.com", name=uid, provider=provider, org_id=org_id)


async def _org(client, mock_db):
    await client.get("/api/org")
    return (await mock_db.users.find_one({"uid": TEST_USER_UID}))["org_id"]


async def _add_member(mock_db, org_id, uid, role):
    await mock_db.org_members.insert_one({"org_id": org_id, "uid": uid, "email": f"{uid}@example.com", "role": role})
    await mock_db.users.insert_one({"uid": uid, "org_id": org_id})


def _steps(body):
    return {s["id"]: s["done"] for s in body["steps"]}


class TestSamplePipeline:
    async def test_creates_scored_verified_fictional_candidates_without_ai_or_network(self, client, mock_db):
        with patch("app.services.embedding_service.generate_embedding", side_effect=AssertionError("no embeddings")), \
                patch("httpx.AsyncHTTPTransport.handle_async_request", side_effect=AssertionError("no network")):
            res = await client.post("/api/onboarding/sample")
        assert res.status_code == 200 and res.json()["created"] is True
        job_id = res.json()["job_id"]

        job = (await client.get(f"/api/jobs/{job_id}")).json()
        assert job["is_sample"] is True and "Sample" in job["job_title"] and job["total_candidates"] == 8
        assert len((await client.get(f"/api/jobs/{job_id}/scorecard")).json()["scorecard"]["competencies"]) == 3

        cands = (await client.get(f"/api/v1/jobs/{job_id}/candidates")).json()["candidates"]
        assert len(cands) == 8
        for c in cands:
            assert c["email"].endswith("@example.com") and not c["phone"]
            assert c["jd_match_score"] is not None and c["verification_status"]
        assert await mock_db.candidates.count_documents({"is_sample": True}) == 8
        assert await mock_db.applications.count_documents({"is_sample": True, "interview_questions": {"$exists": True}}) > 0
        # Nothing counted against the daily quota
        assert await mock_db.usage_quotas.count_documents({}) == 0

    async def test_idempotent(self, client, mock_db):
        first = (await client.post("/api/onboarding/sample")).json()
        second = (await client.post("/api/onboarding/sample")).json()
        assert second == {"job_id": first["job_id"], "created": False}
        assert await mock_db.jobs.count_documents({"is_sample": True}) == 1
        assert await mock_db.candidates.count_documents({"is_sample": True}) == 8

    async def test_remove_deletes_only_sample_data(self, client, mock_db):
        real_job = await create_owned_job(mock_db, job_title="Real")
        await _org(client, mock_db)
        await mock_db.applications.insert_one({"job_id": real_job, "candidate_id": "real-1", "status": "Under Review"})
        await mock_db.candidates.insert_one({"candidate_id": "real-1", "parsed": {}})
        await mock_db.verification_data.insert_one({"candidate_id": "real-1", "candidateId": "real-1"})
        job_id = (await client.post("/api/onboarding/sample")).json()["job_id"]
        # A resume someone uploaded into the sample job keeps its candidate record
        await mock_db.applications.insert_one({"job_id": job_id, "candidate_id": "uploaded", "status": "Under Review"})
        await mock_db.candidates.insert_one({"candidate_id": "uploaded", "parsed": {}})

        assert (await client.delete("/api/onboarding/sample")).json() == {"removed": job_id}
        assert await mock_db.jobs.count_documents({"is_sample": True}) == 0
        for coll in ("candidates", "applications", "verification_data"):
            assert await mock_db[coll].count_documents({"is_sample": True}) == 0
        assert await mock_db.applications.count_documents({"job_id": job_id}) == 0
        assert await mock_db.candidates.find_one({"candidate_id": "uploaded"})
        assert await mock_db.applications.find_one({"candidate_id": "real-1"})
        assert await mock_db.candidates.find_one({"candidate_id": "real-1"})
        assert await mock_db.verification_data.find_one({"candidate_id": "real-1"})
        assert (await client.delete("/api/onboarding/sample")).status_code == 404
        # Can be added again afterwards
        assert (await client.post("/api/onboarding/sample")).json()["created"] is True

    async def test_deleting_sample_job_from_jobs_page_removes_its_candidates(self, client, mock_db):
        job_id = (await client.post("/api/onboarding/sample")).json()["job_id"]
        assert (await client.delete(f"/api/jobs/{job_id}")).status_code == 200
        assert await mock_db.candidates.count_documents({"is_sample": True}) == 0

    @pytest.mark.parametrize("role", ["hiring_manager", "interviewer"])
    async def test_restricted_roles_cannot_add_or_remove(self, client, mock_db, role):
        org_id = await _org(client, mock_db)
        await client.post("/api/onboarding/sample")
        await _add_member(mock_db, org_id, "x", role)
        _sign_in_as(_user("x"))
        assert (await client.post("/api/onboarding/sample")).status_code == 403
        assert (await client.delete("/api/onboarding/sample")).status_code == 403
        assert await mock_db.jobs.count_documents({"is_sample": True}) == 1

    async def test_recruiter_can_add(self, client, mock_db):
        org_id = await _org(client, mock_db)
        await _add_member(mock_db, org_id, "rec", "member")
        _sign_in_as(_user("rec"))
        assert (await client.post("/api/onboarding/sample")).json()["created"] is True

    async def test_workspaces_are_isolated(self, client, mock_db):
        await _org(client, mock_db)
        mine = (await client.post("/api/onboarding/sample")).json()["job_id"]
        _sign_in_as(_user("other"))  # gets their own workspace
        assert (await client.get(f"/api/jobs/{mine}")).status_code == 404
        assert (await client.delete("/api/onboarding/sample")).status_code == 404
        theirs = (await client.post("/api/onboarding/sample")).json()
        assert theirs["created"] is True and theirs["job_id"] != mine
        assert (await client.get("/api/onboarding")).json()["sample_job_id"] == theirs["job_id"]

    async def test_api_keys_refused(self, client, mock_db):
        org_id = await _org(client, mock_db)
        _sign_in_as(_user(TEST_USER_UID, provider="api_key", org_id=org_id))
        assert (await client.post("/api/onboarding/sample")).status_code == 403
        assert (await client.get("/api/onboarding")).status_code == 403

    async def test_left_out_of_reports_and_usage(self, client, mock_db):
        real_job = await create_owned_job(mock_db, job_title="Real")
        await _org(client, mock_db)
        await mock_db.applications.insert_one({"job_id": real_job, "candidate_id": "real-1", "status": "Under Review"})
        sample = (await client.post("/api/onboarding/sample")).json()["job_id"]
        report = (await client.get("/api/reports/overview")).json()
        assert report["totals"]["jobs"] == 1 and report["totals"]["candidates"] == 1
        assert (await client.get(f"/api/reports/overview?job_id={sample}")).status_code == 404
        usage = (await client.get("/api/org/usage")).json()["workspace"]
        assert usage["jobs"] == 1 and usage["candidates_total"] == 1


class TestChecklist:
    async def test_new_workspace_nothing_done(self, client, mock_db):
        body = (await client.get("/api/onboarding")).json()
        assert body["complete"] is False and body["dismissed"] is False and body["sample_job_id"] is None
        assert not any(_steps(body).values())

    async def test_steps_tick_from_real_data(self, client, mock_db):
        job_id = await create_owned_job(mock_db)
        org_id = await _org(client, mock_db)
        steps = _steps((await client.get("/api/onboarding")).json())
        assert steps["create_job"] and not steps["add_candidates"]

        await mock_db.applications.insert_one({"job_id": job_id, "candidate_id": "c1", "status": "Under Review",
                                               "status_history": [{"status": "Under Review", "by": None}]})
        steps = _steps((await client.get("/api/onboarding")).json())
        assert steps["add_candidates"] and not steps["review_shortlist"] and not steps["open_interview_kit"]

        await mock_db.applications.update_one({"candidate_id": "c1"}, {
            "$push": {"status_history": {"status": "Shortlisted", "by": TEST_USER_UID}},
            "$set": {"interview_questions": [{"id": 1}]}})
        await mock_db.invites.insert_one({"org_id": org_id, "email": "new@example.com", "status": "pending"})
        body = (await client.get("/api/onboarding")).json()
        assert all(_steps(body).values()) and body["complete"] is True

    async def test_sample_ticks_only_the_candidates_step(self, client, mock_db):
        await client.post("/api/onboarding/sample")
        body = (await client.get("/api/onboarding")).json()
        assert _steps(body) == {"create_job": False, "add_candidates": True, "review_shortlist": False,
                                "open_interview_kit": False, "invite_teammate": False}
        assert body["sample_job_id"]

    async def test_dismiss_is_per_user_and_workspace(self, client, mock_db):
        org_id = await _org(client, mock_db)
        assert (await client.post("/api/onboarding/dismiss")).status_code == 200
        assert (await client.get("/api/onboarding")).json()["dismissed"] is True
        await _add_member(mock_db, org_id, "rec", "member")
        _sign_in_as(_user("rec"))
        assert (await client.get("/api/onboarding")).json()["dismissed"] is False


def test_sample_scorecard_is_a_valid_template():
    from app.services.sample_data import SAMPLE_SCORECARD
    from app.services.scorecards import TemplateIn
    assert len(TemplateIn(**SAMPLE_SCORECARD).competencies) == 3
