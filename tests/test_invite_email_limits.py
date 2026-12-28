"""Emails sent with the server's mail account: verified sender, per-workspace daily limit,
per-user rate limit, one invite email per address per day, and plain quoted names."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.auth import AuthUser


def _sign_in_as(user):
    from app.main import app
    from app.auth import get_current_user
    app.dependency_overrides[get_current_user] = lambda: user


def _mail_stub(ok=True):
    resp = MagicMock(status_code=200 if ok else 500, content=b"{}")
    resp.json.return_value = {"successful": ok}
    http = MagicMock()
    http.__aenter__ = AsyncMock(return_value=http)
    http.__aexit__ = AsyncMock(return_value=False)
    http.post = AsyncMock(return_value=resp)
    return http


@pytest.fixture()
def mail(monkeypatch):
    from app import org
    monkeypatch.setenv("COMPOSIO_API_KEY", "test")
    http = _mail_stub()
    with patch.object(org.httpx, "AsyncClient", return_value=http):
        yield http


async def _invite(client, email):
    resp = await client.post("/api/org/invites", json={"email": email})
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestInviteEmailLimits:
    async def test_unverified_inviter_gets_link_but_no_email(self, client, mock_db, mail):
        _sign_in_as(AuthUser(uid="new", email="new@example.com", email_verified=False))
        invite = await _invite(client, "friend@example.com")
        assert invite["email_sent"] is False and "Verify your email" in invite["email_error"]
        assert invite["join_url"]
        mail.post.assert_not_called()

    async def test_daily_workspace_limit(self, client, mock_db, mail, monkeypatch):
        monkeypatch.setenv("QUOTA_EMAILS_PER_DAY", "2")
        sent = [(await _invite(client, f"p{i}@example.com"))["email_sent"] for i in range(3)]
        assert sent == [True, True, False]
        assert mail.post.call_count == 2
        last = (await client.get("/api/org")).json()["invites"][0]
        assert last["email"] == "p2@example.com" and "limit" in last["email_error"]

    async def test_reinvite_same_address_sends_one_email_per_day(self, client, mock_db, mail):
        first = await _invite(client, "friend@example.com")
        again = await _invite(client, "friend@example.com")
        assert first["email_sent"] is True and again["email_sent"] is False
        assert again["join_url"] != first["join_url"]
        assert mail.post.call_count == 1

    async def test_parallel_reinvites_send_one_email(self, client, mock_db):
        import asyncio
        async def slow_send(*a, **k):
            await asyncio.sleep(0.05)
            return None
        with patch("app.routes.org_routes.send_invite_email", AsyncMock(side_effect=slow_send)) as send:
            answers = await asyncio.gather(*[client.post("/api/org/invites", json={"email": "race@example.com"}) for _ in range(4)])
        assert send.await_count == 1
        # The rest are told so (409) instead of replacing the link that is being emailed
        assert {a.status_code for a in answers} <= {200, 409}
        assert sum(a.json()["email_sent"] for a in answers if a.status_code == 200) == 1

    async def test_failed_invite_email_frees_the_address(self, client, mock_db):
        with patch("app.routes.org_routes.send_invite_email", AsyncMock(return_value="Mail is down")):
            first = await _invite(client, "retry@example.com")
        with patch("app.routes.org_routes.send_invite_email", AsyncMock(return_value=None)) as send:
            second = await _invite(client, "retry@example.com")
        assert first["email_sent"] is False and second["email_sent"] is True and send.await_count == 1

    async def test_per_user_rate_limit(self, client, mock_db, monkeypatch):
        monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "2")
        with patch("app.routes.org_routes.send_invite_email", AsyncMock(return_value=None)):
            codes = [(await client.post("/api/org/invites", json={"email": f"r{i}@example.com"})).status_code
                     for i in range(3)]
        assert codes == [200, 200, 429]

    async def test_failed_send_is_not_counted(self, mock_db, monkeypatch, test_user):
        from app import org
        monkeypatch.setenv("COMPOSIO_API_KEY", "test")
        with patch.object(org.httpx, "AsyncClient", return_value=_mail_stub(ok=False)):
            assert await org.send_email("a@example.com", "Hi", "Body", org_id="o1", user=test_user)
        doc = await org.db.usage_quotas.find_one({"org_id": "o1", "kind": "email"})
        assert doc["count"] == 0

    async def test_public_page_sends_count_against_the_workspace(self, mock_db, mail, monkeypatch):
        from app import org
        monkeypatch.setenv("QUOTA_EMAILS_PER_DAY", "1")
        assert await org.send_email("a@example.com", "Hi", "Body", org_id="o1", user=None) is None
        assert "limit" in await org.send_email("a@example.com", "Hi", "Body", org_id="o1", user=None)
        assert mail.post.call_count == 1


class TestInviteEmailText:
    def test_plain_name(self):
        from app.org import plain_name
        assert plain_name("Visit www.example.com now") == "Visit www example com now"
        assert plain_name("go https://evil.example/x") == "go https evil example x"
        assert plain_name("Acme\r\nBcc: x") == "Acme Bcc: x"
        assert len(plain_name("x" * 200)) == 60

    async def test_email_quotes_names_and_shows_sender_address(self, mock_db, mail):
        from app import org
        user = AuthUser(uid="u", email="owner@example.com", email_verified=True, name="Read example.com")
        assert await org.send_invite_email("a@example.com", "Visit example.com\nnow", "http://localhost:3000/join/t",
                                           org_id="o1", user=user) is None
        args = mail.post.call_args.kwargs["json"]["arguments"]
        assert args["subject"] == 'Invitation to join "Visit example com now" on HireCert'
        assert "Read example com (owner@example.com)" in args["body"]
        assert "&ldquo;Visit example com now&rdquo;" in args["body"]
