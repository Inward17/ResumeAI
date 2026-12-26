"""OpenAPI contract and Schemathesis tests against the FastAPI app (isolated mock DB).

Business invariants: docs/qa/BUSINESS_INVARIANTS.md (INV-API-01 .. INV-API-03).
Uses app.openapi() directly with mongomock-motor; no network or production DB access.
"""
from unittest.mock import patch

import pytest
import schemathesis
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, settings

from app.auth import AuthUser, get_current_user
from app.main import app

PUBLIC_PATHS = {
    "/",
    "/health",
    "/api/client-errors",
    "/api/integrations/oauth/callback/{provider}",
    "/api/public/schedule/{token}",
}

# Build the OpenAPI document directly from FastAPI routes (independent of ENABLE_API_DOCS)
SCHEMA_DICT = app.openapi()
schema = schemathesis.openapi.from_dict(SCHEMA_DICT)
_ALLOWED_KWARGS = {"method", "url", "params", "headers", "cookies", "json", "data", "files", "content"}


_client = TestClient(app, raise_server_exceptions=False)


def _call_case(case):
    kwargs = {k: v for k, v in case.as_transport_kwargs().items() if k in _ALLOWED_KWARGS}
    return _client.request(**kwargs)


def _sample_path(path: str) -> str:
    return (
        path.replace("{job_id}", "000000000000000000000000")
        .replace("{candidate_id}", "cand-nonexistent")
        .replace("{token}", "bad-token")
        .replace("{provider}", "google")
        .replace("{pid}", "gemini")
        .replace("{invite_id}", "000000000000000000000000")
        .replace("{interview_id}", "000000000000000000000000")
        .replace("{key_id}", "000000000000000000000000")
        .replace("{uid}", "missing-uid")
    )


async def test_inv_api_01_all_private_routes_require_auth(anon_client):
    checked = 0
    failures = []
    with patch("app.auth.AUTH_DISABLED", False):
        for path, methods in SCHEMA_DICT.get("paths", {}).items():
            if path in PUBLIC_PATHS:
                continue
            for method in methods:
                if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                    continue
                resp = await anon_client.request(method.upper(), _sample_path(path))
                checked += 1
                if resp.status_code != 401:
                    failures.append(f"{method.upper()} {path} -> {resp.status_code}")
    assert checked > 50, f"Expected >50 authenticated operations, checked {checked}"
    assert not failures, "Routes failing auth check:\n" + "\n".join(failures)


async def test_inv_api_03_public_routes_never_500_on_bad_input(anon_client):
    with patch("app.auth.AUTH_DISABLED", False):
        assert (await anon_client.get("/")).status_code == 200
        assert (await anon_client.get("/health")).status_code in (200, 503)
        r_oauth = await anon_client.get("/api/integrations/oauth/callback/unknown-provider?code=x&state=bad")
        assert 300 <= r_oauth.status_code < 500, f"OAuth callback returned {r_oauth.status_code}"
        r_sched_get = await anon_client.get("/api/public/schedule/invalid-token")
        assert r_sched_get.status_code in (400, 404, 410), f"Schedule GET returned {r_sched_get.status_code}"
        r_sched_post = await anon_client.post("/api/public/schedule/invalid-token", json={"slot": "bad"})
        assert 400 <= r_sched_post.status_code < 500, f"Schedule POST returned {r_sched_post.status_code}"
        r_err = await anon_client.post("/api/client-errors", json={"unexpected": 123})
        assert 400 <= r_err.status_code < 500, f"client-errors returned {r_err.status_code}"


@settings(
    max_examples=2,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@schema.parametrize()
def test_inv_api_02_schemathesis_unauthenticated_no_500(case):
    if case.path == "/health":
        pytest.skip("Health returns 503 without live MongoDB")
    with patch("app.auth.AUTH_DISABLED", False):
        response = _call_case(case)
    assert response.status_code < 500, (
        f"Server error {response.status_code} on unauthenticated {case.method} {case.path}: "
        f"{response.text[:300]}"
    )
    if case.path not in PUBLIC_PATHS:
        # 400 covers malformed JSON/multipart rejected before auth runs; well-formed
        # unauthenticated requests are strictly asserted to return 401 in test_inv_api_01
        assert response.status_code in (400, 401, 403, 404, 405, 422), (
            f"Unexpected status {response.status_code} on unauthenticated {case.method} {case.path}"
        )


@settings(
    max_examples=2,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@schema.parametrize()
def test_inv_api_02_schemathesis_authenticated_no_500(case):
    # Skip /health (503 without DB) and routes that call live external AI/embedding models
    if case.path in ("/health", "/api/jobs", "/api/jobs/generate-description", "/api/org/ai-usage"):
        pytest.skip("Requires external model/service mocking tested in dedicated route suites")
    if case.path == "/api/org" and case.method.upper() == "DELETE":
        pytest.skip("Destructive org deletion covered by dedicated tests")
    if case.path == "/api/auth/me" and case.method.upper() == "DELETE":
        pytest.skip("Destructive account deletion covered by dedicated tests")
    if case.path == "/api/org/integrations/{pid}/test":
        pytest.skip("Outbound provider test covered by dedicated tests")

    user = AuthUser(uid="contract-user", email="contract@example.com", email_verified=True, name="Contract Tester")
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        response = _call_case(case)
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert response.status_code < 500, (
        f"Server error {response.status_code} on {case.method} {case.path} "
        f"(query={case.query}, path_params={case.path_parameters}): {response.text[:300]}"
    )
