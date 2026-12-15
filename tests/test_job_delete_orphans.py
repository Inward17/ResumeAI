"""Deleting a job purges candidates who are in no other job; the one-off script purges older orphans."""
import os

from scripts.purge_orphan_candidates import purge_orphans
from tests.conftest import create_owned_job
from tests.test_candidate_deletion import add_candidate, resumes_dir  # noqa: F401 (fixture)
from app.services import candidate_removal
from app.services import job_deletion


async def _org(client, mock_db):
    await client.get("/api/org")
    return (await mock_db.users.find_one({"uid": "test-user"}))["org_id"]


async def test_job_delete_purges_candidate_only_in_that_job(client, mock_db, resumes_dir):
    org_id = await _org(client, mock_db)
    job_a = await create_owned_job(mock_db, org_id=org_id)
    job_b = await create_owned_job(mock_db, org_id=org_id)
    await add_candidate(mock_db, job_a, "only-a", org_id=org_id, files_dir=resumes_dir)
    await add_candidate(mock_db, job_a, "shared", org_id=org_id, files_dir=resumes_dir)
    await add_candidate(mock_db, job_b, "shared", org_id=org_id, files_dir=resumes_dir)

    assert (await client.delete(f"/api/jobs/{job_a}")).status_code == 200

    assert await mock_db.candidates.count_documents({"candidate_id": "only-a"}) == 0
    assert await mock_db.verification_data.count_documents({"candidateId": "only-a"}) == 0
    assert await mock_db.candidates.count_documents({"candidate_id": "shared"}) == 1
    assert await mock_db.verification_data.count_documents({"candidateId": "shared"}) == 1
    assert sorted(os.listdir(resumes_dir)) == [f"{job_b}-shared_letter.pdf", "shared_cv.pdf"]
    event = await mock_db.audit_events.find_one({"action": "job.deleted"})
    assert event["details"]["candidates_purged"] == 1


async def test_job_delete_keeps_candidate_still_being_screened(client, mock_db):
    org_id = await _org(client, mock_db)
    job_a = await create_owned_job(mock_db, org_id=org_id)
    job_b = await create_owned_job(mock_db, org_id=org_id)
    await add_candidate(mock_db, job_a, "c1", org_id=org_id)
    await mock_db.tasks.insert_one({"task_id": "busy", "job_id": job_b, "resolved_candidate_id": "c1",
                                    "status": "processing"})
    assert (await client.delete(f"/api/jobs/{job_a}")).status_code == 200
    assert await mock_db.candidates.count_documents({"candidate_id": "c1"}) == 1


async def test_script_dry_run_lists_then_apply_purges(client, mock_db, resumes_dir):
    org_id = await _org(client, mock_db)
    job = await create_owned_job(mock_db, org_id=org_id)
    await add_candidate(mock_db, job, "kept", org_id=org_id)
    # Left behind by a job deleted before the fix: no application anywhere
    for cid, org in (("orphan", org_id), ("other-orphan", "other-org")):
        await mock_db.candidates.insert_one({"candidate_id": cid, "org_id": org, "filename": f"{cid}_cv.pdf"})
        await mock_db.verification_data.insert_one({"candidateId": cid})
    open(os.path.join(resumes_dir, "orphan_cv.pdf"), "wb").close()

    lines = []
    dry = await purge_orphans(mock_db, org_id=org_id, log=lines.append)
    assert dry["found"] == ["orphan"] and dry["purged"] == 0
    assert await mock_db.candidates.count_documents({}) == 3
    assert os.listdir(resumes_dir) == ["orphan_cv.pdf"]

    done = await purge_orphans(mock_db, org_id=org_id, apply=True, log=lines.append)
    assert done["purged"] == 1
    assert sorted([c["candidate_id"] async for c in mock_db.candidates.find({})]) == ["kept", "other-orphan"]
    assert await mock_db.verification_data.count_documents({"candidateId": "orphan"}) == 0
    assert os.listdir(resumes_dir) == []

    everywhere = await purge_orphans(mock_db, log=lines.append)
    assert everywhere["found"] == ["other-orphan"]


async def test_verify_run_finishing_after_job_delete_leaves_no_results(client, mock_db, owned_job_id):
    """A Verify run still waiting on a provider when its candidate's only job is deleted:
    the results it saves afterwards are removed, not left behind without a candidate."""
    from unittest.mock import AsyncMock, MagicMock, patch
    from app.routes import resume
    from app.services import resume_pipeline
    from tests.test_verification_reliability import _applied, _url

    await client.get("/api/org")
    await _applied(mock_db, owned_job_id)
    assert (await client.post(_url(owned_job_id) + "?full=true")).status_code == 202
    task = await mock_db.tasks.find_one({"task_id": "verify:cand-1"})

    model = MagicMock()
    model.to_mongo_dict.return_value = {"matchScore": {"overallCredibility": 70.0}}

    async def slow_provider(*args, **kwargs):
        # The job is deleted (and the candidate purged) while the checks run; the service then saves its result
        assert (await client.delete(f"/api/jobs/{owned_job_id}")).status_code == 200
        assert await mock_db.candidates.count_documents({"candidate_id": "cand-1"}) == 0
        await mock_db.verification_data.update_one({"candidateId": "cand-1"}, {"$set": {"matchScore": {}}}, upsert=True)
        return model

    with patch.object(resume_pipeline.unified_verification_service, "run_unified_verification", AsyncMock(side_effect=slow_provider)), \
         patch.object(resume_pipeline.provider_keys, "use_org", AsyncMock()):
        await resume_pipeline.process_verify_task(task)
    assert await mock_db.verification_data.count_documents({}) == 0
    assert await mock_db.candidates.count_documents({}) == 0


async def test_interrupted_job_delete_is_finished_by_a_retry(client, mock_db, resumes_dir):
    """The cleanup is recorded before the job goes: a retry after a failure part-way finishes it."""
    from unittest.mock import patch
    from app.routes import job_routes

    org_id = await _org(client, mock_db)
    job = await create_owned_job(mock_db, org_id=org_id)
    for cid in ("c1", "c2"):
        await add_candidate(mock_db, job, cid, org_id=org_id, files_dir=resumes_dir)

    real = candidate_removal.purge_unused_candidate
    calls = []

    async def fail_once(*args, **kwargs):
        calls.append(args[0])
        if len(calls) == 2:
            raise RuntimeError("database went away")
        return await real(*args, **kwargs)

    with patch.object(job_deletion, "purge_unused_candidate", fail_once):
        try:
            failed = (await client.delete(f"/api/jobs/{job}")).status_code
        except RuntimeError:
            failed = 500
    assert failed == 500
    # The job is gone and one candidate is left, but the cleanup is still on record
    assert await mock_db.jobs.count_documents({}) == 0
    assert await mock_db.candidates.count_documents({}) == 1
    assert await mock_db.job_cleanups.count_documents({"job_id": job}) == 1

    assert (await client.delete(f"/api/jobs/{job}")).status_code == 200
    for coll in ("candidates", "verification_data", "applications", "tasks", "job_cleanups"):
        assert await mock_db[coll].count_documents({}) == 0, coll
    assert os.listdir(resumes_dir) == []
    # Finished: nothing left to resume
    assert (await client.delete(f"/api/jobs/{job}")).status_code == 404


async def test_unfinished_cleanup_is_not_reachable_from_another_workspace(client, mock_db):
    await _org(client, mock_db)
    await mock_db.job_cleanups.insert_one({"job_id": "65a000000000000000000001", "org_id": "other-org",
                                           "candidate_ids": []})
    assert (await client.delete("/api/jobs/65a000000000000000000001")).status_code == 404
    assert await mock_db.job_cleanups.count_documents({}) == 1


async def test_script_finishes_unfinished_job_deletions(client, mock_db):
    from app.routes import job_routes

    org_id = await _org(client, mock_db)
    job = await create_owned_job(mock_db, org_id=org_id)
    await add_candidate(mock_db, job, "c1", org_id=org_id)
    # A deletion that stopped right after the job document went
    await job_deletion.start_job_cleanup(job, {"org_id": org_id, "job_title": "x"})
    await mock_db.jobs.delete_many({})

    lines = []
    dry = await purge_orphans(mock_db, org_id=org_id, log=lines.append)
    assert dry["unfinished_jobs"] == [job] and await mock_db.candidates.count_documents({}) == 1
    await purge_orphans(mock_db, org_id=org_id, apply=True, log=lines.append)
    for coll in ("candidates", "applications", "job_cleanups"):
        assert await mock_db[coll].count_documents({}) == 0, coll


async def test_workspace_deletion_finishes_unfinished_job_deletions(client, mock_db, resumes_dir):
    """A job deletion that stopped part-way, then the workspace is deleted: nothing of either is left."""
    from app.routes import job_routes

    org_id = await _org(client, mock_db)
    name = (await client.get("/api/org")).json()["name"]
    gone = await create_owned_job(mock_db, org_id=org_id)
    kept = await create_owned_job(mock_db, org_id=org_id)
    await add_candidate(mock_db, gone, "c1", org_id=org_id, files_dir=resumes_dir)
    await add_candidate(mock_db, kept, "c2", org_id=org_id, files_dir=resumes_dir)
    # Stopped right after the job record went: c1's application and files are still there
    await job_deletion.start_job_cleanup(gone, {"org_id": org_id, "job_title": "x"})
    await mock_db.jobs.delete_one({"_id": __import__("bson").ObjectId(gone)})

    r = await client.request("DELETE", "/api/org", json={"confirm": name})
    assert r.status_code == 200, r.text
    for coll in ("candidates", "verification_data", "applications", "tasks", "job_cleanups", "jobs"):
        assert await mock_db[coll].count_documents({}) == 0, coll
    assert os.listdir(resumes_dir) == []


async def test_resumed_job_delete_is_refused_while_the_workspace_is_deleted(client, mock_db):
    from bson import ObjectId

    org_id = await _org(client, mock_db)
    await mock_db.job_cleanups.insert_one({"job_id": "65a000000000000000000002", "org_id": org_id, "candidate_ids": []})
    await mock_db.orgs.update_one({"_id": ObjectId(org_id)}, {"$set": {"deleting": {"by": "test-user"}}})
    assert (await client.delete("/api/jobs/65a000000000000000000002")).status_code == 409
    assert await mock_db.job_cleanups.count_documents({}) == 1
