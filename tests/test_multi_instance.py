"""Several backend instances sharing one database: uploads, rate limits, provider keys, task claims."""
import asyncio
import os
import tempfile
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from pymongo.errors import ServerSelectionTimeoutError

from app.services import upload_store
from app.services import resume_pipeline

PDF = b"%PDF-1.4 fictional resume"


# ── Uploaded files ───────────────────────────────────────────────────────
class TestUploadStore:
    @pytest.fixture
    def hosts(self, tmp_path, monkeypatch):
        """Separate disks for two instances, and a temp dir we can inspect for leftovers."""
        a, b, tmp = tmp_path / "host_a", tmp_path / "host_b", tmp_path / "tmp"
        for d in (a, b, tmp):
            d.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(tmp))
        return a, b, tmp

    @staticmethod
    def _files(*dirs):
        return [p for d in dirs for p in d.rglob("*")]

    async def test_upload_is_kept_only_in_the_database(self, mock_db, hosts):
        a, b, tmp = hosts
        await upload_store.save("t1_cv.pdf", PDF)
        assert (await mock_db.upload_files.find_one({"_id": "t1_cv.pdf"}))["expires_at"] > datetime.utcnow()
        async with upload_store.local_copy("t1_cv.pdf", str(b)) as path:  # another instance, empty disk
            assert open(path, "rb").read() == PDF
        assert self._files(a, b, tmp) == []

    async def test_temporary_copy_is_removed_when_the_block_raises(self, mock_db, hosts):
        a, b, tmp = hosts
        await upload_store.save("t1_cv.pdf", PDF)
        with pytest.raises(RuntimeError):
            async with upload_store.local_copy("t1_cv.pdf", str(b)) as path:
                assert os.path.exists(path)
                raise RuntimeError("parser crashed")
        assert self._files(tmp) == []
        assert await mock_db.upload_files.count_documents({}) == 1  # kept for the retry

    async def test_file_saved_on_disk_before_the_change_is_still_found(self, mock_db, tmp_path):
        (tmp_path / "old.pdf").write_bytes(PDF)
        async with upload_store.local_copy("old.pdf", str(tmp_path)) as path:
            assert path == os.path.join(str(tmp_path), "old.pdf")
        await upload_store.delete("old.pdf", str(tmp_path))
        assert not (tmp_path / "old.pdf").exists()

    async def test_missing_everywhere(self, mock_db, tmp_path):
        with pytest.raises(upload_store.UploadMissing):
            async with upload_store.local_copy("gone.pdf", str(tmp_path)):
                pass

    async def test_delete_is_idempotent(self, mock_db, tmp_path):
        await upload_store.save("t1_cv.pdf", PDF)
        await upload_store.delete("t1_cv.pdf", str(tmp_path))
        await upload_store.delete("t1_cv.pdf", str(tmp_path))  # twice is fine
        assert await mock_db.upload_files.count_documents({}) == 0

    async def test_upload_route_stores_files_in_the_database(self, client, mock_db, owned_job_id, hosts):
        from app.routes import resume
        from app.services import resume_pipeline
        a, b, tmp = hosts
        files = [("files", (f"r{i}.pdf", PDF, "application/pdf")) for i in range(2)]
        with patch.object(resume_pipeline, "RESUMES_DIR", str(a)):
            saved = (await client.post(f"/api/v1/jobs/{owned_job_id}/upload", files=files)).json()["saved"]
        stored = {d["_id"] async for d in mock_db.upload_files.find()}
        assert stored == {s["stored_as"] for s in saved}
        assert self._files(a, tmp) == []  # nothing on the upload host's disk
        # Tasks carry the workspace, so the queue can share workers fairly
        assert all([t.get("org_id") async for t in mock_db.tasks.find()] or [None])

    async def test_task_runs_on_an_instance_without_the_file_on_disk(self, mock_db, hosts, owned_job_id):
        from app.routes import resume
        a, b, tmp = hosts
        await mock_db.upload_files.insert_one({"_id": "t1_cv.pdf", "data": PDF})
        seen = {}

        async def prepare(task, path):
            seen["content"] = open(path, "rb").read()
            return {"kind": "cover_letter"}
        with patch.object(resume_pipeline, "RESUMES_DIR", str(b)), \
                patch.object(resume.cover_letter_service, "prepare_upload", prepare), \
                patch.object(resume.cover_letter_service, "after_resume", AsyncMock()):
            await resume_pipeline.process_resume_task({"job_id": owned_job_id, "filename": "t1_cv.pdf", "task_id": "t1"})
        assert seen["content"] == PDF
        # A cover letter keeps its text on the task; the file is gone from the database and every disk
        assert await mock_db.upload_files.count_documents({}) == 0 and self._files(a, b, tmp) == []

    @pytest.mark.parametrize("outcome", ["success", "parse_failure", "exception"])
    async def test_upload_process_erase_leaves_no_copy_on_any_host(self, client, mock_db, owned_job_id, hosts,
                                                                   outcome):
        """Upload on host A, process on host B, delete the job: no file is left anywhere."""
        from app.routes import resume
        a, b, tmp = hosts
        content = b"" if outcome == "parse_failure" else b"Jane Example, Python developer"
        with patch.object(resume_pipeline, "RESUMES_DIR", str(a)):
            saved = (await client.post(f"/api/v1/jobs/{owned_job_id}/upload",
                                       files=[("files", ("cv.txt", content or b" ", "text/plain"))])).json()["saved"]
        name = saved[0]["stored_as"]
        if outcome == "parse_failure":  # an empty file: text extraction fails and the task is marked failed
            await mock_db.upload_files.update_one({"_id": name}, {"$set": {"data": b""}})
        task = await mock_db.tasks.find_one({"filename": name})
        seen = {}

        async def parse_ok(*args, path=None, **kw):
            seen["path"] = path
            assert os.path.exists(path)
            if outcome == "exception":
                raise RuntimeError("worker crashed mid-task")
            await resume_pipeline.remove_stored_file(args[0])

        prepare = AsyncMock(return_value={"kind": "resume", "resume_text": None, "letter_text": None})
        with patch.object(resume_pipeline, "RESUMES_DIR", str(b)), \
                patch.object(resume.cover_letter_service, "prepare_upload", prepare), \
                patch.object(resume.cover_letter_service, "after_resume", AsyncMock()), \
                patch.object(resume_pipeline, "_run_unified_verification", AsyncMock()):
            if outcome == "parse_failure":
                await resume_pipeline.process_resume_task(task)
                assert (await mock_db.tasks.find_one({"task_id": task["task_id"]}))["status"] == "failed"
            else:
                with patch.object(resume_pipeline, "_parse_and_verify", parse_ok):
                    if outcome == "exception":
                        with pytest.raises(RuntimeError):
                            await resume_pipeline.process_resume_task(task)
                    else:
                        await resume_pipeline.process_resume_task(task)
                assert seen["path"].startswith(str(tmp))
        assert self._files(a, b, tmp) == []
        assert (await client.delete(f"/api/jobs/{owned_job_id}")).status_code == 200
        assert await mock_db.upload_files.count_documents({}) == 0
        assert self._files(a, b, tmp) == []

    async def test_task_whose_file_was_lost_fails_clearly(self, mock_db, owned_job_id):
        from app.routes import resume
        await mock_db.tasks.insert_one({"task_id": "t1", "job_id": owned_job_id, "status": "processing"})
        prepare = AsyncMock()
        with patch.object(resume.cover_letter_service, "prepare_upload", prepare):
            await resume_pipeline.process_resume_task({"job_id": owned_job_id, "filename": "t1_cv.pdf", "task_id": "t1"})
        task = await mock_db.tasks.find_one({"task_id": "t1"})
        assert task["status"] == "failed" and "Re-upload" in task["error"]
        prepare.assert_not_called()

    async def test_deleting_the_job_removes_stored_files(self, client, mock_db, owned_job_id):
        await upload_store.save("t1_cv.pdf", PDF)
        await mock_db.tasks.insert_one({"task_id": "t1", "job_id": owned_job_id, "status": "queued", "filename": "t1_cv.pdf"})
        assert (await client.delete(f"/api/jobs/{owned_job_id}")).status_code == 200
        assert await mock_db.upload_files.count_documents({}) == 0


# ── Rate limits ──────────────────────────────────────────────────────────
class TestSharedRateLimit:
    async def test_count_is_shared_through_the_database(self, mock_db, monkeypatch):
        # The count lives in the database, not the process: whichever instance takes the
        # next request sees the earlier ones
        from app.services import quota
        monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "2")
        await quota.rate_limit("u", "ai")
        await quota.rate_limit("u", "ai")
        with pytest.raises(HTTPException) as e:
            await quota.rate_limit("u", "ai")
        assert e.value.status_code == 429
        doc = await mock_db.rate_limits.find_one()
        assert doc["count"] == 3 and doc["expires_at"] > datetime.utcnow()
        await quota.rate_limit("u", "upload")  # buckets are separate

    async def test_database_error_fails_open_for_signed_in_routes_and_closed_for_public(self, mock_db):
        from app.services import quota
        down = MagicMock()
        down.rate_limits.find_one_and_update = AsyncMock(side_effect=ServerSelectionTimeoutError("down"))
        with patch.object(quota, "db", down):
            await quota.rate_limit("u", "ai")
            with pytest.raises(HTTPException) as e:
                await quota.rate_limit("ip:1.2.3.4", "public_schedule", fail_open=False)
        assert e.value.status_code == 503


# ── Provider keys ────────────────────────────────────────────────────────
class TestProviderKeysFresh:
    async def test_removed_key_stops_working_at_once(self, mock_db, monkeypatch):
        # Removed on one instance, never used again by another (no per-process cache)
        from cryptography.fernet import Fernet
        from app.services import provider_keys
        monkeypatch.setenv("PROVIDER_KEYS_SECRET", Fernet.generate_key().decode())
        await mock_db.provider_keys.insert_one({"org_id": "o1", "provider": "groq",
                                                "ciphertext": provider_keys.encrypt("gsk_workspace", "o1")})
        assert (await provider_keys.load("o1"))["groq"] == "gsk_workspace"
        await mock_db.provider_keys.delete_one({"org_id": "o1"})
        assert await provider_keys.load("o1") == {}


# ── Task queue across instances ──────────────────────────────────────────
class TestTaskQueueInstances:
    async def test_concurrent_claims_never_share_a_task(self, mock_db):
        from app.services.task_queue import TaskQueue
        await mock_db.tasks.insert_many([{"task_id": f"t{i}", "status": "queued", "attempts": 0,
                                          "created_at": datetime.utcnow()} for i in range(3)])
        a, b = TaskQueue(), TaskQueue()
        claims = await asyncio.gather(*[q._claim() for q in (a, b, a, b, a, b)])
        got = [c["task_id"] for c in claims if c]
        assert sorted(got) == ["t0", "t1", "t2"]  # each once, the rest found nothing
        owners = {d["task_id"]: d["worker_id"] async for d in mock_db.tasks.find()}
        assert set(owners.values()) <= {a.worker_id, b.worker_id}

    async def test_shutdown_hands_its_tasks_back_without_using_an_attempt(self, mock_db):
        from app.services.task_queue import TaskQueue
        q, other = TaskQueue(), TaskQueue()
        q._dispatcher = asyncio.create_task(asyncio.sleep(3600))  # as if started
        await mock_db.tasks.insert_many([
            {"task_id": "mine", "status": "verifying", "worker_id": q.worker_id, "attempts": 1},
            {"task_id": "theirs", "status": "processing", "worker_id": other.worker_id, "attempts": 1},
            {"task_id": "done", "status": "done", "worker_id": q.worker_id, "attempts": 1},
        ])
        await q.stop()
        tasks = {d["task_id"]: d async for d in mock_db.tasks.find()}
        assert tasks["mine"]["status"] == "queued" and tasks["mine"]["attempts"] == 0 and "worker_id" not in tasks["mine"]
        assert tasks["theirs"]["status"] == "processing" and tasks["done"]["status"] == "done"

    async def test_crash_does_not_fail_a_task_another_instance_took_over(self, mock_db):
        from app.services.task_queue import TaskQueue
        q = TaskQueue()
        q._slots = asyncio.Semaphore(1)
        await q._slots.acquire()

        async def boom(task):
            # meanwhile this instance was presumed dead and the task re-claimed elsewhere
            await mock_db.tasks.update_one({"task_id": "t1"}, {"$set": {"worker_id": "other"}})
            raise RuntimeError("x")
        q._handler = boom
        await mock_db.tasks.insert_one({"task_id": "t1", "status": "processing", "worker_id": q.worker_id})
        await q._run({"task_id": "t1"})
        assert (await mock_db.tasks.find_one({"task_id": "t1"}))["status"] == "processing"
