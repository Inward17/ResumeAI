"""
Deployment hardening (issue #105): /health readiness, the AUTH_DISABLED guard,
and the build-time model list matching the models the app loads.
"""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app import main


class TestHealth:
    async def test_ok_when_database_answers(self, anon_client):
        with patch("app.main.ping_database", AsyncMock(return_value=True)):
            resp = await anon_client.get("/health")
        assert resp.status_code == 200 and resp.json() == {"status": "ok"}
        assert resp.headers["X-Content-Type-Options"] == "nosniff"

    async def test_503_when_ping_fails_or_raises(self, anon_client):
        for mock in (AsyncMock(return_value=False), AsyncMock(side_effect=RuntimeError("boom"))):
            with patch("app.main.ping_database", mock):
                resp = await anon_client.get("/health")
            assert resp.status_code == 503 and resp.json() == {"status": "unavailable"}

    async def test_503_when_ping_hangs(self, anon_client):
        async def hang(**_):
            await asyncio.sleep(60)

        real_wait_for = asyncio.wait_for
        with patch("app.main.ping_database", hang), \
             patch("app.main.asyncio.wait_for", lambda aw, timeout: real_wait_for(aw, 0.01)):
            resp = await anon_client.get("/health")
        assert resp.status_code == 503

    async def test_liveness_never_touches_the_database(self, anon_client):
        with patch("app.main.ping_database", AsyncMock(side_effect=AssertionError)):
            assert (await anon_client.get("/")).status_code == 200


DEPLOY_VARS = [("SPACE_ID", "owner/space"), ("PORT", "7860"), ("RENDER", "true"),
               ("RAILWAY_ENVIRONMENT", "production"), ("FLY_APP_NAME", "resumeai"),
               ("K_SERVICE", "resumeai"), ("DYNO", "web.1"),
               ("ENVIRONMENT", "production"), ("APP_ENV", "Production")]


class TestAuthDisabledGuard:
    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        for name, _ in DEPLOY_VARS:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(main, "AUTH_DISABLED", True)

    @pytest.mark.parametrize("name,value", DEPLOY_VARS)
    def test_refused_on_deployment(self, monkeypatch, name, value):
        monkeypatch.setenv(name, value)
        with pytest.raises(RuntimeError):
            main.check_auth_disabled_allowed()

    def test_local_development_still_works(self, monkeypatch):
        monkeypatch.setenv("PORT", "8000")
        monkeypatch.setenv("ENVIRONMENT", "development")
        main.check_auth_disabled_allowed()

    def test_auth_enabled_starts_anywhere(self, monkeypatch):
        monkeypatch.setattr(main, "AUTH_DISABLED", False)
        for name, value in DEPLOY_VARS:
            monkeypatch.setenv(name, value)
        main.check_auth_disabled_allowed()


def test_prefetch_list_matches_the_models_the_app_loads():
    from scripts import prefetch_models
    from app.services.embedding_service import EMBEDDING_MODEL
    from app.services.github_services_v2.config import BGE_MODEL, BGE_REVISION, CODEBERT_MODEL, CODEBERT_REVISION

    assert prefetch_models.FASTEMBED_MODEL == EMBEDDING_MODEL
    assert set(prefetch_models.TRANSFORMERS_MODELS) == {(CODEBERT_MODEL, CODEBERT_REVISION), (BGE_MODEL, BGE_REVISION)}


def test_hugging_face_deploy_copies_proxy_and_key_settings():
    from pathlib import Path
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/ci-cd.yml").read_text(encoding="utf-8")
    deploy = workflow[workflow.index("Upload backend and sync settings"):]
    assert "PROVIDER_KEYS_SECRET: ${{ secrets.PROVIDER_KEYS_SECRET }}" in deploy
    assert '"PROVIDER_KEYS_SECRET"]' in deploy  # in the Space secrets list
    assert "FORWARDED_ALLOW_IPS: ${{ vars.FORWARDED_ALLOW_IPS }}" in deploy
    assert '"FORWARDED_ALLOW_IPS": os.environ.get("FORWARDED_ALLOW_IPS"' in deploy  # in the Space variables
