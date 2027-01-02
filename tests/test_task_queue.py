"""
Tests for the MongoDB-backed resume processing queue (app/services/task_queue.py).
"""
import asyncio
import threading
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from app.services import task_queue as tq


async def _insert_task(db, task_id, status="queued", created_at=None, **fields):
    await db.tasks.insert_one({
        "task_id": task_id, "job_id": "job-1", "filename": f"{task_id}.pdf",
        "status": status, "attempts": 0, "created_at": created_at or datetime.utcnow(), **fields,
    })


async def _wait_until(predicate, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.02)
    return False


class TestThreadPool:
    @pytest.mark.parametrize("workers, at_once", [(0, 32), (16, 64)])
    async def test_blocking_calls_do_not_queue_on_a_small_server(self, mock_db, workers, at_once):
        """Every resume waits on Gemini in a thread: the pool must not shrink to CPU cores + 4."""
        together = threading.Barrier(at_once + 1)  # opens only when all the calls run at the same time
        queue = tq.TaskQueue()
        with patch("os.process_cpu_count", return_value=2, create=True), patch("os.cpu_count", return_value=2):
            queue.start(AsyncMock(), concurrency=workers)
            try:
                calls = [asyncio.create_task(asyncio.to_thread(together.wait, 10)) for _ in range(at_once)]
                assert await _wait_until(lambda: _true(together.n_waiting == at_once))
                together.wait(10)
                await asyncio.gather(*calls)
            finally:
                together.abort()
                await queue.stop()


async def _true(value):
    return value


class TestTaskQueue:
    async def test_processes_tasks_concurrently(self, mock_db):
        for i in range(20):
            await _insert_task(mock_db, f"t{i}")

        running = 0
        peak = 0

        async def handler(task):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.05)
            running -= 1
            await mock_db.tasks.update_one({"task_id": task["task_id"]}, {"$set": {"status": "done"}})

        queue = tq.TaskQueue()
        queue.start(handler, concurrency=5)
        try:
            assert await _wait_until(lambda: _count(mock_db, "done", 20))
        finally:
            await queue.stop()
        assert peak == 5  # ran in parallel, but never above the limit

    async def test_each_task_claimed_once_across_workers(self, mock_db):
        for i in range(30):
            await _insert_task(mock_db, f"t{i}")
        seen = []

        async def handler(task):
            seen.append(task["task_id"])
            await asyncio.sleep(0.01)
            await mock_db.tasks.update_one({"task_id": task["task_id"]}, {"$set": {"status": "done"}})

        queues = [tq.TaskQueue() for _ in range(3)]  # e.g. three backend processes
        for q in queues:
            q.start(handler, concurrency=4)
        try:
            assert await _wait_until(lambda: _count(mock_db, "done", 30))
        finally:
            for q in queues:
                await q.stop()
        assert sorted(seen) == sorted(f"t{i}" for i in range(30))

    async def test_claim_marks_task_processing(self, mock_db):
        await _insert_task(mock_db, "t1")
        queue = tq.TaskQueue()
        task = await queue._claim()
        assert task["status"] == "processing"
        assert task["attempts"] == 1
        assert task["worker_id"] == queue.worker_id
        assert await queue._claim() is None

    async def test_handler_crash_marks_task_failed(self, mock_db):
        await _insert_task(mock_db, "boom")

        async def handler(task):
            raise RuntimeError("kaboom")

        queue = tq.TaskQueue()
        queue.start(handler, concurrency=1)
        try:
            assert await _wait_until(lambda: _count(mock_db, "failed", 1))
        finally:
            await queue.stop()
        task = await mock_db.tasks.find_one({"task_id": "boom"})
        # The tasks API returns this field: plain words, never the exception
        assert task["error"].startswith("Processing failed") and "RuntimeError" not in task["error"] and "kaboom" not in task["error"]

    async def test_notify_wakes_idle_dispatcher(self, mock_db):
        handled = asyncio.Event()

        async def handler(task):
            handled.set()

        with patch.object(tq, "TASK_POLL_SECONDS", 30):
            queue = tq.TaskQueue()
            queue.start(handler, concurrency=1)
            try:
                await asyncio.sleep(0.05)  # dispatcher is now idle-waiting
                await _insert_task(mock_db, "late")
                queue.notify()
                await asyncio.wait_for(handled.wait(), timeout=2)
            finally:
                await queue.stop()


class TestClaimFailures:
    """Issue #10: a failed claim must hand its worker slot back."""

    @staticmethod
    def _flaky_claim(queue, failures):
        real_claim = queue._claim
        calls = {"n": 0}

        async def claim():
            calls["n"] += 1
            if calls["n"] <= failures:
                raise RuntimeError("database briefly unreachable")
            return await real_claim()

        queue._claim = claim
        return calls

    @staticmethod
    async def _done_handler(mock_db, task):
        await mock_db.tasks.update_one({"task_id": task["task_id"]}, {"$set": {"status": "done"}})

    async def test_processing_resumes_after_a_failed_claim(self, mock_db):
        await _insert_task(mock_db, "t1")
        queue = tq.TaskQueue()
        with patch.object(tq, "TASK_POLL_SECONDS", 0.01):
            queue.start(lambda task: self._done_handler(mock_db, task), concurrency=1)
            calls = self._flaky_claim(queue, failures=1)
            try:
                assert await _wait_until(lambda: _count(mock_db, "done", 1))
            finally:
                await queue.stop()
        assert calls["n"] >= 2

    async def test_repeated_failures_keep_full_concurrency(self, mock_db):
        for i in range(8):
            await _insert_task(mock_db, f"t{i}")
        running = peak = 0

        async def handler(task):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.05)
            running -= 1
            await self._done_handler(mock_db, task)

        queue = tq.TaskQueue()
        with patch.object(tq, "TASK_POLL_SECONDS", 0.01):
            queue.start(handler, concurrency=2)
            self._flaky_claim(queue, failures=5)
            try:
                assert await _wait_until(lambda: _count(mock_db, "done", 8))
                assert await _wait_until(lambda: _async(queue._slots._value == 2))
            finally:
                await queue.stop()
        assert peak == 2

    async def test_idle_and_busy_paths_never_exceed_capacity(self, mock_db):
        queue = tq.TaskQueue()
        with patch.object(tq, "TASK_POLL_SECONDS", 0.01):
            queue.start(lambda task: self._done_handler(mock_db, task), concurrency=3)
            try:
                await asyncio.sleep(0.1)  # several empty claims
                for i in range(5):
                    await _insert_task(mock_db, f"t{i}")
                queue.notify()
                assert await _wait_until(lambda: _count(mock_db, "done", 5))
                await asyncio.sleep(0.05)
                assert queue._slots._value <= 3
                assert await _wait_until(lambda: _async(queue._slots._value == 3))
            finally:
                await queue.stop()

    async def test_stop_while_claiming_releases_the_slot(self, mock_db):
        claiming = asyncio.Event()

        async def hanging_claim():
            claiming.set()
            await asyncio.Event().wait()

        queue = tq.TaskQueue()
        queue.start(lambda task: None, concurrency=1)
        queue._claim = hanging_claim
        await asyncio.wait_for(claiming.wait(), timeout=2)
        await queue.stop()
        assert queue._slots._value == 1


async def _async(value):
    return value


class TestRecoverStaleTasks:
    async def test_dead_worker_task_is_requeued(self, mock_db):
        old = datetime.utcnow() - timedelta(seconds=tq.TASK_STALE_SECONDS + 60)
        await _insert_task(mock_db, "stale", status="verifying", attempts=1, heartbeat_at=old)
        await _insert_task(mock_db, "alive", status="verifying", attempts=1, heartbeat_at=datetime.utcnow())
        await tq.recover_stale_tasks()
        assert (await mock_db.tasks.find_one({"task_id": "stale"}))["status"] == "queued"
        assert (await mock_db.tasks.find_one({"task_id": "alive"}))["status"] == "verifying"

    async def test_task_failing_repeatedly_is_given_up(self, mock_db):
        old = datetime.utcnow() - timedelta(seconds=tq.TASK_STALE_SECONDS + 60)
        await _insert_task(mock_db, "cursed", status="processing",
                           attempts=tq.TASK_MAX_ATTEMPTS, heartbeat_at=old)
        await tq.recover_stale_tasks()
        task = await mock_db.tasks.find_one({"task_id": "cursed"})
        assert task["status"] == "failed"

    async def test_legacy_tasks_are_failed_not_rerun(self, mock_db):
        long_ago = datetime.utcnow() - timedelta(hours=30)
        await _insert_task(mock_db, "legacy", status="parsed", created_at=long_ago)  # no heartbeat
        await tq.recover_stale_tasks()
        assert (await mock_db.tasks.find_one({"task_id": "legacy"}))["status"] == "failed"

    async def test_long_queued_task_is_not_failed(self, mock_db):
        # Waiting in the queue isn't a failure: only claimed tasks that lost their worker are touched
        long_ago = datetime.utcnow() - timedelta(days=2)
        await _insert_task(mock_db, "waiting", status="queued", created_at=long_ago)
        await tq.recover_stale_tasks()
        assert (await mock_db.tasks.find_one({"task_id": "waiting"}))["status"] == "queued"


class TestFairClaiming:
    async def test_other_workspace_is_not_stuck_behind_a_large_batch(self, mock_db):
        start = datetime.utcnow() - timedelta(minutes=5)
        for i in range(200):
            await _insert_task(mock_db, f"a{i}", org_id="org-a", created_at=start + timedelta(milliseconds=i))
        await _insert_task(mock_db, "b0", org_id="org-b", created_at=start + timedelta(seconds=10))
        queue = tq.TaskQueue()
        claimed = [(await queue._claim())["task_id"] for _ in range(3)]
        assert claimed[0] == "a0"  # oldest overall
        assert "b0" in claimed[:2]  # org-b has nothing running, so it goes next

    async def test_workspaces_alternate_while_both_have_work(self, mock_db):
        start = datetime.utcnow() - timedelta(minutes=5)
        for i in range(10):
            await _insert_task(mock_db, f"a{i}", org_id="org-a", created_at=start + timedelta(milliseconds=i))
        for i in range(10):
            await _insert_task(mock_db, f"b{i}", org_id="org-b", created_at=start + timedelta(seconds=1, milliseconds=i))
        queue = tq.TaskQueue()
        claimed = [(await queue._claim())["task_id"] for _ in range(6)]
        assert claimed == ["a0", "b0", "a1", "b1", "a2", "b2"]

    async def test_tasks_without_org_still_run(self, mock_db):
        await _insert_task(mock_db, "old")  # queued before org_id was stored
        await _insert_task(mock_db, "new", org_id="org-a")
        queue = tq.TaskQueue()
        assert {(await queue._claim())["task_id"], (await queue._claim())["task_id"]} == {"old", "new"}
        assert await queue._claim() is None


async def _count(db, status, expected):
    return await db.tasks.count_documents({"status": status}) == expected


class TestBulkUploadEndToEnd:
    async def test_100_resumes_all_processed(self, client, mock_db, owned_job_id, sample_parsed_resume):
        """Upload 100 resumes through the API and let the real queue + handler process them
        (Gemini, embeddings and external verification are mocked)."""
        from unittest.mock import AsyncMock, MagicMock
        from app.services.resume_pipeline import process_resume_task

        # Two requests: one request takes at most MAX_FILES_PER_UPLOAD (50) files
        for start in (0, 50):
            files = [("files", (f"resume{i}.txt", f"Resume number {i}".encode(), "text/plain"))
                     for i in range(start, start + 50)]
            resp = await client.post(f"/api/v1/jobs/{owned_job_id}/upload", files=files)
            assert resp.status_code == 200

        parse_calls = 0

        async def fake_parse(text):
            nonlocal parse_calls
            parse_calls += 1
            await asyncio.sleep(0.01)
            parsed = {**sample_parsed_resume, "personal_info": dict(sample_parsed_resume["personal_info"])}
            # unique people, so deduplication doesn't merge them
            parsed["personal_info"]["phone_number"] = text
            parsed["personal_info"]["email"] = f"{text.replace(' ', '.')}@example.com"
            return parsed

        verification = MagicMock()
        verification.matchScore.overallCredibility = 70
        verification.to_mongo_dict.return_value = {"matchScore": {"overallCredibility": 70}}

        with patch("app.services.resume_pipeline.parse_resume", side_effect=fake_parse), \
             patch("app.services.embedding_service.generate_embedding", return_value=[0.0] * 384), \
             patch("app.services.resume_pipeline.unified_verification_service.run_unified_verification",
                   new=AsyncMock(return_value=verification)), \
             patch("app.services.resume_pipeline.run_unified_skill_scoring",
                   new=AsyncMock(return_value={"skill_scores": [], "jd_match_score": 5.0})):
            queue = tq.TaskQueue()
            queue.start(process_resume_task, concurrency=8)
            try:
                assert await _wait_until(lambda: _count(mock_db, "done", 100), timeout=20)
            finally:
                await queue.stop()

        assert parse_calls == 100
        assert await mock_db.candidates.count_documents({"owner_uid": "test-user"}) == 100
        resp = await client.get(f"/api/v1/jobs/{owned_job_id}/candidates")
        assert len(resp.json()["candidates"]) == 100
        progress = (await client.get(f"/api/v1/jobs/{owned_job_id}/tasks")).json()["counts"]
        assert progress["done"] == 100 and progress["queued"] == 0


class TestClaimFencing:
    async def test_stale_worker_writes_are_ignored_after_reclaim(self, mock_db):
        await _insert_task(mock_db, "t1")
        old, new = tq.TaskQueue(), tq.TaskQueue()
        first = await old._claim()
        await mock_db.tasks.update_one({"task_id": "t1"}, {"$set": {"status": "queued"}, "$unset": {"worker_id": ""}})
        second = await new._claim()
        assert first["claim_id"] != second["claim_id"]

        async def stale_handler(task):
            await mock_db.tasks.update_one(tq.claimed("t1"), {"$set": {"status": "done"}})
            assert await tq.claim_taken("t1")
            raise RuntimeError("late crash")
        old._handler, old._slots = stale_handler, asyncio.Semaphore(0)
        await old._run(first)
        doc = await mock_db.tasks.find_one({"task_id": "t1"})
        assert doc["status"] == "processing" and doc["claim_id"] == second["claim_id"] and "error" not in doc

    async def test_same_worker_reclaiming_does_not_match_its_old_claim(self, mock_db):
        await _insert_task(mock_db, "t1")
        queue = tq.TaskQueue()
        first = await queue._claim()
        await mock_db.tasks.update_one({"task_id": "t1"}, {"$set": {"status": "queued"}})
        assert await queue._claim()
        tq._current_claim.set(("t1", {"worker_id": queue.worker_id, "claim_id": first["claim_id"]}, first["started_at"]))
        assert await tq.claim_taken("t1")


class TestVerificationResultFencing:
    """An older run finishing last can't replace a newer run's verification result."""

    @staticmethod
    def _result(score):
        from app.models.verification_data_model import MatchScoreModel, VerificationDataModel
        return VerificationDataModel(candidateId="cand-1", matchScore=MatchScoreModel(overallCredibility=score))

    @staticmethod
    async def _stored(mock_db):
        return (await mock_db.verification_data.find_one({"candidateId": "cand-1"}))["matchScore"]["overallCredibility"]

    async def test_older_run_finishing_last_does_not_overwrite(self, mock_db):
        from app.services.unified_verification import unified_verification_service as svc
        # Two runs for one person (e.g. an upload and a Verify click), the upload claimed first
        await _insert_task(mock_db, "upload-1")
        old_queue, new_queue = tq.TaskQueue(), tq.TaskQueue()
        old = await old_queue._claim()
        await _insert_task(mock_db, "verify:cand-1")
        new = await new_queue._claim()
        await mock_db.tasks.update_one({"task_id": "verify:cand-1"},
                                       {"$set": {"started_at": old["started_at"] + timedelta(seconds=5)}})
        new = await mock_db.tasks.find_one({"task_id": "verify:cand-1"})

        tq._current_claim.set(("verify:cand-1", {"worker_id": new_queue.worker_id, "claim_id": new["claim_id"]},
                               new["started_at"]))
        await svc._persist_to_db(self._result(80))
        tq._current_claim.set(("upload-1", {"worker_id": old_queue.worker_id, "claim_id": old["claim_id"]},
                               old["started_at"]))
        await svc._persist_to_db(self._result(40))
        assert await self._stored(mock_db) == 80
        assert await mock_db.verification_data.count_documents({}) == 1

    async def test_run_whose_claim_was_taken_saves_nothing(self, mock_db):
        from app.services.unified_verification import unified_verification_service as svc
        await _insert_task(mock_db, "t1")
        old_queue = tq.TaskQueue()
        old = await old_queue._claim()
        await mock_db.tasks.update_one({"task_id": "t1"}, {"$set": {"status": "queued"}, "$unset": {"worker_id": ""}})
        assert await tq.TaskQueue()._claim()
        tq._current_claim.set(("t1", {"worker_id": old_queue.worker_id, "claim_id": old["claim_id"]}, old["started_at"]))
        await svc._persist_to_db(self._result(40))
        assert await mock_db.verification_data.count_documents({}) == 0

    async def test_newer_run_replaces_older_and_legacy_results(self, mock_db):
        from app.services.unified_verification import unified_verification_service as svc
        await mock_db.verification_data.insert_one({"candidateId": "cand-1", "matchScore": {"overallCredibility": 10}})
        await svc._persist_to_db(self._result(50))  # outside the queue: stamped now
        assert await self._stored(mock_db) == 50
        await svc._persist_to_db(self._result(60))
        assert await self._stored(mock_db) == 60

    async def test_fencing_is_per_resume_version(self, mock_db):
        """An older run can't replace a newer result for its resume version; another version is untouched."""
        from app.database import _INDEXES
        from app.models.verification_data_model import MatchScoreModel, VerificationDataModel
        from app.services.unified_verification import unified_verification_service as svc
        for collection, keys, options in _INDEXES:
            if collection == "verification_data":
                await mock_db[collection].create_index(keys, **options)
        await mock_db.verification_data.insert_one({"candidateId": "cand-1", "matchScore": {"overallCredibility": 10}})
        t = datetime.utcnow()

        async def save(version, score, started):
            # A queue run whose task is gone counts as still holding its claim (claim_taken)
            tq._current_claim.set((f"run-{version}-{score}", {"worker_id": "w", "claim_id": "c"}, started))
            await svc._persist_to_db(VerificationDataModel(candidateId="cand-1", resumeVersion=version,
                                                           matchScore=MatchScoreModel(overallCredibility=score)))
            tq._current_claim.set(None)

        async def stored(version):
            doc = await mock_db.verification_data.find_one(
                {"candidateId": "cand-1", "resumeVersion": version if version else {"$exists": False}})
            return doc["matchScore"]["overallCredibility"]

        await save("v1", 90, t + timedelta(seconds=10))
        await save("v1", 40, t)  # older run for v1, finishing last
        await save("v2", 40, t)  # the same older start, another version: its first result
        assert (await stored("v1"), await stored("v2"), await stored(None)) == (90, 40, 10)
        await save("v2", 70, t + timedelta(seconds=20))
        assert (await stored("v1"), await stored("v2"), await stored(None)) == (90, 70, 10)
        assert await mock_db.verification_data.count_documents({}) == 3

        # Anonymised results keep their version, so several versions can be anonymised
        from app.services.retention import anonymised_verification
        async for v in mock_db.verification_data.find({}):
            await mock_db.verification_data.replace_one({"_id": v["_id"]}, anonymised_verification(v, t))
        assert sorted(filter(None, [v.get("resumeVersion") async for v in mock_db.verification_data.find({})])) == ["v1", "v2"]

    async def test_newer_first_result_landing_before_the_fallback_is_kept(self, mock_db, monkeypatch):
        from app.database import _INDEXES
        from app.services.unified_verification import unified_verification_service as svc
        for collection, keys, options in _INDEXES:
            if collection == "verification_data":
                await mock_db[collection].create_index(keys, **options)
        await _insert_task(mock_db, "t1")
        old_queue = tq.TaskQueue()
        old = await old_queue._claim()
        tq._current_claim.set(("t1", {"worker_id": old_queue.worker_id, "claim_id": old["claim_id"]}, old["started_at"]))

        collection_type = type(mock_db.verification_data)
        real_find = collection_type.find_one

        async def newer_lands_meanwhile(self, *args, **kwargs):
            result = await real_find(self, *args, **kwargs)
            if self.name == "verification_data" and result is None:
                await self.insert_one({"candidateId": "cand-1", "matchScore": {"overallCredibility": 90},
                                       "runStartedAt": old["started_at"] + timedelta(seconds=5)})
            return result
        monkeypatch.setattr(collection_type, "find_one", newer_lands_meanwhile)
        await svc._persist_to_db(self._result(40))
        monkeypatch.setattr(collection_type, "find_one", real_find)
        assert await self._stored(mock_db) == 90
        assert await mock_db.verification_data.count_documents({}) == 1
