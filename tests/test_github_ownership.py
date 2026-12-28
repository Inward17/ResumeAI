"""A linked GitHub account only earns credit once something on GitHub ties it to the candidate."""
from unittest.mock import AsyncMock, patch

import pytest

from app.services.github_services_v2 import ownership
from app.services.github_services_v2.github_service import OWNERSHIP_FLAG, verify_github
from app.services.unified_verification import UnifiedVerificationService

REPO = {"name": "tool", "fork": False, "owner": {"login": "someone"}, "pushed_at": "2026-01-01T00:00:00Z"}


class FakeClient:
    failure = None
    rate_limited = False
    repos_complete = True

    def __init__(self, name=None, email=None, commits=()):
        self.profile, self.commits = {"name": name, "email": email}, list(commits)

    async def get_user(self, _):
        return self.profile

    async def get_user_repos(self, _):
        return [REPO]

    async def get_repo_commits(self, owner, repo, username, max_commits=100, branch=None):
        return self.commits

    async def close(self):
        pass


def commit(name, email="x@example.test"):
    return {"commit": {"author": {"name": name, "email": email}}}


@pytest.mark.parametrize("client, login, expected", [
    (FakeClient("Asha Verma"), "someone", "confirmed"),
    (FakeClient("Verma, Asha R."), "someone", "confirmed"),
    (FakeClient("Ásha Verma"), "someone", "confirmed"),
    (FakeClient(None, "ASHA@example.test"), "someone", "confirmed"),
    (FakeClient(None), "asha-verma99", "confirmed"),
    (FakeClient("nightowl", commits=[commit("nightowl"), commit("Asha Verma")]), "someone", "confirmed"),
    (FakeClient("nightowl", commits=[commit("nightowl", "asha@example.test")]), "someone", "confirmed"),
    (FakeClient(None), "AshaVerma-dev", "confirmed"),
    (FakeClient(None), "vermaasha", "confirmed"),
    (FakeClient(None), "natashavermaak", "unconfirmed"),  # Natasha Vermaak
    (FakeClient("Lena Brandt"), "asha-verma99", "different_name"),
    (FakeClient("Asha"), "someone", "unconfirmed"),
    (FakeClient("Asha Iyer"), "someone", "unconfirmed"),
    (FakeClient(None), "someone", "unconfirmed"),
    (FakeClient("The Octocat", commits=[commit("The Octocat")]), "octocat", "different_name"),
])
async def test_ownership(client, login, expected):
    assert await ownership.check(client, login, [REPO], "Asha Verma", "asha@example.test") == expected


async def test_names_in_other_scripts_and_missing_names():
    assert await ownership.check(FakeClient("आशा वर्मा"), "someone", [], "आशा वर्मा", None) == "confirmed"
    assert await ownership.check(FakeClient("The Octocat"), "someone", [], None, None) == "unconfirmed"


async def _verify(client):
    resume = {"github_username": "someone", "personal_info": {"full_name": "Asha Verma", "email": "asha@example.test"}}
    with patch("app.services.github_services_v2.github_service.GitHubClient", return_value=client):
        return await verify_github("c1", resume)


async def test_someone_elses_account_earns_nothing(mock_db):
    result = await _verify(FakeClient("The Octocat"))
    assert not result.success and result.score100 == 0 and result.redFlags == [OWNERSHIP_FLAG]
    assert "Octocat" not in str(result.to_mongo_dict())  # nothing that names a stranger is stored

    service = UnifiedVerificationService()
    with patch("app.services.unified_verification.verify_github", new=AsyncMock(return_value=result)):
        data = await service.run_unified_verification("c1", github_username="someone", linkedin_url=None, profile_data=None, parsed_resume={})
    assert data.verificationStatus.github == "unconfirmed" and data.verificationStatus.sources["github"] == "ok"
    assert [(d.source, d.severity, d.description) for d in data.verificationStatus.discrepancies] == [("github", "major", OWNERSHIP_FLAG)]
    assert data.matchScore is None and not data.githubData.success and data.githubData.github_v2_data is None


async def test_github_not_answering_is_not_a_mismatch():
    client = FakeClient(None)
    client.failure = "rate_limited"
    result = await _verify(client)
    assert result.sourceStatus == "rate_limited" and result.ownership is None and not result.redFlags


async def test_a_matching_account_name_does_not_hide_that_github_stopped_answering():
    client = FakeClient(None)
    client.failure = "rate_limited"
    with patch.object(ownership, "check", new=AsyncMock(return_value=ownership.CONFIRMED)):
        result = await _verify(client)
    assert not result.success and result.sourceStatus == "rate_limited" and result.ownership is None


async def test_a_request_that_works_on_retry_is_not_a_failure(monkeypatch):
    import httpx
    from app.services.github_services_v2 import github_client
    monkeypatch.setattr(github_client, "backoff", lambda *a: 0)
    for answers, failure in (([500, 200], None), ([500] * 10, "unavailable"), ([429] * 10, "rate_limited")):
        answers = iter(answers)
        client = github_client.GitHubClient()
        client._client = httpx.AsyncClient(base_url="https://github.test", transport=httpx.MockTransport(
            lambda r: httpx.Response(next(answers), json={"name": "x"})))
        await client.get_user("someone")
        assert client.failure == failure


@pytest.mark.parametrize("a, b, same", [
    ("王 小明", "李 小明", False), ("王 伟", "王 伟", True), ("김 민준", "김 민준", True), ("김 민준", "박 민준", False),
    ("राम वर्मा", "राम वर्मा", True), ("राम वर्मा", "श्याम वर्मा", False),
    ("Asha R. Verma", "Asha Verma", True), ("А. Иванов", "Б. Иванов", True),  # only initials differ: as before
])
def test_names_in_other_scripts(a, b, same):
    assert ownership.same_name(a, b) is same
