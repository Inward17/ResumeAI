"""Original resume files kept in Cloudflare R2: moved there after screening, downloadable, deleted with everything else."""
import copy
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from bson import ObjectId

from app.services import erasure, object_store, resume_pipeline, retention, upload_store
from app.services.job_deletion import erase_job
from tests.conftest import TEST_USER_UID, create_owned_job
from tests.test_rbac import _sign_in_as, _user
from tests.test_reupload_per_application import FIRST, SECOND, _pipeline  # noqa: F401 (autouse fixture)

CONTENT = b"Jane Doe, fictional resume"


class FakeR2:
    """A bucket behind httpx's mock transport, so the real request code runs."""

    def __init__(self):
        self.objects, self.down, self.on_put = {}, False, None

    async def __call__(self, request):
        assert request.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=id/")
        if self.down:
            return httpx.Response(503)
        key = request.url.path
        if request.method == "PUT":
            self.objects[key] = request.content
            if self.on_put:
                await self.on_put()
            return httpx.Response(200)
        if request.method == "DELETE":
            self.objects.pop(key, None)
            return httpx.Response(204)
        return httpx.Response(200, content=self.objects[key]) if key in self.objects else httpx.Response(404)


@pytest.fixture
def r2(monkeypatch):
    for name, value in zip(object_store.SETTINGS, ("https://acct.r2.cloudflarestorage.com", "bucket", "id", "secret")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("app.services.http_retry._sleep", AsyncMock())
    bucket, real = FakeR2(), httpx.AsyncClient
    monkeypatch.setattr(object_store.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(bucket), timeout=kw.get("timeout")))
    return bucket


def _name(n):
    return f"00000000-0000-4000-8000-{n:012d}_Jane Doe CV é.txt"


async def _screen(mock_db, job_id, n, parsed=FIRST, content=CONTENT):
    """Upload and screen one resume; returns (candidate id, stored file name)."""
    name, task_id = _name(n), f"t{n}"
    await upload_store.save(name, content)
    await mock_db.tasks.insert_one({"task_id": task_id, "job_id": job_id, "status": "processing", "filename": name})
    with patch.object(resume_pipeline, "parse_resume", AsyncMock(return_value=copy.deepcopy(parsed))):
        async with upload_store.local_copy(name, resume_pipeline.RESUMES_DIR) as path:
            await resume_pipeline._parse_and_verify(name, task_id, job_id, TEST_USER_UID, path=path)
    return (await mock_db.tasks.find_one({"task_id": task_id}) or {}).get("resolved_candidate_id"), name


@pytest.fixture
async def job_id(client, mock_db):
    job = await create_owned_job(mock_db, job_title="A")
    await client.get("/api/org")
    return job


def _url(job_id, cid):
    return f"/api/v1/jobs/{job_id}/candidates/{cid}/resume-file"


async def _nothing_left(mock_db, r2):
    return not r2.objects and not await mock_db.resume_files.count_documents({}) \
        and not await mock_db.upload_files.count_documents({})


def test_signature_matches_the_aws_library(monkeypatch):
    """Expected values made with botocore's S3SigV4Auth for the same request and time."""
    for name, value in zip(object_store.SETTINGS, ("https://acct.r2.cloudflarestorage.com", "resumes-test", "test-id", "test-secret")):
        monkeypatch.setenv(name, value)
    now = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
    for method, body, expected in (
            ("PUT", b"hello", "5b5237caa3aaecb9d8a05cac2ac0c4f526ea8874ab7edab66f9d539b46c95f95"),
            ("GET", b"", "4d9e05e1cbed7aeb2c001274da53599a52e75e5e4b8f118866d4a9c6e0a1c786")):
        assert object_store._sign(method, "resumes/abc", body, now)[1]["Authorization"].endswith(f"Signature={expected}")


async def test_plain_http_endpoint_is_refused(r2, monkeypatch):
    monkeypatch.setenv("R2_ENDPOINT", "http://acct.r2.cloudflarestorage.com")
    with pytest.raises(object_store.StorageError):
        await object_store.put("k", b"x")


async def test_kept_listed_and_downloaded(client, mock_db, job_id, r2):
    cid, name = await _screen(mock_db, job_id, 1)
    assert list(r2.objects.values()) == [CONTENT] and "Jane" not in next(iter(r2.objects))
    assert await mock_db.upload_files.count_documents({}) == 0  # moved, not copied
    row = (await client.get(f"/api/v1/jobs/{job_id}/candidates")).json()["candidates"][0]
    assert row["original_file"] == "Jane Doe CV é.txt"
    resp = await client.get(_url(job_id, cid))
    assert resp.status_code == 200 and resp.content == CONTENT
    assert resp.headers["content-disposition"] == "attachment; filename*=UTF-8''Jane%20Doe%20CV%20%C3%A9.txt"
    assert resp.headers["cache-control"] == "no-store"
    event = await mock_db.audit_events.find_one({"action": "candidate.resume_downloaded"})
    assert event["target"]["candidate_id"] == cid


async def test_off_without_r2(client, mock_db, job_id):
    cid, _ = await _screen(mock_db, job_id, 1)
    assert await mock_db.upload_files.count_documents({}) == 0 and await mock_db.resume_files.count_documents({}) == 0
    row = (await client.get(f"/api/v1/jobs/{job_id}/candidates")).json()["candidates"][0]
    assert row["original_file"] is None
    assert (await client.get(_url(job_id, cid))).status_code == 404


async def test_who_can_download(client, mock_db, job_id, r2):
    cid, _ = await _screen(mock_db, job_id, 1)
    other = await create_owned_job(mock_db, job_title="B")
    assert (await client.get(_url(other, cid))).status_code == 404  # not in that job
    _sign_in_as(_user("stranger"))
    assert (await client.get(_url(job_id, cid))).status_code == 404
    key = _user(TEST_USER_UID)
    key.org_id, key.provider = (await mock_db.jobs.find_one({"_id": ObjectId(job_id)}))["org_id"], "api_key"
    _sign_in_as(key)
    assert (await client.get(_url(job_id, cid))).status_code == 403


async def test_hidden_while_blind_screening_masks_the_candidate(client, mock_db, job_id, r2):
    cid, _ = await _screen(mock_db, job_id, 1)
    await mock_db.jobs.update_one({"_id": ObjectId(job_id)}, {"$set": {"blind_screening": True}})
    row = (await client.get(f"/api/v1/jobs/{job_id}/candidates")).json()["candidates"][0]
    assert row["identity_hidden"] and row["original_file"] is None
    assert (await client.get(_url(job_id, cid))).status_code == 403
    assert (await client.post(f"/api/v1/jobs/{job_id}/candidates/{cid}/reveal")).status_code == 200
    assert (await client.get(_url(job_id, cid))).status_code == 200


async def test_r2_down_never_fails_the_resume_and_is_retried(client, mock_db, job_id, r2):
    r2.down = True
    cid, name = await _screen(mock_db, job_id, 1)
    assert (await mock_db.tasks.find_one({"task_id": "t1"}))["status"] == "done"
    assert (await client.get(_url(job_id, cid))).content == CONTENT  # from the database meanwhile
    await upload_store.finish_pending()
    assert await mock_db.upload_files.count_documents({}) == 1  # still waiting
    r2.down = False
    await upload_store.finish_pending()
    assert list(r2.objects.values()) == [CONTENT] and await mock_db.upload_files.count_documents({}) == 0
    r2.down = True
    assert (await client.get(_url(job_id, cid))).status_code == 503
    assert (await client.get(f"/api/v1/jobs/{job_id}/candidates/{cid}/export")).status_code == 503


async def test_crash_before_the_move_is_finished_by_the_sweep(mock_db, job_id, r2):
    with patch.object(upload_store, "finish_keeping", AsyncMock(side_effect=RuntimeError("killed"))):
        await _screen(mock_db, job_id, 1)
    await mock_db.tasks.update_one({"task_id": "t1"}, {"$set": {"status": "verifying"}})
    await upload_store.finish_pending()
    assert not r2.objects  # its worker may still be on it
    await mock_db.tasks.update_one({"task_id": "t1"}, {"$set": {"status": "done"}})
    await upload_store.finish_pending()
    assert len(r2.objects) == 1


async def test_failed_resume_is_not_kept(mock_db, job_id, r2):
    await upload_store.save(_name(1), CONTENT)
    await mock_db.tasks.insert_one({"task_id": "t1", "job_id": job_id, "status": "processing", "filename": _name(1)})
    with patch.object(resume_pipeline, "parse_resume", AsyncMock(side_effect=ValueError("bad"))):
        async with upload_store.local_copy(_name(1), resume_pipeline.RESUMES_DIR) as path:
            await resume_pipeline._parse_and_verify(_name(1), "t1", job_id, TEST_USER_UID, path=path)
    assert await _nothing_left(mock_db, r2)


async def test_newer_upload_replaces_the_file_of_that_job_only(client, mock_db, job_id, r2):
    job_b = await create_owned_job(mock_db, job_title="B")
    org_id = (await mock_db.users.find_one({"uid": TEST_USER_UID}))["org_id"]
    await mock_db.jobs.update_many({}, {"$set": {"org_id": org_id}})
    cid, _ = await _screen(mock_db, job_id, 1)
    assert (await _screen(mock_db, job_b, 2, SECOND, b"for job B"))[0] == cid
    assert (await client.get(_url(job_id, cid))).content == CONTENT
    await _screen(mock_db, job_id, 3, SECOND, b"newer")
    assert sorted(r2.objects.values()) == [b"for job B", b"newer"]
    assert (await client.get(_url(job_id, cid))).content == b"newer"
    # Removing the person from job A leaves job B's file
    assert (await client.delete(f"/api/v1/jobs/{job_id}/candidates/{cid}")).status_code == 200
    assert list(r2.objects.values()) == [b"for job B"]
    assert (await client.get(_url(job_b, cid))).content == b"for job B"


@pytest.mark.parametrize("how", ["candidate", "job", "workspace", "anonymise"])
async def test_every_deletion_removes_the_file(client, mock_db, job_id, r2, how):
    cid, _ = await _screen(mock_db, job_id, 1)
    assert r2.objects
    if how == "candidate":
        assert (await client.delete(f"/api/v1/jobs/{job_id}/candidates/{cid}")).status_code == 200
    elif how == "job":
        assert (await client.delete(f"/api/jobs/{job_id}")).status_code == 200
    elif how == "workspace":
        org = (await client.get("/api/org")).json()
        assert (await client.request("DELETE", "/api/org", json={"confirm": org["name"]})).status_code == 200
    else:
        job = await mock_db.jobs.find_one({"_id": ObjectId(job_id)})
        await retention.anonymise_candidate(job_id, cid, job["org_id"])
    assert await _nothing_left(mock_db, r2)


async def test_deletion_while_r2_is_down_is_finished_later(client, mock_db, job_id, r2):
    cid, _ = await _screen(mock_db, job_id, 1)
    r2.down = True
    body = (await client.delete(f"/api/v1/jobs/{job_id}/candidates/{cid}")).json()
    assert body["files_pending_cleanup"] and await mock_db.file_cleanup.count_documents({}) == 1
    assert await erasure.retry_file_cleanup() == 1
    r2.down = False
    assert await erasure.retry_file_cleanup() == 0
    assert await _nothing_left(mock_db, r2) and await mock_db.file_cleanup.count_documents({}) == 0


async def test_job_deleted_during_the_move_leaves_nothing(mock_db, job_id, r2):
    job = await mock_db.jobs.find_one({"_id": ObjectId(job_id)})
    r2.on_put = lambda: erase_job(job)
    await _screen(mock_db, job_id, 1)
    assert await _nothing_left(mock_db, r2)
