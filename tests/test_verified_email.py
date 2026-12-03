"""
Issue #108: accounts with an unverified email address can't spend the hosted
AI, verification or upload quotas. The check lives in use_quota, which every
quota-spending route goes through.
"""
from unittest.mock import AsyncMock, patch

import pytest

from tests.conftest import TEST_USER_UID, create_owned_job
from tests.test_security_access import _sign_in_as

PDF = [("files", ("r.pdf", b"%PDF-1.4 resume", "application/pdf"))]
DETAIL = "Verify your email address before using AI screening features."


def _unverified():
    from app.auth import AuthUser
    return AuthUser(uid=TEST_USER_UID, email="tester@example.com", email_verified=False, provider="password")


@pytest.fixture()
async def candidate(mock_db, owned_job_id):
    await mock_db.applications.insert_one({"job_id": owned_job_id, "candidate_id": "c1"})
    return "c1"


class TestUnverifiedEmail:
    async def test_upload_rejected_and_nothing_counted(self, client, mock_db, owned_job_id):
        _sign_in_as(_unverified())
        resp = await client.post(f"/api/v1/jobs/{owned_job_id}/upload", files=PDF)
        assert resp.status_code == 403 and resp.json()["detail"] == DETAIL
        assert await mock_db.usage_quotas.count_documents({}) == 0
        assert await mock_db.tasks.count_documents({}) == 0

    async def test_ai_route_rejected_and_nothing_counted(self, client, mock_db, candidate):
        _sign_in_as(_unverified())
        check = AsyncMock(return_value={"response": "ok", "condition": "general_qa", "extracted_query": ""})
        with patch("app.routes.fact_checker_routes.fact_check", new=check):
            resp = await client.post(f"/api/fact-checker/{candidate}", json={"message": "hi"})
        assert resp.status_code == 403 and resp.json()["detail"] == DETAIL
        check.assert_not_called()
        assert await mock_db.usage_quotas.count_documents({}) == 0

    async def test_jd_generation_rejected(self, client, mock_db):
        _sign_in_as(_unverified())
        with patch("app.routes.jd_routes._call_groq", new=AsyncMock()) as groq:
            resp = await client.post("/api/jobs/generate-description", json={"job_title": "Data Analyst"})
        assert resp.status_code == 403 and resp.json()["detail"] == DETAIL
        groq.assert_not_called()
        assert await mock_db.usage_quotas.count_documents({}) == 0

    async def test_unverified_owner_cannot_create_api_key(self, client, mock_db):
        await client.get("/api/org")  # creates the personal workspace (owner)
        _sign_in_as(_unverified())
        resp = await client.post("/api/org/api-keys", json={"name": "sync"})
        assert resp.status_code == 403 and resp.json()["detail"] == DETAIL
        assert await mock_db.api_keys.count_documents({}) == 0

    async def test_unverified_can_still_use_the_app(self, client, owned_job_id):
        _sign_in_as(_unverified())
        assert (await client.get("/api/org")).status_code == 200
        assert (await client.get(f"/api/v1/jobs/{owned_job_id}/candidates")).status_code == 200


class TestAllowed:
    async def test_verified_user_uploads(self, client, mock_db, owned_job_id):
        assert (await client.post(f"/api/v1/jobs/{owned_job_id}/upload", files=PDF)).status_code == 200
        assert (await mock_db.usage_quotas.find_one({}))["count"] == 1

    async def test_verified_user_ai_route(self, client, candidate):
        check = AsyncMock(return_value={"response": "ok", "condition": "general_qa", "extracted_query": ""})
        with patch("app.routes.fact_checker_routes.fact_check", new=check):
            assert (await client.post(f"/api/fact-checker/{candidate}", json={"message": "hi"})).status_code == 200

    async def test_api_key_uploads(self, client, mock_db, test_user, owned_job_id):
        from app.auth import AuthUser
        from app.org import ensure_org
        org_id = await ensure_org(test_user)
        # API keys carry no email claim; their creator had to be verified (see above)
        _sign_in_as(AuthUser(uid=TEST_USER_UID, provider="api_key", org_id=org_id))
        assert (await client.post(f"/api/v1/jobs/{owned_job_id}/upload", files=PDF)).status_code == 200

    async def test_auth_disabled_dev_mode(self, anon_client, mock_db, monkeypatch):
        import app.auth
        monkeypatch.setattr(app.auth, "AUTH_DISABLED", True)
        job_id = await create_owned_job(mock_db, owner_uid="dev-user")
        assert (await anon_client.post(f"/api/v1/jobs/{job_id}/upload", files=PDF)).status_code == 200
