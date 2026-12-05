"""GET /api/observability/config: shown only to operators listed in OBSERVABILITY_ADMIN_EMAILS."""
import pytest

from app.auth import AuthUser, get_current_user

URL = "/api/observability/config"


@pytest.fixture()
def as_user(client):
    from app.main import app

    def set_user(**kw):
        user = AuthUser(uid="u1", **kw)
        app.dependency_overrides[get_current_user] = lambda: user
    return set_user


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GRAFANA_URL", "http://localhost:3300/")
    monkeypatch.setenv("OBSERVABILITY_ADMIN_EMAILS", "Ops@Example.com, other@example.com")


async def test_listed_verified_admin_gets_config(client, as_user):
    as_user(email="ops@example.com", email_verified=True, provider="google.com")
    r = await client.get(URL)
    assert r.status_code == 200
    assert r.json() == {"grafana_url": "http://localhost:3300", "dashboard_uid": "resumeai"}


@pytest.mark.parametrize("kw", [
    dict(email="tester@example.com", email_verified=True, provider="google.com"),  # not listed
    dict(email="ops@example.com", email_verified=False, provider="password"),  # unverified
    dict(email="ops@example.com", email_verified=True, provider="api_key", org_id="o1"),  # API key
    dict(email="dev@localhost", email_verified=True, provider="disabled"),  # dev user, auth on
])
async def test_everyone_else_refused(client, as_user, kw):
    as_user(**kw)
    assert (await client.get(URL)).status_code == 403


async def test_nobody_when_admin_list_empty(client, as_user, monkeypatch):
    monkeypatch.setenv("OBSERVABILITY_ADMIN_EMAILS", "")
    as_user(email="ops@example.com", email_verified=True, provider="google.com")
    assert (await client.get(URL)).status_code == 403


@pytest.mark.parametrize("url", ["", "javascript:alert(1)"])
async def test_off_without_grafana_url(client, as_user, monkeypatch, url):
    monkeypatch.setenv("GRAFANA_URL", url)
    as_user(email="ops@example.com", email_verified=True, provider="google.com")
    assert (await client.get(URL)).status_code == 404


async def test_auth_disabled_dev_user_allowed(client, as_user, monkeypatch):
    from app import auth
    monkeypatch.setattr(auth, "AUTH_DISABLED", True)
    monkeypatch.setenv("OBSERVABILITY_ADMIN_EMAILS", "")
    as_user(email="dev@localhost", email_verified=True, provider="disabled")
    assert (await client.get(URL)).status_code == 200


async def test_requires_sign_in(anon_client):
    assert (await anon_client.get(URL)).status_code == 401
