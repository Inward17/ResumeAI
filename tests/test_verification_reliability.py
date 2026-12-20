"""
Verification reliability: retry helper, per-source status, credibility from the sources
actually checked, DuckDuckGo -> Firecrawl fallback, shortlist mode and Retry/Verify.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from tests.conftest import TEST_USER_UID, create_owned_job
from tests.test_rbac import _sign_in_as, _user, _workspace
from app.services import resume_pipeline


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    from app.services import http_retry
    sleeps = []

    async def fake(delay):
        sleeps.append(delay)
    monkeypatch.setattr(http_retry, "_sleep", fake)
    return sleeps


def _resp(status, headers=None):
    return httpx.Response(status, headers=headers or {}, request=httpx.Request("GET", "https://example.com"))


# ── Retry helper ────────────────────────────────────────────────────────

class TestRetryHelper:
    async def test_retries_transient_status_then_succeeds(self, _no_sleep):
        from app.services.http_retry import with_retry
        call = AsyncMock(side_effect=[_resp(503), _resp(429), _resp(200)])
        assert (await with_retry(call)).status_code == 200
        assert call.await_count == 3 and len(_no_sleep) == 2

    async def test_honours_retry_after(self, _no_sleep):
        from app.services.http_retry import with_retry
        call = AsyncMock(side_effect=[_resp(429, {"Retry-After": "7"}), _resp(200)])
        await with_retry(call)
        assert _no_sleep == [7.0]

    async def test_gives_up_when_retry_after_is_too_long(self, _no_sleep):
        from app.services.http_retry import with_retry
        call = AsyncMock(return_value=_resp(429, {"Retry-After": "3600"}))
        assert (await with_retry(call)).status_code == 429
        assert call.await_count == 1 and _no_sleep == []

    async def test_last_transient_response_is_returned(self):
        from app.services.http_retry import with_retry
        call = AsyncMock(return_value=_resp(502))
        assert (await with_retry(call, attempts=2)).status_code == 502 and call.await_count == 2

    async def test_client_errors_are_not_retried(self):
        from app.services.http_retry import with_retry
        call = AsyncMock(return_value=_resp(401))
        assert (await with_retry(call)).status_code == 401 and call.await_count == 1

    async def test_timeouts_retried_other_errors_raised(self):
        from app.services.http_retry import with_retry
        call = AsyncMock(side_effect=[httpx.ReadTimeout("slow"), _resp(200)])
        assert (await with_retry(call)).status_code == 200
        with pytest.raises(ValueError):
            await with_retry(AsyncMock(side_effect=ValueError("bad")))

    def test_backoff_is_exponential_with_jitter(self):
        from app.services.http_retry import backoff
        for attempt in range(4):
            d = backoff(attempt, 1.0)
            assert 2 ** attempt / 2 <= d <= 2 ** attempt

    def test_source_status(self):
        from app.services.http_retry import SourceUnavailable, source_status
        err = lambda code: httpx.HTTPStatusError("x", request=httpx.Request("GET", "https://e.com"), response=_resp(code))
        assert source_status(err(429)) == "rate_limited"
        assert source_status(err(503)) == "unavailable"
        assert source_status(httpx.ConnectError("down")) == "unavailable"
        assert source_status(err(400)) == "failed"
        assert source_status(SourceUnavailable("x", "rate_limited")) == "rate_limited"


# ── Third-party calls use it ─────────────────────────────────────────────

class TestLinkedInLookup:
    async def test_firecrawl_busy_without_apify_is_rate_limited(self, monkeypatch):
        from app.services import linkedinScraper
        from app.services.http_retry import SourceUnavailable
        monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-test")
        monkeypatch.delenv("APIFY_TOKEN", raising=False)
        post = AsyncMock(return_value=_resp(429))
        with patch.object(httpx.AsyncClient, "post", post):
            with pytest.raises(SourceUnavailable) as exc:
                await linkedinScraper.scrape_linkedin_profiles(["https://linkedin.com/in/someone"])
        assert exc.value.status == "rate_limited"
        assert post.await_count == 3  # retried with backoff first

    async def test_not_configured_is_unavailable(self, monkeypatch):
        from app.services import linkedinScraper
        from app.services.http_retry import SourceUnavailable
        monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
        monkeypatch.delenv("APIFY_TOKEN", raising=False)
        with pytest.raises(SourceUnavailable) as exc:
            await linkedinScraper.scrape_linkedin_profiles(["https://linkedin.com/in/someone"])
        assert exc.value.status == "unavailable"


class TestGitHubClient:
    async def test_repos_unreachable_is_reported_not_no_repos(self, monkeypatch):
        from app.services.github_services_v2 import github_client, github_service
        monkeypatch.setattr(github_client.asyncio, "sleep", AsyncMock())
        with patch.object(httpx.AsyncClient, "request", AsyncMock(return_value=_resp(503))):
            result = await github_service.verify_github("c1", {"github_username": "octocat"})
        assert result.success is False and result.sourceStatus == "unavailable"

    async def test_repo_list_failing_after_page_one_is_not_scored(self, monkeypatch):
        """PR #125 review: a partial repo list is reported as not checked, so Retry checks GitHub again."""
        from app.services.github_services_v2 import github_client, github_service
        from app.services.unified_verification import _reusable, _source_status
        monkeypatch.setattr(github_client.asyncio, "sleep", AsyncMock())
        page1 = httpx.Response(200, json=[{"name": f"r{i}", "full_name": f"octocat/r{i}", "fork": False}
                                          for i in range(100)], request=httpx.Request("GET", "https://example.com"))

        async def request(method, path, params=None):
            return page1 if (params or {}).get("page") == 1 else _resp(503)
        with patch.object(httpx.AsyncClient, "request", AsyncMock(side_effect=request)):
            result = await github_service.verify_github("c1", {"github_username": "octocat"})
        assert result.success is False and result.sourceStatus == "unavailable"
        assert "part way" in result.error
        assert _source_status(result) == "unavailable"
        stored = {"githubData": result.to_mongo_dict(), "verificationStatus": {"sources": {"github": _source_status(result)}}}
        assert "github" not in _reusable(stored)

    async def test_outage_result_counts_as_failed_in_telemetry(self, monkeypatch):
        """Codex on #143: a GitHubVerificationResult from an outage was counted as "ok"."""
        from app import telemetry
        from app.services.github_services_v2 import github_client, github_service
        monkeypatch.setattr(github_client.asyncio, "sleep", AsyncMock())
        with patch.object(httpx.AsyncClient, "request", AsyncMock(return_value=_resp(503))):
            result = await github_service.verify_github("c1", {"github_username": "octocat"})
        assert telemetry._source_outcome(result) == "failed"
        assert telemetry._source_outcome({"score": 80}) == "ok"

    def test_profile_lists_with_unavailable_entries_are_fetched_again(self):
        """Codex on #143: coding profile / portfolio lists were reused even when a site was down."""
        from app.services.unified_verification import _reusable
        stored = {"verificationStatus": {"sources": {"github": "ok"}},
                  "codingProfilesData": [{"platform": "leetcode", "status": "found"},
                                         {"platform": "codeforces", "status": "unavailable"}],
                  "portfoliosData": [{"platform": "kaggle", "status": "not_found"}]}
        reused = _reusable(stored)
        assert "codingProfiles" not in reused and reused["portfolios"] == stored["portfoliosData"]

    async def test_missing_user_is_a_real_answer(self, monkeypatch):
        from app.services.github_services_v2 import github_service
        with patch.object(httpx.AsyncClient, "request", AsyncMock(return_value=_resp(404))):
            result = await github_service.verify_github("c1", {"github_username": "nobody-here"})
        assert result.success is False and result.sourceStatus is None


# ── Web check: DuckDuckGo, then Firecrawl, else unavailable ─────────────

class TestWebSearchFallback:
    async def test_empty_duckduckgo_falls_back_to_firecrawl(self, monkeypatch):
        from app.services import verifier
        monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-test")
        fc = _resp(200)
        fc._content = b'{"success": true, "data": {"web": [{"url": "https://www.example.com", "title": "Example Corp - official website", "description": "Example Corp"}]}}'
        with patch.object(verifier, "search_web", AsyncMock(return_value=[])), \
             patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=fc)):
            result = await verifier.verify_entity("Example Corp", "experience")
        assert result["verified"] is True and result["top_result"] == "https://www.example.com"

    async def test_no_engine_answering_is_unavailable_not_not_found(self, monkeypatch):
        from app.services import verifier
        monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
        with patch.object(verifier, "search_web", AsyncMock(return_value=[])):
            result = await verifier.verify_entity("Example Corp", "experience")
            profile = await verifier.verify_profile({"experiences": [{"companyName": "Example Corp"}]})
        assert result["match_type"] == "unavailable" and result["unavailable"]
        assert profile == {"error": "Web search is unavailable (no search engine answered)",
                           "source_status": "unavailable"}

    async def test_unavailable_entities_are_left_out_of_the_average(self, monkeypatch):
        from app.services import verifier
        found = {"verified": True, "confidence": 90, "match_type": "x", "top_result": "https://u.example.com"}
        gone = {"verified": False, "confidence": 0, "match_type": "unavailable", "top_result": None, "unavailable": True}
        with patch.object(verifier, "verify_entity", AsyncMock(side_effect=[found, gone])):
            out = await verifier.verify_profile({"educations": [{"schoolName": "Example University"}],
                                                 "experiences": [{"companyName": "Example Corp"}]})
        assert out["education"]["average_score"] == 90
        assert out["experience"]["details"] == []  # not counted as 0

    async def test_duckduckgo_rate_limit_is_retried(self):
        from ddgs.exceptions import RatelimitException
        from app.services import search
        sync = MagicMock(side_effect=[RatelimitException("slow down"), [{"href": "https://example.com"}]])
        with patch.object(search, "_search_sync", sync):
            assert await search.search_web("Example Corp") == [{"href": "https://example.com"}]


# ── Credibility from the sources actually checked ────────────────────────

def _service(mock_db):
    from app.services.unified_verification import UnifiedVerificationService
    return UnifiedVerificationService(db_client=mock_db)


def _gh(score=80.0, **kw):
    m = MagicMock(success=True, username="octocat", score100=score, score40=32, confidenceLevel="HIGH",
                  redFlags=[], sourceStatus=None, **kw)
    m.to_mongo_dict.return_value = {"username": "octocat", "score100": score}
    return m


WEB_OK = {"profile_url": "x", "education": {"details": [{"college": "Example University", "score": 90}],
                                            "average_score": 90, "overall_tag": "Verified"},
          "experience": {"details": [], "average_score": 0, "overall_tag": "Not Found"}}


class TestSourceStatusAndCredibility:
    @patch("app.services.unified_verification.verify_profile", new_callable=AsyncMock, return_value=WEB_OK)
    @patch("app.services.unified_verification.scrape_linkedin_profiles", new_callable=AsyncMock)
    @patch("app.services.unified_verification.verify_github", new_callable=AsyncMock)
    async def test_busy_linkedin_is_left_out_and_weights_renormalised(self, gh, li, web, mock_db):
        from app.services.http_retry import SourceUnavailable
        gh.return_value = _gh(80.0)
        li.side_effect = SourceUnavailable("busy", "rate_limited")
        result = await _service(mock_db).run_unified_verification(
            candidate_id="c1", github_username="octocat", linkedin_url="https://linkedin.com/in/x",
            profile_data={"educations": [{"schoolName": "Example University"}]})
        assert result.verificationStatus.sources == {"github": "ok", "linkedin": "rate_limited", "webCheck": "ok"}
        # GitHub 80 (weight .5) + web capped at 50 (weight .3), over .8: LinkedIn doesn't drag it down
        assert result.matchScore.overallCredibility == pytest.approx((80 * 0.5 + 50 * 0.3) / 0.8, abs=0.01)
        assert result.matchScore.sourcesUsed == ["github", "webCheck"]

    @patch("app.services.unified_verification.verify_profile", new_callable=AsyncMock)
    @patch("app.services.unified_verification.verify_github", new_callable=AsyncMock)
    async def test_nothing_checkable_gives_no_score(self, gh, web, mock_db):
        res = MagicMock(success=False, sourceStatus="unavailable", redFlags=[])
        gh.return_value = res
        web.return_value = {"error": "no engine", "source_status": "unavailable"}
        result = await _service(mock_db).run_unified_verification(
            candidate_id="c2", github_username="octocat", profile_data={"educations": [{"schoolName": "U"}]})
        assert result.matchScore is None
        assert result.verificationStatus.sources == {"github": "unavailable", "linkedin": "skipped",
                                                     "webCheck": "unavailable"}

    @patch("app.services.unified_verification.scrape_linkedin_profiles", new_callable=AsyncMock)
    @patch("app.services.unified_verification.verify_github", new_callable=AsyncMock)
    async def test_retry_reuses_sources_that_were_checked(self, gh, li, mock_db, sample_linkedin_profile):
        previous = {"verificationStatus": {"sources": {"github": "ok", "linkedin": "rate_limited", "webCheck": "skipped"}},
                    "githubData": {"success": True, "username": "octocat", "score": 70, "score100": 70,
                                   "github_v2_data": {"username": "octocat"}}}
        li.return_value = {"status": "success", "data": [sample_linkedin_profile]}
        result = await _service(mock_db).run_unified_verification(
            candidate_id="c3", github_username="octocat", linkedin_url="https://linkedin.com/in/x", previous=previous)
        gh.assert_not_awaited()  # GitHub was fine last time
        li.assert_awaited_once()  # LinkedIn was busy: checked again
        assert result.githubData.score100 == 70 and result.verificationStatus.sources["github"] == "ok"
        assert result.verificationStatus.sources["linkedin"] == "ok"


# ── Shortlist mode ───────────────────────────────────────────────────────

async def _candidate(db, job_id, cid="cand-1", skills="Python"):
    await db.candidates.insert_one({"candidate_id": cid, "github_username": "octocat",
                                    "parsed": {"personal_info": {"full_name": "Casey Example"}, "skills": skills}})


async def _org_with_mode(client, mock_db, mode, threshold=60):
    await client.get("/api/org")
    assert (await client.put("/api/org/verification", json={"mode": mode, "threshold": threshold})).status_code == 200


def _scoring(score, found=True):
    return AsyncMock(return_value={"jd_match_score": score,
                                   "skill_scores": [{"skill": "Python", "score": score, "found": found}]})


class TestShortlistMode:
    async def test_settings_default_and_manager_only(self, client, mock_db):
        await _workspace(client, mock_db)
        assert (await client.get("/api/org")).json()["verification"] == {"mode": "all", "threshold": 60}
        assert (await client.put("/api/org/verification", json={"mode": "shortlist", "threshold": 75})).status_code == 200
        assert (await client.get("/api/org")).json()["verification"] == {"mode": "shortlist", "threshold": 75}
        assert (await client.put("/api/org/verification", json={"mode": "bogus"})).status_code == 422
        _sign_in_as(_user("rec"))
        assert (await client.put("/api/org/verification", json={"mode": "all"})).status_code == 403

    async def test_below_threshold_is_not_checked_yet(self, client, mock_db, owned_job_id):
        from app.routes import resume
        from app.services import resume_pipeline
        await _org_with_mode(client, mock_db, "shortlist")
        await _candidate(mock_db, owned_job_id)
        run = AsyncMock()
        with patch.object(resume_pipeline, "run_unified_skill_scoring", _scoring(4.0)), \
             patch.object(resume_pipeline.unified_verification_service, "run_unified_verification", run):
            await resume_pipeline._run_unified_verification("cand-1", owned_job_id)
        run.assert_not_awaited()
        row = (await client.get(f"/api/v1/jobs/{owned_job_id}/candidates")).json()["candidates"][0]
        assert row["verification_state"] == "not_checked" and row["verification_score"] is None
        assert row["jd_match_score"] == 40.0

    async def test_missing_required_skill_is_a_knockout(self, client, mock_db, owned_job_id):
        from app.routes import resume
        await _org_with_mode(client, mock_db, "shortlist")
        await _candidate(mock_db, owned_job_id)
        run = AsyncMock()
        with patch.object(resume_pipeline, "run_unified_skill_scoring", _scoring(9.0, found=False)), \
             patch.object(resume_pipeline.unified_verification_service, "run_unified_verification", run):
            await resume_pipeline._run_unified_verification("cand-1", owned_job_id)
        run.assert_not_awaited()
        app = await mock_db.applications.find_one({"candidate_id": "cand-1"})
        assert app["score_details"]["missing_required_skills"] == ["Python"]

    async def test_hidden_text_unchecked_is_not_auto_verified(self, client, mock_db, owned_job_id):
        """#121: a file whose hidden-text check couldn't run isn't scored, so shortlist mode never verifies it."""
        from app.routes import resume
        await _org_with_mode(client, mock_db, "shortlist")
        await _candidate(mock_db, owned_job_id)
        await mock_db.candidates.update_one({}, {"$set": {"hidden_text_unchecked": True}})
        run = AsyncMock()
        with patch.object(resume_pipeline, "run_unified_skill_scoring", _scoring(9.0)),              patch.object(resume_pipeline.unified_verification_service, "run_unified_verification", run):
            await resume_pipeline._run_unified_verification("cand-1", owned_job_id)
        run.assert_not_awaited()
        app = await mock_db.applications.find_one({"candidate_id": "cand-1"})
        assert app["score_details"]["score_source"] == "unchecked" and app["score_details"]["overall_score"] is None

    async def test_above_threshold_is_verified(self, client, mock_db, owned_job_id):
        from app.routes import resume
        await _org_with_mode(client, mock_db, "shortlist")
        await _candidate(mock_db, owned_job_id)
        run = AsyncMock(return_value=None)
        with patch.object(resume_pipeline, "run_unified_skill_scoring", _scoring(8.0)), \
             patch.object(resume_pipeline.unified_verification_service, "run_unified_verification", run):
            await resume_pipeline._run_unified_verification("cand-1", owned_job_id)
        run.assert_awaited_once()

    async def test_mode_all_keeps_current_behaviour(self, client, mock_db, owned_job_id):
        from app.routes import resume
        await client.get("/api/org")
        await _candidate(mock_db, owned_job_id)
        run = AsyncMock(return_value=None)
        with patch.object(resume_pipeline, "run_unified_skill_scoring", _scoring(1.0)), \
             patch.object(resume_pipeline.unified_verification_service, "run_unified_verification", run):
            await resume_pipeline._run_unified_verification("cand-1", owned_job_id)
        run.assert_awaited_once()


# ── Verify / Retry endpoint ──────────────────────────────────────────────

def _url(job_id, cid="cand-1"):
    return f"/api/v1/jobs/{job_id}/candidates/{cid}/verify"


async def _applied(mock_db, job_id, cid="cand-1"):
    await _candidate(mock_db, job_id, cid)
    await mock_db.applications.insert_one({"job_id": job_id, "candidate_id": cid, "status": "Under Review",
                                           "score_details": {"score_source": "not_checked"}})


class TestVerifyEndpoint:
    async def test_queues_one_run_per_candidate(self, client, mock_db, owned_job_id):
        await client.get("/api/org")
        await _applied(mock_db, owned_job_id)
        first = await client.post(_url(owned_job_id))
        assert first.status_code == 202 and first.json() == {"status": "queued", "only_failed": True}
        assert (await client.post(_url(owned_job_id))).status_code == 409
        assert (await client.get(_url(owned_job_id))).json()["status"] == "queued"
        assert (await mock_db.tasks.find_one({"task_id": "verify:cand-1"}))["org_id"]  # fair queueing key
        doc = await mock_db.usage_quotas.find_one({"kind": "verification"})
        assert doc["count"] == 1 and doc["features"]["verification"] == 1  # the refused second run is not counted

    async def test_race_on_the_unique_task_id_refunds(self, client, mock_db, owned_job_id):
        await client.get("/api/org")
        await _applied(mock_db, owned_job_id)
        await mock_db.tasks.create_index("task_id", unique=True)
        # A run another request just claimed (the pre-check can't see it in this test)
        await mock_db.tasks.insert_one({"task_id": "verify:cand-1", "status": "processing"})
        assert (await client.post(_url(owned_job_id))).status_code == 409
        assert (await mock_db.usage_quotas.find_one({"kind": "verification"}))["count"] == 0

    async def test_blocked_while_the_upload_is_still_screening(self, client, mock_db, owned_job_id):
        await client.get("/api/org")
        await _applied(mock_db, owned_job_id)
        await mock_db.tasks.insert_one({"task_id": "cand-1", "job_id": owned_job_id, "status": "verifying"})
        assert (await client.post(_url(owned_job_id))).status_code == 409

    async def test_quota_and_permissions(self, client, mock_db, monkeypatch):
        _, assigned, _ = await _workspace(client, mock_db)
        await mock_db.candidates.update_one({"candidate_id": "cand-a"}, {"$set": {"github_username": "octocat"}})
        _sign_in_as(_user("iv"))
        assert (await client.post(_url(assigned, "cand-a"))).status_code == 403
        _sign_in_as(_user("rec"))
        assert (await client.post(_url(assigned, "nobody"))).status_code == 404
        monkeypatch.setenv("QUOTA_VERIFICATIONS_PER_DAY", "0")
        assert (await client.post(_url(assigned, "cand-a"))).status_code == 429

    async def test_task_reverifies_and_rescores_existing_applications(self, client, mock_db, owned_job_id):
        from app.routes import resume
        await client.get("/api/org")
        await _applied(mock_db, owned_job_id)
        assert (await client.post(_url(owned_job_id, ) + "?full=true")).status_code == 202
        task = await mock_db.tasks.find_one({"task_id": "verify:cand-1"})
        assert task["only_failed"] is False and task["job_id"] == owned_job_id  # job cleanup finds it
        model = MagicMock()
        model.matchScore.overallCredibility = 72.0
        model.to_mongo_dict.return_value = {"matchScore": {"overallCredibility": 72.0, "sourcesUsed": ["github"]},
                                            "verificationStatus": {"github": "verified", "sources": {"github": "ok"}}}
        with patch.object(resume_pipeline.unified_verification_service, "run_unified_verification", AsyncMock(return_value=model)), \
             patch.object(resume_pipeline, "run_unified_skill_scoring", _scoring(8.0)):
            await resume_pipeline.process_resume_task(task)
        assert (await mock_db.tasks.find_one({"task_id": "verify:cand-1"}))["status"] == "done"
        row = (await client.get(f"/api/v1/jobs/{owned_job_id}/candidates")).json()["candidates"][0]
        assert row["verification_score"] == 72.0 and row["verification_state"] == "verified"
        assert row["sources_used"] == ["github"]
        # Upload progress for the job doesn't count the Verify run
        assert (await client.get(f"/api/v1/jobs/{owned_job_id}/tasks")).json()["counts"]["total"] == 0

    async def test_removed_candidate_is_not_brought_back(self, client, mock_db, owned_job_id):
        from app.routes import resume
        await client.get("/api/org")
        await _applied(mock_db, owned_job_id)
        await client.post(_url(owned_job_id))
        task = await mock_db.tasks.find_one({"task_id": "verify:cand-1"})
        await mock_db.applications.delete_many({})
        run = AsyncMock(return_value=None)
        with patch.object(resume_pipeline.unified_verification_service, "run_unified_verification", run):
            await resume_pipeline.process_verify_task(task)
        assert await mock_db.applications.count_documents({}) == 0
        run.assert_not_awaited()  # nothing sent out for an application that is gone

    async def test_candidate_removed_during_a_queue_run_keeps_no_results(self, client, mock_db, owned_job_id):
        """The task and candidate are removed while the worker is checking: its late results are deleted."""
        from app.routes import resume
        from app.services import task_queue as tq
        await client.get("/api/org")
        await _applied(mock_db, owned_job_id)
        await client.post(_url(owned_job_id))
        queue = tq.TaskQueue()
        task = await queue._claim()

        async def removed_meanwhile(**kwargs):
            await mock_db.verification_data.insert_one({"candidateId": "cand-1", "late": True})
            await mock_db.tasks.delete_many({})
            await mock_db.candidates.delete_many({})
            await mock_db.applications.delete_many({})
            return None

        async def handler(t):
            await resume_pipeline.process_resume_task(t)
        queue._handler, queue._slots = handler, asyncio.Semaphore(0)
        with patch.object(resume_pipeline.unified_verification_service, "run_unified_verification", new=removed_meanwhile):
            await queue._run(task)
        assert await mock_db.verification_data.count_documents({}) == 0
        assert await mock_db.applications.count_documents({}) == 0 and await mock_db.tasks.count_documents({}) == 0

    async def test_deleting_the_job_cancels_queued_verification(self, client, mock_db, owned_job_id):
        """PR #125 review: job cleanup removes the run, and a worker already holding it calls no provider."""
        from app.routes import resume
        await client.get("/api/org")
        await _applied(mock_db, owned_job_id)
        await client.post(_url(owned_job_id))
        task = await mock_db.tasks.find_one({"task_id": "verify:cand-1"})
        assert (await client.delete(f"/api/jobs/{owned_job_id}")).status_code == 200
        assert await mock_db.tasks.count_documents({}) == 0
        run, keys = AsyncMock(return_value=None), AsyncMock()
        with patch.object(resume_pipeline.unified_verification_service, "run_unified_verification", run),              patch.object(resume_pipeline.provider_keys, "use_org", keys):
            await resume_pipeline.process_resume_task(task)
        run.assert_not_awaited()
        keys.assert_not_awaited()

    async def test_sample_job_is_never_verified(self, client, mock_db, owned_job_id):
        from bson import ObjectId
        from app.routes import resume
        await client.get("/api/org")
        await _applied(mock_db, owned_job_id)
        await mock_db.jobs.update_one({"_id": ObjectId(owned_job_id)}, {"$set": {"is_sample": True}})
        assert (await client.post(_url(owned_job_id))).status_code == 409
        run = AsyncMock(return_value=None)
        task = {"task_id": "verify:cand-1", "type": "verify", "job_id": owned_job_id, "resolved_candidate_id": "cand-1"}
        with patch.object(resume_pipeline.unified_verification_service, "run_unified_verification", run):
            await resume_pipeline.process_resume_task(task)
        run.assert_not_awaited()

    async def test_missing_workspace_never_falls_back_to_server_keys(self, client, mock_db, owned_job_id):
        from bson import ObjectId
        from app.routes import resume
        await client.get("/api/org")
        await _applied(mock_db, owned_job_id)
        await client.post(_url(owned_job_id))
        task = await mock_db.tasks.find_one({"task_id": "verify:cand-1"})
        job = await mock_db.jobs.find_one({"_id": ObjectId(owned_job_id)})
        await mock_db.orgs.delete_one({"_id": ObjectId(job["org_id"])})
        run, keys = AsyncMock(return_value=None), AsyncMock()
        with patch.object(resume_pipeline.unified_verification_service, "run_unified_verification", run),              patch.object(resume_pipeline.provider_keys, "use_org", keys):
            await resume_pipeline.process_resume_task(task)
        run.assert_not_awaited()
        keys.assert_not_awaited()
        done = await mock_db.tasks.find_one({"task_id": "verify:cand-1"})
        assert done["status"] == "verification_failed" and "workspace" in done["error"]

    async def test_shortlist_replacement_upload_does_not_reuse_old_verification(self, client, mock_db, owned_job_id):
        """PR #125 review: deferred verification must not show the previous resume's credibility."""
        from datetime import datetime, timedelta
        from app.routes import resume
        await _org_with_mode(client, mock_db, "shortlist")
        await _candidate(mock_db, owned_job_id)
        old = datetime.utcnow() - timedelta(days=3)
        await mock_db.verification_data.insert_one({
            "candidateId": "cand-1", "updatedAt": old,
            "matchScore": {"overallCredibility": 91.0, "sourcesUsed": ["github"]},
            "verificationStatus": {"github": "verified", "sources": {"github": "ok"}}})
        # The replacement resume lists another GitHub account
        await mock_db.candidates.update_one({"candidate_id": "cand-1"}, {"$set": {
            "github_username": "someone-else", "uploaded_at": datetime.utcnow()}})
        run = AsyncMock()
        with patch.object(resume_pipeline, "run_unified_skill_scoring", _scoring(4.0)),              patch.object(resume_pipeline.unified_verification_service, "run_unified_verification", run):
            await resume_pipeline._run_unified_verification("cand-1", owned_job_id)
        run.assert_not_awaited()
        row = (await client.get(f"/api/v1/jobs/{owned_job_id}/candidates")).json()["candidates"][0]
        assert row["verification_state"] == "not_checked" and row["verification_score"] is None
        # A result made for this resume (its version, app.services.app_resume) is used
        version = (await mock_db.applications.find_one({"candidate_id": "cand-1"}))["resume"]["version"]
        await mock_db.verification_data.update_one({}, {"$set": {"updatedAt": datetime.utcnow() + timedelta(seconds=1),
                                                                 "resumeVersion": version}})
        await resume_pipeline._create_application("cand-1", owned_job_id, not_checked=True)
        row = (await client.get(f"/api/v1/jobs/{owned_job_id}/candidates")).json()["candidates"][0]
        assert row["verification_score"] == 91.0
