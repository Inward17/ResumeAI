"""The same request sent twice, or two people at once: one job, one invite, one AI run, no lost edit."""
import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from app.org import hash_secret

JOB = {"job_title": "Backend Engineer", "job_description": "Builds APIs.", "required_skills": ["Python"]}


@pytest.fixture(autouse=True)
def _no_model():
    with patch("app.routes.job_routes._jd_embedding", new=AsyncMock(return_value=[0.1])):
        yield


async def _index(mock_db, name):
    from app.database import _INDEXES
    for collection, keys, options in _INDEXES:
        if options.get("name") == name:
            await mock_db[collection].create_index(keys, **options)
            return
    raise AssertionError(f"no index {name}")


class TestCreateJobOnce:
    async def test_same_key_returns_the_first_job(self, client, mock_db):
        first = (await client.post("/api/jobs", json=JOB, headers={"Idempotency-Key": "k1"})).json()
        again = await client.post("/api/jobs", json=JOB, headers={"Idempotency-Key": "k1"})
        assert again.status_code == 200 and again.json()["id"] == first["id"]
        assert await mock_db.jobs.count_documents({}) == 1

    async def test_no_key_or_another_key_makes_another_job(self, client, mock_db):
        for headers in ({}, {}, {"Idempotency-Key": "a"}, {"Idempotency-Key": "b"}):
            assert (await client.post("/api/jobs", json=JOB, headers=headers)).status_code == 200
        assert await mock_db.jobs.count_documents({}) == 4

    async def test_both_past_the_first_check(self, client, mock_db):
        await _index(mock_db, "one_job_per_create_request")
        both_checked = asyncio.Barrier(2)

        async def embedding(_):
            await both_checked.wait()
            return [0.1]

        with patch("app.routes.job_routes._jd_embedding", new=embedding):
            a, b = await asyncio.gather(*(client.post("/api/jobs", json=JOB, headers={"Idempotency-Key": "k"}) for _ in range(2)))
        assert a.json()["id"] == b.json()["id"]
        assert await mock_db.jobs.count_documents({}) == 1

    async def test_another_persons_key_is_not_shared(self, client, mock_db):
        await client.post("/api/jobs", json=JOB, headers={"Idempotency-Key": "k"})
        await mock_db.jobs.update_one({}, {"$set": {"owner_uid": "someone-else"}})
        await client.post("/api/jobs", json=JOB, headers={"Idempotency-Key": "k"})
        assert await mock_db.jobs.count_documents({}) == 2


class TestEditJob:
    async def test_an_edit_that_missed_another_is_refused(self, client, mock_db):
        job = (await client.post("/api/jobs", json=JOB)).json()
        assert job["version"] == 0
        url = f"/api/jobs/{job['id']}"
        first = await client.put(url, json={"location": "Pune", "version": 0})
        assert first.status_code == 200 and first.json()["version"] == 1
        second = await client.put(url, json={"location": "Mumbai", "version": 0})
        assert second.status_code == 409 and "Someone else changed this job" in second.json()["detail"]
        assert (await client.get(url)).json()["location"] == "Pune"
        assert (await client.put(url, json={"location": "Mumbai", "version": 1})).json()["location"] == "Mumbai"

    async def test_the_same_edit_sent_again_is_fine(self, client):
        url = f"/api/jobs/{(await client.post('/api/jobs', json=JOB)).json()['id']}"
        for _ in range(2):
            resp = await client.put(url, json={"location": "Pune", "version": 0})
            assert resp.status_code == 200 and resp.json()["version"] == 1

    async def test_without_a_version_the_last_write_wins(self, client):
        url = f"/api/jobs/{(await client.post('/api/jobs', json=JOB)).json()['id']}"
        for n, place in enumerate(("Pune", "Delhi"), 1):
            resp = await client.put(url, json={"location": place})
            assert resp.json()["location"] == place and resp.json()["version"] == n


class TestOneInvite:
    async def test_only_one_of_two_at_once(self, client, mock_db):
        await _index(mock_db, "one_pending_invite_per_email")
        real = type(mock_db.invites).find_one
        org_id = (await client.get("/api/org")).json()["id"]

        # The other request saves its invite just after this one looked for an earlier one
        async def earlier_then_other(self, query, *args, **kwargs):
            found = await real(self, query, *args, **kwargs)
            if query.get("status") == "pending" and query.get("org_id") == org_id:
                await mock_db.invites.insert_one({"org_id": org_id, "email": "a@example.com", "status": "pending", "token": "other"})
            return found

        with patch.object(type(mock_db.invites), "find_one", new=earlier_then_other), \
                patch("app.routes.org_routes.send_invite_email", new=AsyncMock(return_value=None)) as mail:
            resp = await client.post("/api/org/invites", json={"email": "a@example.com"})
        assert resp.status_code == 409
        mail.assert_not_called()
        assert [i["token"] async for i in mock_db.invites.find({"status": "pending"})] == ["other"]

    async def test_inviting_again_replaces_the_earlier_one(self, client, mock_db):
        await _index(mock_db, "one_pending_invite_per_email")
        links = [(await client.post("/api/org/invites", json={"email": "a@example.com"})).json()["join_url"] for _ in range(2)]
        pending = [i async for i in mock_db.invites.find({"status": "pending"})]
        assert len(pending) == 1 and hash_secret(links[1].rsplit("/", 1)[1]) == pending[0]["token"] and links[0] != links[1]

    async def test_an_invite_whose_email_is_being_sent_is_not_replaced(self, client, mock_db):
        await _index(mock_db, "one_pending_invite_per_email")
        sending, answered = asyncio.Event(), asyncio.Event()

        async def slow_mail(*_, **__):
            sending.set()
            await answered.wait()

        with patch("app.routes.org_routes.send_invite_email", new=slow_mail):
            first = asyncio.create_task(client.post("/api/org/invites", json={"email": "a@example.com"}))
            await sending.wait()
            assert (await client.post("/api/org/invites", json={"email": "a@example.com"})).status_code == 409
            answered.set()
            link = (await first).json()["join_url"]
        pending = await mock_db.invites.find_one({"status": "pending"})
        assert hash_secret(link.rsplit("/", 1)[1]) == pending["token"] and pending["email_sent"] and "sending_since" not in pending

    async def test_an_invite_left_sending_by_a_stopped_server_can_be_replaced(self, client, mock_db):
        org_id = (await client.get("/api/org")).json()["id"]
        await mock_db.invites.insert_one({"org_id": org_id, "email": "a@example.com", "status": "pending", "token": "old",
                                          "sending_since": datetime.utcnow() - timedelta(minutes=3)})
        assert (await client.post("/api/org/invites", json={"email": "a@example.com"})).status_code == 200
        assert (await mock_db.invites.find_one({"token": "old"}))["status"] == "revoked"

    async def test_startup_keeps_the_newest_of_old_repeats(self, mock_db):
        from app import database
        now = datetime(2026, 12, 1)
        for n in range(3):
            await mock_db.invites.insert_one({"org_id": "o", "email": "a@example.com", "status": "pending", "token": str(n),
                                              "created_at": now + timedelta(days=n)})
        await mock_db.invites.insert_one({"org_id": "o2", "email": "a@example.com", "status": "pending", "token": "x", "created_at": now})
        with patch.object(database, "db", mock_db):
            await database._revoke_repeated_invites()
        assert {i["token"] async for i in mock_db.invites.find({"status": "pending"})} == {"2", "x"}


class TestOneAiRun:
    @pytest.fixture()
    async def url(self, mock_db, owned_job_id, monkeypatch):
        monkeypatch.setattr("app.routes.interview_questions_routes.WAIT_STEP_SECONDS", 0.01)
        await mock_db.applications.insert_one({"job_id": owned_job_id, "candidate_id": "c1"})
        await mock_db.candidates.insert_one({"candidate_id": "c1", "parsed": {"skills": ["Python"]}})
        return f"/api/jobs/{owned_job_id}/candidates/c1/interview-questions"

    @staticmethod
    def _ai(answer, seconds=0.2):
        calls = []

        async def generate(**_):
            calls.append(1)
            await asyncio.sleep(seconds)
            return [{**q, "n": len(calls)} for q in answer] if answer else None

        return patch("app.routes.interview_questions_routes.generate_interview_questions", new=generate), calls

    async def _charged(self, mock_db):
        return ((await mock_db.usage_quotas.find_one({"kind": "ai_call"})) or {}).get("count", 0)

    async def test_five_at_once_cost_one_call_and_all_get_the_answer(self, client, mock_db, url):
        ai, calls = self._ai([{"question": "Why?"}])
        with ai:
            answers = await asyncio.gather(*(client.get(url) for _ in range(5)))
            assert [a.status_code for a in answers] == [200] * 5
            assert all(a.json()["questions"] == [{"question": "Why?", "n": 1}] for a in answers)
            assert len(calls) == 1 and await self._charged(mock_db) == 1
            # Asked for again on purpose: a new run
            assert (await client.get(url + "?regenerate=true")).json()["questions"][0]["n"] == 2
        assert "interview_questions_run_at" not in await mock_db.applications.find_one({"candidate_id": "c1"})

    async def test_a_new_run_with_the_same_questions_is_a_success(self, client, mock_db, url):
        same = [{"question": "Why?"}]

        async def generate(**_):
            await asyncio.sleep(0.2)
            return same

        with patch("app.routes.interview_questions_routes.generate_interview_questions", new=generate):
            await client.get(url)
            answers = await asyncio.gather(*(client.get(url + "?regenerate=true") for _ in range(3)))
        assert [a.status_code for a in answers] == [200] * 3 and all(a.json()["questions"] == same for a in answers)
        assert await self._charged(mock_db) == 2

    async def test_a_failed_run_frees_the_next_one(self, client, mock_db, url):
        ai, calls = self._ai(None)
        with ai:
            assert [a.status_code for a in await asyncio.gather(client.get(url), client.get(url))] == [503, 503]
        assert len(calls) == 1 and await self._charged(mock_db) == 0
        ai, _ = self._ai([{"question": "Why?"}])
        with ai:
            assert (await client.get(url)).status_code == 200

    async def test_a_run_whose_server_died_does_not_block(self, client, mock_db, url):
        await mock_db.applications.update_one({}, {"$set": {"interview_questions_run_at": datetime.utcnow() - timedelta(minutes=5)}})
        ai, _ = self._ai([{"question": "Why?"}])
        with ai:
            assert (await client.get(url)).status_code == 200
