"""Real-MongoDB integration and concurrency tests (Phase 5).

Skipped automatically unless REAL_MONGO_URL is set to a local loopback MongoDB instance,
so default pytest and CI runs without Mongo stay fast and isolated.

Run locally:
    REAL_MONGO_URL=mongodb://127.0.0.1:27017 pytest tests/test_mongo_reliability.py -v
"""
import asyncio
import os
from contextlib import ExitStack
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse

import pytest
from fastapi import HTTPException
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import DuplicateKeyError

from app import database
from app.services import quota, task_queue as tq_mod, upload_store
from tests.conftest import DB_TARGETS

REAL_MONGO_URL = os.getenv("REAL_MONGO_URL", "").strip()
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

pytestmark = pytest.mark.skipif(
    not REAL_MONGO_URL,
    reason="Set REAL_MONGO_URL=mongodb://127.0.0.1:27017 to run real-MongoDB reliability tests",
)


def _assert_loopback(url: str):
    parsed = urlparse(url)
    if parsed.hostname not in LOCAL_HOSTS:
        raise RuntimeError(
            f"Refusing to run destructive reliability tests against non-local MongoDB host {parsed.hostname!r}"
        )


@pytest.fixture()
async def real_db():
    _assert_loopback(REAL_MONGO_URL)
    db_name = f"resumeai_qa_phase5_{os.getpid()}_{id(asyncio.get_running_loop())}"
    client = AsyncIOMotorClient(REAL_MONGO_URL, serverSelectionTimeoutMS=2000)
    db = client[db_name]
    try:
        await client.admin.command("ping")
        with ExitStack() as stack:
            for target in DB_TARGETS:
                try:
                    stack.enter_context(patch(target, db))
                except (AttributeError, ModuleNotFoundError):
                    pass
            await database.ensure_indexes()
            yield db
    finally:
        await client.drop_database(db_name)
        client.close()


async def test_ensure_indexes_creates_all_unique_partial_and_ttl_indexes(real_db):
    # Verify every declared index in database._INDEXES exists on the real database
    for collection, keys, options in database._INDEXES:
        info = await real_db[collection].index_information()
        if options.get("name"):
            assert options["name"] in info, f"Missing named index {options['name']} on {collection}"
        else:
            key_list = list(keys)
            matched = any(list(meta["key"]) == key_list for meta in info.values())
            assert matched, f"Missing index {key_list} on {collection}"

    # Verify TTL indexes enforce expireAfterSeconds == 0
    for coll in ("upload_files", "usage_quotas", "rate_limits", "oauth_states", "invite_email_locks"):
        info = await real_db[coll].index_information()
        assert any(meta.get("expireAfterSeconds") == 0 for meta in info.values()), f"Missing TTL index on {coll}"


async def test_unique_and_partial_indexes_reject_duplicates(real_db):
    # applications (job_id, candidate_id) unique
    await real_db.applications.insert_one({"job_id": "j1", "candidate_id": "c1"})
    with pytest.raises(DuplicateKeyError):
        await real_db.applications.insert_one({"job_id": "j1", "candidate_id": "c1"})

    # verification_data partial unique (candidateId, resumeVersion)
    await real_db.verification_data.insert_one({"candidateId": "c1", "resumeVersion": "v1"})
    await real_db.verification_data.insert_one({"candidateId": "c1", "resumeVersion": "v2"})
    with pytest.raises(DuplicateKeyError):
        await real_db.verification_data.insert_one({"candidateId": "c1", "resumeVersion": "v1"})

    # jobs partial unique one_sample_job_per_org
    await real_db.jobs.insert_one({"org_id": "org-1", "is_sample": True})
    await real_db.jobs.insert_one({"org_id": "org-1", "is_sample": False})
    await real_db.jobs.insert_one({"org_id": "org-1"})
    with pytest.raises(DuplicateKeyError):
        await real_db.jobs.insert_one({"org_id": "org-1", "is_sample": True})

    # orgs partial unique one_personal_org_per_user
    await real_db.orgs.insert_one({"personal_owner_uid": "u1"})
    with pytest.raises(DuplicateKeyError):
        await real_db.orgs.insert_one({"personal_owner_uid": "u1"})


async def test_concurrent_workers_claim_each_task_exactly_once(real_db):
    now = datetime.utcnow()
    await real_db.tasks.insert_many([
        {
            "task_id": f"task-{i}",
            "job_id": "job-1",
            "org_id": f"org-{i % 3}",
            "status": "queued",
            "attempts": 0,
            "created_at": now + timedelta(milliseconds=i),
        }
        for i in range(20)
    ])

    workers = [tq_mod.TaskQueue() for _ in range(4)]
    claimed_ids = []

    async def drain(worker):
        while True:
            t = await worker._claim()
            if t is None:
                break
            claimed_ids.append(t["task_id"])

    await asyncio.gather(*[drain(w) for w in workers])
    assert len(claimed_ids) == 20
    assert len(set(claimed_ids)) == 20
    assert await real_db.tasks.count_documents({"status": "processing", "attempts": 1}) == 20


async def test_fair_claiming_serves_idle_workspace_before_busy_workspace(real_db):
    now = datetime.utcnow()
    # org-a already has 1 running task and 2 queued older tasks; org-b has 0 running and 1 newer task
    await real_db.tasks.insert_many([
        {"task_id": "a-running", "org_id": "org-a", "status": "processing", "attempts": 1, "created_at": now - timedelta(seconds=10)},
        {"task_id": "a-queued", "org_id": "org-a", "status": "queued", "attempts": 0, "created_at": now - timedelta(seconds=5)},
        {"task_id": "b-queued", "org_id": "org-b", "status": "queued", "attempts": 0, "created_at": now},
    ])

    worker = tq_mod.TaskQueue()
    first = await worker._claim()
    second = await worker._claim()
    assert first["task_id"] == "b-queued"
    assert second["task_id"] == "a-queued"


async def test_claim_id_fencing_blocks_stale_worker_overwrite(real_db):
    await real_db.tasks.insert_one({
        "task_id": "t-fence",
        "status": "processing",
        "worker_id": "worker-new",
        "claim_id": "claim-new",
        "attempts": 2,
    })

    token = tq_mod._current_claim.set(("t-fence", {"worker_id": "worker-old", "claim_id": "claim-old"}, datetime.utcnow()))
    try:
        assert await tq_mod.claim_taken("t-fence") is True
        res = await real_db.tasks.update_one(
            tq_mod.claimed("t-fence"),
            {"$set": {"status": "failed", "error": "stale worker"}},
        )
        assert res.modified_count == 0
    finally:
        tq_mod._current_claim.reset(token)

    doc = await real_db.tasks.find_one({"task_id": "t-fence"})
    assert doc["status"] == "processing"
    assert doc["claim_id"] == "claim-new"


async def test_stale_recovery_requeues_or_fails_and_clears_snapshot(real_db):
    old = datetime.utcnow() - timedelta(seconds=tq_mod.TASK_STALE_SECONDS + 30)
    await real_db.tasks.insert_many([
        {"task_id": "t-requeue", "status": "processing", "worker_id": "dead-1", "heartbeat_at": old, "attempts": 1},
        {"task_id": "t-exhaust", "status": "processing", "worker_id": "dead-2", "heartbeat_at": old,
         "attempts": tq_mod.TASK_MAX_ATTEMPTS, "resume_snapshot": {"text": "pii"}},
    ])

    await tq_mod.recover_stale_tasks()

    requeued = await real_db.tasks.find_one({"task_id": "t-requeue"})
    assert requeued["status"] == "queued"
    assert "worker_id" not in requeued

    exhausted = await real_db.tasks.find_one({"task_id": "t-exhaust"})
    assert exhausted["status"] == "failed"
    assert "resume_snapshot" not in exhausted


async def test_concurrent_quota_enforcement_on_real_mongodb(real_db, monkeypatch):
    limit = 7
    monkeypatch.setenv("QUOTA_AI_CALLS_PER_DAY", str(limit))
    user = SimpleNamespace(uid="u1", org_id=None, email_verified=True)

    async def attempt():
        try:
            await quota.use_quota("org-real-qta", "ai_call", 1, user=user)
            return True
        except HTTPException as exc:
            assert exc.status_code == 429
            return False

    results = await asyncio.gather(*[attempt() for _ in range(30)])
    assert sum(results) == limit
    assert (await quota.usage_today("org-real-qta"))["ai_call"]["used"] == limit


async def test_upload_store_lifecycle_and_temp_cleanup(real_db, tmp_path):
    payload = b"%PDF-1.4\n%synthetic-real-mongo-test\n"
    await upload_store.save("cand-1_resume.pdf", payload)

    temp_path = None
    with pytest.raises(RuntimeError, match="boom"):
        async with upload_store.local_copy("cand-1_resume.pdf", str(tmp_path)) as path:
            temp_path = path
            assert open(path, "rb").read() == payload
            raise RuntimeError("boom")

    assert temp_path is not None and not os.path.exists(temp_path)
    await upload_store.delete("cand-1_resume.pdf", str(tmp_path))
    assert await real_db.upload_files.count_documents({"_id": "cand-1_resume.pdf"}) == 0
