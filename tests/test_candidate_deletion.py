"""
Removing a candidate from a job: DELETE /api/v1/jobs/{job_id}/candidates/{candidate_id} (issue #107).
"""
import os
from datetime import datetime, timedelta

import pytest

from tests.conftest import create_owned_job
from tests.test_rbac import _sign_in_as, _user, _workspace
from app.services import candidate_removal


def url(job_id, cid):
    return f"/api/v1/jobs/{job_id}/candidates/{cid}"


async def add_candidate(db, job_id, cid, org_id=None, files_dir=None):
    """An application with everything that hangs off it, plus the candidate and verification docs."""
    await db.applications.insert_one({"job_id": job_id, "candidate_id": cid, "status": "Shortlisted",
                                      "interview_questions": {"questions": []}, "cover_letter": {"text": "Dear team"},
                                      "status_history": [{"status": "Shortlisted"}]})
    await db.candidates.update_one({"candidate_id": cid}, {"$set": {
        "org_id": org_id, "filename": f"{cid}_cv.pdf", "parsed": {"personal_info": {"full_name": "Casey Example"}},
        "project_review": {"status": "done"}}}, upsert=True)
    await db.verification_data.update_one({"candidateId": cid}, {"$set": {"matchScore": {}}}, upsert=True)
    await db.evaluations.insert_one({"job_id": job_id, "candidate_id": cid, "total_score": 70})
    await db.scorecards.insert_one({"job_id": job_id, "candidate_id": cid, "author_uid": "x", "status": "submitted"})
    await db.scorecards.insert_one({"job_id": job_id, "candidate_id": cid, "author_uid": "y", "status": "requested"})
    await db.interviews.insert_one({"job_id": job_id, "candidate_id": cid, "status": "proposed", "token_hash": "h" + job_id})
    await db.interviews.insert_one({"job_id": job_id, "candidate_id": cid, "status": "scheduled",
                                    "end": datetime.utcnow() - timedelta(days=1)})
    task_file = f"{job_id}-{cid}_letter.pdf"
    await db.tasks.insert_one({"task_id": f"t-{job_id}-{cid}", "job_id": job_id, "resolved_candidate_id": cid,
                               "status": "done", "filename": task_file})
    if files_dir:
        for name in (task_file, f"{cid}_cv.pdf"):
            open(os.path.join(files_dir, name), "wb").close()


async def leftovers(db, job_id, cid):
    pair = {"job_id": job_id, "candidate_id": cid}
    return {name: await db[name].count_documents(pair) for name in ("applications", "evaluations", "scorecards", "interviews")} | {
        "tasks": await db.tasks.count_documents({"job_id": job_id, "resolved_candidate_id": cid})}


@pytest.fixture()
def resumes_dir():
    from app.routes import resume
    from app.services import resume_pipeline
    from app.services import candidate_removal
    return resume_pipeline.RESUMES_DIR  # the temp dir conftest points uploads at


class TestAccess:
    @pytest.mark.parametrize("uid", ["hm", "iv"])
    async def test_restricted_roles_get_403(self, client, mock_db, uid):
        _, assigned, other = await _workspace(client, mock_db)
        _sign_in_as(_user(uid))
        assert (await client.delete(url(assigned, "cand-a"))).status_code == 403
        assert (await client.delete(url(other, "cand-b"))).status_code == 404  # not on its hiring team
        assert await mock_db.applications.count_documents({}) == 2

    async def test_recruiter_may_delete(self, client, mock_db):
        _, assigned, _ = await _workspace(client, mock_db)
        _sign_in_as(_user("rec"))
        assert (await client.delete(url(assigned, "cand-a"))).status_code == 200

    async def test_other_workspace_and_unknown_are_404(self, client, mock_db, owned_job_id):
        await client.get("/api/org")
        foreign_job = await create_owned_job(mock_db, owner_uid="stranger", org_id="other-org")
        await add_candidate(mock_db, foreign_job, "foreign", org_id="other-org")
        assert (await client.delete(url(foreign_job, "foreign"))).status_code == 404
        # Another workspace's candidate id through one of our own jobs: nothing found, nothing purged
        assert (await client.delete(url(owned_job_id, "foreign"))).status_code == 404
        assert (await client.delete(url(owned_job_id, "nobody"))).status_code == 404
        assert await mock_db.candidates.count_documents({"candidate_id": "foreign"}) == 1
        assert (await leftovers(mock_db, foreign_job, "foreign"))["applications"] == 1

    async def test_api_keys_are_refused(self, client, mock_db, owned_job_id):
        from app.auth import AuthUser
        await client.get("/api/org")
        org_id = (await mock_db.users.find_one({"uid": "test-user"}))["org_id"]
        await add_candidate(mock_db, owned_job_id, "c1", org_id=org_id)
        _sign_in_as(AuthUser(uid="test-user", provider="api_key", org_id=org_id))
        assert (await client.delete(url(owned_job_id, "c1"))).status_code == 403
        assert await mock_db.applications.count_documents({}) == 1


class TestWhatGoes:
    async def test_last_application_purges_the_candidate(self, client, mock_db, owned_job_id, resumes_dir):
        await client.get("/api/org")
        org_id = (await mock_db.users.find_one({"uid": "test-user"}))["org_id"]
        await add_candidate(mock_db, owned_job_id, "c1", org_id=org_id, files_dir=resumes_dir)
        r = await client.delete(url(owned_job_id, "c1"))
        assert r.status_code == 200
        body = r.json()
        assert body["candidate_purged"] is True
        assert body["removed"] == {"applications": 1, "evaluations": 1, "scorecards": 2, "interviews": 2,
                                   "tasks": 1, "candidates": 1, "verification_data": 1}
        assert set((await leftovers(mock_db, owned_job_id, "c1")).values()) == {0}
        assert await mock_db.candidates.count_documents({}) == 0
        assert await mock_db.verification_data.count_documents({}) == 0
        assert os.listdir(resumes_dir) == []
        # Gone means gone: a second call is a 404
        assert (await client.delete(url(owned_job_id, "c1"))).status_code == 404

    async def test_shared_candidate_kept_until_last_job(self, client, mock_db, resumes_dir):
        job_a = await create_owned_job(mock_db)
        job_b = await create_owned_job(mock_db)
        await client.get("/api/org")
        org_id = (await mock_db.users.find_one({"uid": "test-user"}))["org_id"]
        await add_candidate(mock_db, job_a, "c1", org_id=org_id, files_dir=resumes_dir)
        await add_candidate(mock_db, job_b, "c1", org_id=org_id, files_dir=resumes_dir)

        body = (await client.delete(url(job_a, "c1"))).json()
        assert body["candidate_purged"] is False
        assert set((await leftovers(mock_db, job_a, "c1")).values()) == {0}
        assert (await leftovers(mock_db, job_b, "c1"))["applications"] == 1
        assert await mock_db.candidates.count_documents({"candidate_id": "c1"}) == 1
        assert await mock_db.verification_data.count_documents({"candidateId": "c1"}) == 1
        assert sorted(os.listdir(resumes_dir)) == [f"{job_b}-c1_letter.pdf", "c1_cv.pdf"]

        body = (await client.delete(url(job_b, "c1"))).json()
        assert body["candidate_purged"] is True
        assert await mock_db.candidates.count_documents({}) == 0
        assert await mock_db.verification_data.count_documents({}) == 0
        assert os.listdir(resumes_dir) == []

    async def test_open_scheduling_link_stops_working(self, client, mock_db, owned_job_id):
        from app.routes.scheduling_routes import _hash
        await add_candidate(mock_db, owned_job_id, "c1")
        await mock_db.interviews.update_one({"status": "proposed"}, {"$set": {"token_hash": _hash("t" * 40)}})
        assert (await client.delete(url(owned_job_id, "c1"))).status_code == 200
        assert (await client.get("/api/public/schedule/" + "t" * 40)).status_code == 404


class TestRefused:
    @pytest.mark.parametrize("interview", [
        {"status": "scheduled", "end": datetime.utcnow() + timedelta(days=2), "provider_event_id": "ev"},
        {"status": "booking", "booking_started_at": datetime.utcnow()},
    ])
    async def test_upcoming_interview_is_409(self, client, mock_db, owned_job_id, interview):
        await add_candidate(mock_db, owned_job_id, "c1")
        await mock_db.interviews.insert_one({"job_id": owned_job_id, "candidate_id": "c1", **interview})
        r = await client.delete(url(owned_job_id, "c1"))
        assert r.status_code == 409 and "Cancel it" in r.json()["detail"]
        assert (await leftovers(mock_db, owned_job_id, "c1"))["applications"] == 1

    async def test_abandoned_booking_claim_does_not_block(self, client, mock_db, owned_job_id):
        """A pick that crashed mid-booking (claim older than BOOKING_CLAIM_TIMEOUT) doesn't keep the candidate forever."""
        await add_candidate(mock_db, owned_job_id, "c1")
        await mock_db.interviews.update_one({"status": "proposed"}, {"$set": {
            "status": "booking", "booking_started_at": datetime.utcnow() - timedelta(hours=1)}})
        assert (await client.delete(url(owned_job_id, "c1"))).status_code == 200
        assert (await leftovers(mock_db, owned_job_id, "c1"))["applications"] == 0

    async def test_link_claimed_after_first_check_is_409(self, client, mock_db, owned_job_id):
        """A candidate's pick claims its link between the first look and closing the links."""
        from app.routes import resume
        await add_candidate(mock_db, owned_job_id, "c1")
        real, calls = candidate_removal.upcoming_interview, []

        async def racing(job_id, cid):
            calls.append(1)
            if len(calls) == 1:  # the pick claims the link right after our first look
                await mock_db.interviews.update_one({"status": "proposed"}, {"$set": {"status": "booking",
                                                                                     "booking_started_at": datetime.utcnow()}})
                return None
            return await real(job_id, cid)

        candidate_removal.upcoming_interview = racing
        try:
            assert (await client.delete(url(owned_job_id, "c1"))).status_code == 409
        finally:
            candidate_removal.upcoming_interview = real
        assert (await leftovers(mock_db, owned_job_id, "c1"))["applications"] == 1

    @pytest.mark.parametrize("status", ["queued", "processing", "parsed", "verifying"])
    async def test_resume_still_screening_is_409(self, client, mock_db, owned_job_id, status):
        await add_candidate(mock_db, owned_job_id, "c1")
        await mock_db.tasks.insert_one({"task_id": "rerun", "job_id": owned_job_id, "resolved_candidate_id": "c1", "status": status})
        assert (await client.delete(url(owned_job_id, "c1"))).status_code == 409
        assert (await leftovers(mock_db, owned_job_id, "c1"))["applications"] == 1

    async def test_screening_in_another_job_keeps_the_candidate(self, client, mock_db, owned_job_id):
        other = await create_owned_job(mock_db)
        await add_candidate(mock_db, owned_job_id, "c1")
        await mock_db.tasks.insert_one({"task_id": "t2", "job_id": other, "resolved_candidate_id": "c1", "status": "verifying"})
        body = (await client.delete(url(owned_job_id, "c1"))).json()
        assert body["candidate_purged"] is False
        assert await mock_db.candidates.count_documents({"candidate_id": "c1"}) == 1
        assert await mock_db.tasks.count_documents({"task_id": "t2"}) == 1


class TestApiKeysCantErase:
    """Permanent removal of candidate data needs a signed-in person, wherever it happens."""

    async def _key_holder(self, client, mock_db, job_id):
        from app.auth import AuthUser
        await client.get("/api/org")
        org_id = (await mock_db.users.find_one({"uid": "test-user"}))["org_id"]
        await add_candidate(mock_db, job_id, "c1", org_id=org_id)
        return AuthUser(uid="test-user", provider="api_key", org_id=org_id)

    async def test_job_delete_refuses_api_keys(self, client, mock_db, owned_job_id):
        key = await self._key_holder(client, mock_db, owned_job_id)
        _sign_in_as(key)
        assert (await client.delete(f"/api/jobs/{owned_job_id}")).status_code == 403
        assert await mock_db.jobs.count_documents({}) == 1
        left = await leftovers(mock_db, owned_job_id, "c1")
        assert left["applications"] == left["evaluations"] == 1 and left["scorecards"] == 2

    async def test_job_delete_by_owner_still_works(self, client, mock_db, owned_job_id):
        await self._key_holder(client, mock_db, owned_job_id)
        assert (await client.delete(f"/api/jobs/{owned_job_id}")).status_code == 200
        assert await mock_db.jobs.count_documents({}) == 0
        assert (await leftovers(mock_db, owned_job_id, "c1"))["applications"] == 0

    async def test_cover_letter_delete_refuses_api_keys(self, client, mock_db, owned_job_id):
        key = await self._key_holder(client, mock_db, owned_job_id)
        _sign_in_as(key)
        assert (await client.delete(f"/api/v1/jobs/{owned_job_id}/candidates/c1/cover-letter")).status_code == 403
        app = await mock_db.applications.find_one({"job_id": owned_job_id, "candidate_id": "c1"})
        assert app["cover_letter"]
