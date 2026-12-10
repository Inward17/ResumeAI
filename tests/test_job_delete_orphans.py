"""Deleting a job purges candidates who are in no other job; the one-off script purges older orphans."""
import os

from scripts.purge_orphan_candidates import purge_orphans
from tests.conftest import create_owned_job
from tests.test_candidate_deletion import add_candidate, resumes_dir  # noqa: F401 (fixture)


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

    with patch.object(resume.unified_verification_service, "run_unified_verification", AsyncMock(side_effect=slow_provider)), \
         patch.object(resume.provider_keys, "use_org", AsyncMock()):
        await resume.process_verify_task(task)
    assert await mock_db.verification_data.count_documents({}) == 0
    assert await mock_db.candidates.count_documents({}) == 0
