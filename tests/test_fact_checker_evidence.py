"""Fact checker: what the evidence sent to the AI says about resume, GitHub and originality."""
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.services import fact_checker_service as fc
from app.services.github_services_v2 import github_client

CANDIDATE = {"parsed": {"skills": ["JavaScript", "MongoDB", "C++"], "personal_info": {"github": "https://github.com/asha/"},
                        "projects": [{"name": "Ledger Lite", "description": "Double-entry API"}, "Weather bot"]}}
NO_GITHUB = {"parsed": {"skills": "Python"}}


def repo(name, **kw):
    return {"name": name, "language": None, "description": None, "topics": None, "fork": False, **kw}


class FakeGitHub:
    def __init__(self, repos=(), commits=(), failure=None, complete=True, error=None):
        self.repos, self.commits, self.failure = list(repos), list(commits), failure
        self.repos_complete, self.error, self.closed = complete, error, False

    async def get_user_repos(self, username):
        assert username == "asha"
        if self.error:
            raise self.error
        return self.repos

    async def get_repo_commits(self, *a, **k):
        return self.commits

    async def close(self):
        self.closed = True


async def evidence(handler, query, candidate=CANDIDATE, github_data=None, github=None):
    """The evidence a handler gathers (its answer when the AI returns nothing)."""
    github = github or FakeGitHub()
    with patch.object(fc, "groq_chat", AsyncMock(return_value="")), \
         patch.object(github_client, "GitHubClient", return_value=github) as made:
        out = await handler(query, candidate, {"githubData": github_data or {}}, "Asha")
    assert github.closed or not made.called
    return out


@pytest.mark.parametrize("tech,text,found", [
    ("Java", "JavaScript, MongoDB", False), ("Go", "MongoDB, Django", False), ("R", "React, Docker", False),
    ("C", "C++, C#", False), ("SQL", "NoSQL", False), ("Java", "Java, Spring", True), ("go", "Go", True),
    ("C++", "C, C++", True), ("React", "ReactJS", True), ("React", "React.js", True), ("Python", "Python3", True),
    (".NET", "ASP.NET Core", True), ("java", "", False), ("  ", "Java", False),
])
def test_technology_is_matched_as_a_whole_word(tech, text, found):
    assert fc._names_tech(tech, text) is found


class TestTech:
    async def test_another_skill_is_not_evidence(self):
        out = await evidence(fc._handle_verify_tech, "Java", github=FakeGitHub([repo("javascript-notes", language="JavaScript")]))
        assert "'Java' is NOT listed" in out and "No repositories found using 'Java'" in out

    async def test_stored_repo_is_named_once(self):
        stored = {"cloneAnalysis": {"repoDetails": [{"repo": "rust-parser", "skipped": True}, {"repo": "rust-parser"},
                                                    {"skipped": True, "reason": "x"}]}}
        out = await evidence(fc._handle_verify_tech, "Rust", github_data=stored)
        assert out.count("rust-parser") == 1 and "GitHub (cached)" in out

    async def test_live_repos(self):
        repos = [repo("a", language="Go"), repo("b", topics=["go"]), repo("c", description="ready to go"), repo("d-go")]
        out = await evidence(fc._handle_verify_tech, "Go", github=FakeGitHub(repos))
        assert "Found 3 repos using 'Go': a, b, d-go" in out  # "go" in a sentence isn't the language


@pytest.mark.parametrize("handler", [fc._handle_verify_tech, fc._handle_verify_project, fc._handle_verify_authenticity])
class TestLookupThatCouldNotRun:
    """Not being able to ask GitHub is never reported as the candidate having nothing there."""

    @pytest.mark.parametrize("github", [
        lambda: FakeGitHub(failure="rate_limited"), lambda: FakeGitHub(error=httpx.ConnectError("down")),
        lambda: FakeGitHub([repo("other")], failure="unavailable", complete=False)])
    async def test_github_down(self, handler, github):
        out = await evidence(handler, "Terraform", github=github())
        assert "Could not be checked" in out and "❌" not in out

    async def test_no_profile(self, handler):
        out = await evidence(handler, "Terraform", candidate=NO_GITHUB)
        assert "no GitHub profile on file" in out and "❌" not in out

    async def test_checked_and_absent(self, handler):
        out = await evidence(handler, "Terraform", github=FakeGitHub([repo("other")]))
        assert "❌ **GitHub:** No " in out

    async def test_a_retry_that_worked_counts_as_checked(self, handler):
        out = await evidence(handler, "Terraform", github=FakeGitHub([repo("other")], failure="unavailable"))
        assert "❌ **GitHub:** No " in out


class TestProject:
    async def test_resume_and_stored_match(self):
        stored = {"resumeVerification": {"matches": [{"projectName": "Ledger Lite", "repoName": "ledger-lite", "similarity": 0.9}]}}
        out = await evidence(fc._handle_verify_project, "ledger lite app", github_data=stored)
        assert "'Ledger Lite' IS listed" in out and "Repo 'ledger-lite'" in out

    async def test_live_fork_is_pointed_out(self):
        out = await evidence(fc._handle_verify_project, "weather bot", github=FakeGitHub([repo("weather-bot", fork=True)]))
        assert "'Weather bot' IS listed" in out and "THIS REPOSITORY IS A FORK" in out


class TestAuthenticity:
    async def test_few_commits_warn(self):
        out = await evidence(fc._handle_verify_authenticity, "ledger", github=FakeGitHub([repo("ledger")], commits=[{}]))
        assert "Commits by candidate:** 1" in out and "Very few commits" in out

    async def test_commits_that_could_not_be_read_do_not_accuse(self):
        out = await evidence(fc._handle_verify_authenticity, "ledger", github=FakeGitHub([repo("ledger")], failure="rate_limited"))
        assert "could not be checked" in out and "Very few commits" not in out

    async def test_stored_signals(self):
        stored = {"score100": 40, "redFlags": ["Forks"], "cloneAnalysis": {
            "codeOriginality": 0.2, "codeVerdict": "COPIED", "readmeVerdict": "ORIGINAL", "repoDetails": [{"repo": "a", "skipped": False}]},
            "behavioralAnalysis": {"behavioralAuthenticity": 0.5, "commitConsistency": 0.3, "burstRisk": 0.8}}
        out = await evidence(fc._handle_verify_authenticity, "a", github_data=stored)
        assert "20.0% — Verdict: COPIED" in out and "HIGH (80.0%)" in out and "Forks" in out

    async def test_nothing_compared_is_not_100_percent_original(self):
        stored = {"score100": 70, "cloneAnalysis": {"codeOriginality": 1.0, "codeVerdict": "ORIGINAL", "readmeVerdict": "ORIGINAL",
                                                    "repoDetails": [{"repo": "a", "skipped": True, "reason": "Timeout"}]}}
        out = await evidence(fc._handle_verify_authenticity, "a", github_data=stored)
        assert "no comparison could be made" in out and "100.0%" not in out and "README Verdict" not in out


class TestRouting:
    @pytest.mark.parametrize("raw,condition,query", [
        ('```json\n{"condition": "verify_tech", "extracted_query": "Go"}\n```', "verify_tech", "Go"),
        ('{"condition": "something else", "extracted_query": "Go"}', "general_qa", "Go"),
        ('{"condition": "verify_tech", "extracted_query": null}', "verify_tech", "the message"),
        ('{"condition": "verify_tech", "extracted_query": ["Go"]}', "verify_tech", "the message"),
        ("[1]", "general_qa", "the message"), ("sorry", "general_qa", "the message"), ("", "general_qa", "the message"),
    ])
    async def test_classifier_output(self, raw, condition, query):
        with patch.object(fc, "groq_chat", AsyncMock(return_value=raw)):
            assert await fc._classify_intent("the message", "Asha") == {"condition": condition, "extracted_query": query}

    @pytest.mark.parametrize("condition", ["verify_tech", "verify_project", "verify_authenticity", "general_qa"])
    async def test_each_condition_reaches_its_handler(self, condition):
        with patch.object(fc, "_classify_intent", AsyncMock(return_value={"condition": condition, "extracted_query": "q"})), \
             patch.object(fc, "_fetch_candidate_context", AsyncMock(return_value={"candidate": {}, "verification": {}})), \
             patch.object(fc, f"_handle_{condition}", AsyncMock(return_value="answer")) as called:
            out = await fc.fact_check("c1", "question")
        called.assert_awaited_once()
        assert out == {"response": "answer", "condition": condition, "extracted_query": "q"}


async def test_expired_github_token_is_a_failed_lookup_not_an_empty_account():
    client = github_client.GitHubClient(token="t")
    await client._client.aclose()
    client._client = httpx.AsyncClient(base_url="https://api.github.test",
                                       transport=httpx.MockTransport(lambda request: httpx.Response(401)))
    try:
        assert await client.get_user_repos("asha") == [] and client.failure == "unavailable"
    finally:
        await client.close()
