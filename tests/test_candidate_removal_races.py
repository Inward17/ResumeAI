"""
Candidate removal racing other writers (review of #112): bookings, evaluations, scorecards,
screening in another job, resume files that can't be deleted, cancelled calendar events.
"""
import os
from datetime import datetime, timedelta

import pytest

from tests.conftest import create_owned_job
from tests.test_candidate_deletion import add_candidate, leftovers, url
from tests.test_scheduling import at, book_body, next_monday, setup, z  # noqa: F401 (fixture)
from tests.test_user_connections import _env, fake  # noqa: F401 (fixtures)
from app.services import candidate_removal, resume_pipeline


@pytest.fixture()
def resumes_dir():
    from app.routes import resume
    from app.services import resume_pipeline
    return resume_pipeline.RESUMES_DIR


def _during(monkeypatch, module, name, action):
    """Run ``action`` right after ``module.name`` returns, once: the moment a concurrent request slips in."""
    real = getattr(module, name)
    done = []

    async def wrapped(*args, **kwargs):
        result = await real(*args, **kwargs)
        if not done:
            done.append(await action())
        return result

    monkeypatch.setattr(module, name, wrapped)
    return done


class TestBooking:
    async def test_removal_waits_for_a_booking_in_progress(self, client, setup, fake, mock_db, monkeypatch):
        """Removal arriving while a signed-in booking creates its interview is refused; the booking completes."""
        from app.routes import scheduling_routes
        seen = _during(monkeypatch, scheduling_routes, "_new_interview",
                       lambda: client.delete(url(setup["job_id"], "cand-1")))
        resp = await client.post(setup["base"], json=book_body(at(next_monday(), 14)))
        assert resp.status_code == 200, resp.text
        assert seen[0].status_code == 409 and "being booked" in seen[0].json()["detail"]
        assert await mock_db.interviews.count_documents({"status": "scheduled"}) == 1
        app_doc = await mock_db.applications.find_one({"candidate_id": "cand-1"})
        assert "booking" not in app_doc  # lease released
        # Now booked for the future: removal is refused until it's cancelled
        assert (await client.delete(url(setup["job_id"], "cand-1"))).status_code == 409

    async def test_booking_refused_while_removal_runs(self, client, setup, fake, mock_db, monkeypatch):
        """A booking arriving mid-removal never creates an interview or calendar event."""
        from app.routes import resume
        seen = _during(monkeypatch, candidate_removal, "upcoming_interview",
                       lambda: client.post(setup["base"], json=book_body(at(next_monday(), 14))))
        assert (await client.delete(url(setup["job_id"], "cand-1"))).status_code == 200
        assert seen[0].status_code == 404
        assert await mock_db.interviews.count_documents({}) == 0
        assert not [r for r in fake.calls("www.googleapis.com", "/events") if r.method == "POST"]

    async def test_link_refused_while_removal_runs(self, client, setup, fake, mock_db):
        from app.services import erasure
        assert await erasure.start_removal(setup["job_id"], "cand-1", "someone")
        body = {**book_body(at(next_monday(), 14)), "slots": [book_body(at(next_monday(), 15))["start"]]}
        body.pop("start")
        assert (await client.post(setup["base"] + "/link", json=body)).status_code == 404
        assert await mock_db.interviews.count_documents({}) == 0

    async def test_removal_refused_while_a_past_interview_is_rescheduled(self, client, setup, fake, mock_db, monkeypatch):
        """A past interview isn't 'upcoming', so only the lease keeps a removal from deleting it
        while its calendar event is being moved into the future."""
        from app.services import scheduling
        resp = await client.post(setup["base"], json=book_body(at(next_monday(), 14)))
        iv_id = resp.json()["interview"]["id"]
        past = datetime.utcnow() - timedelta(days=2)
        await mock_db.interviews.update_one({}, {"$set": {"start": past, "end": past + timedelta(hours=1)}})
        seen = _during(monkeypatch, scheduling, "move_event", lambda: client.delete(url(setup["job_id"], "cand-1")))
        moved = await client.patch(f"/api/interviews/{iv_id}", json={"start": z(at(next_monday(), 16))})
        assert moved.status_code == 200, moved.text
        assert seen[0].status_code == 409
        iv = await mock_db.interviews.find_one({})
        assert iv["status"] == "scheduled" and iv["start"] == at(next_monday(), 16).replace(tzinfo=None)
        assert "booking" not in await mock_db.applications.find_one({"candidate_id": "cand-1"})

    async def test_no_calendar_change_while_removal_runs(self, client, anon_client, setup, fake, mock_db):
        """Reschedule, cancel and a candidate's pick are all refused while the removal holds its lease."""
        from urllib.parse import urlsplit
        from app.services import erasure
        booked = (await client.post(setup["base"], json=book_body(at(next_monday(), 14)))).json()["interview"]["id"]
        link = await client.post(setup["base"] + "/link", json={
            "interviewer_uids": ["test-user", "ana"], "duration_minutes": 45, "timezone": "UTC",
            "slots": [z(at(next_monday(), 15))]})
        token = urlsplit(link.json()["url"]).path.rsplit("/", 1)[-1]
        calls = len(fake.calls("www.googleapis.com", "/events"))
        assert await erasure.start_removal(setup["job_id"], "cand-1", "someone")

        assert (await client.patch(f"/api/interviews/{booked}", json={"start": z(at(next_monday(), 16))})).status_code == 404
        assert (await client.post(f"/api/interviews/{booked}/cancel")).status_code == 404
        pick = await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(next_monday(), 15))})
        assert pick.status_code == 404
        assert len(fake.calls("www.googleapis.com", "/events")) == calls  # no calendar call at all
        assert await mock_db.interviews.count_documents({"status": "scheduled"}) == 1
        assert await mock_db.interviews.count_documents({"status": "proposed"}) == 1

    async def test_stale_leases_expire(self, mock_db, owned_job_id):
        from app.services import erasure
        await mock_db.applications.insert_one({"job_id": owned_job_id, "candidate_id": "c1",
                                               "booking": {"at": datetime.utcnow() - timedelta(hours=1), "token": "x"}})
        token = await erasure.start_removal(owned_job_id, "c1", "u")  # a crashed booking doesn't block removal
        assert token
        await mock_db.applications.update_one({}, {"$set": {"removing.at": datetime.utcnow() - timedelta(hours=1)}})
        assert await erasure.start_booking(owned_job_id, "c1")  # nor a crashed removal block booking


class TestWriters:
    EVAL = {"questions": [{"question_id": 1, "question": "Q1", "total_tags": 2, "selected_tags": ["a"]}]}

    async def test_evaluation_that_passed_its_check_is_undone(self, client, mock_db, owned_job_id, monkeypatch):
        from app.services import erasure
        await add_candidate(mock_db, owned_job_id, "c1")
        await mock_db.evaluations.delete_many({})
        seen = _during(monkeypatch, erasure, "require_active", lambda: client.delete(url(owned_job_id, "c1")))
        resp = await client.post(f"/api/jobs/{owned_job_id}/candidates/c1/evaluation", json=self.EVAL)
        assert seen[0].status_code == 200
        assert resp.status_code == 404
        assert await mock_db.evaluations.count_documents({}) == 0

    async def test_scorecard_that_passed_its_check_is_undone(self, client, mock_db, owned_job_id, monkeypatch):
        from app.services import erasure
        from tests.test_scorecards import TEMPLATE, submission
        await add_candidate(mock_db, owned_job_id, "c1")
        await mock_db.scorecards.delete_many({})
        assert (await client.put(f"/api/jobs/{owned_job_id}/scorecard", json=TEMPLATE)).status_code == 200
        seen = _during(monkeypatch, erasure, "require_active", lambda: client.delete(url(owned_job_id, "c1")))
        resp = await client.put(f"/api/jobs/{owned_job_id}/candidates/c1/scorecards/mine", json=submission())
        assert seen[0].status_code == 200 and resp.status_code == 404
        assert await mock_db.scorecards.count_documents({}) == 0

    async def test_refused_removal_keeps_an_existing_evaluation(self, client, mock_db, owned_job_id, monkeypatch):
        """An update to an existing evaluation lands while a removal holds its claim; the removal is then
        refused. The evaluation must still be there (it used to be deleted as an 'undo')."""
        from app.services import erasure
        await add_candidate(mock_db, owned_job_id, "c1")
        await mock_db.evaluations.update_one({}, {"$set": {"submitted_by": "test-user"}})
        claim = _during(monkeypatch, erasure, "require_active", lambda: erasure.start_removal(owned_job_id, "c1", "u"))
        resp = await client.post(f"/api/jobs/{owned_job_id}/candidates/c1/evaluation", json=self.EVAL)
        assert resp.status_code == 200, resp.text
        await erasure.end_removal(owned_job_id, "c1", claim[0])  # the removal is refused
        ev = await mock_db.evaluations.find_one({"candidate_id": "c1"})
        assert ev and ev["total_score"] == 50

    async def test_refused_removal_keeps_an_existing_scorecard(self, client, mock_db, owned_job_id, monkeypatch):
        from app.services import erasure
        from tests.test_scorecards import TEMPLATE, submission
        await add_candidate(mock_db, owned_job_id, "c1")
        await mock_db.scorecards.insert_one({"job_id": owned_job_id, "candidate_id": "c1", "author_uid": "test-user",
                                             "status": "draft", "ratings": []})
        assert (await client.put(f"/api/jobs/{owned_job_id}/scorecard", json=TEMPLATE)).status_code == 200
        claim = _during(monkeypatch, erasure, "require_active", lambda: erasure.start_removal(owned_job_id, "c1", "u"))
        resp = await client.put(f"/api/jobs/{owned_job_id}/candidates/c1/scorecards/mine", json=submission())
        assert resp.status_code == 200, resp.text
        await erasure.end_removal(owned_job_id, "c1", claim[0])
        assert (await mock_db.scorecards.find_one({"author_uid": "test-user"}))["status"] == "submitted"

    async def test_new_record_written_during_a_refused_removal_is_undone_with_409(self, client, mock_db, owned_job_id,
                                                                                  monkeypatch):
        from app.services import erasure
        await add_candidate(mock_db, owned_job_id, "c1")
        await mock_db.evaluations.delete_many({})
        _during(monkeypatch, erasure, "require_active", lambda: erasure.start_removal(owned_job_id, "c1", "u"))
        resp = await client.post(f"/api/jobs/{owned_job_id}/candidates/c1/evaluation", json=self.EVAL)
        assert resp.status_code == 409 and "being removed" in resp.json()["detail"]
        assert await mock_db.evaluations.count_documents({}) == 0

    async def test_writes_refused_while_removal_runs(self, client, mock_db, owned_job_id):
        from app.services import erasure
        await add_candidate(mock_db, owned_job_id, "c1")
        assert await erasure.start_removal(owned_job_id, "c1", "u")
        assert (await client.post(f"/api/jobs/{owned_job_id}/candidates/c1/evaluation", json=self.EVAL)).status_code == 404
        # A second removal waits for the first
        assert (await client.delete(url(owned_job_id, "c1"))).status_code == 409

    async def test_refused_removal_gives_the_lease_back(self, client, mock_db, owned_job_id):
        await add_candidate(mock_db, owned_job_id, "c1")
        await mock_db.interviews.insert_one({"job_id": owned_job_id, "candidate_id": "c1", "status": "booking",
                                             "booking_started_at": datetime.utcnow()})
        assert (await client.delete(url(owned_job_id, "c1"))).status_code == 409
        assert "removing" not in await mock_db.applications.find_one({"candidate_id": "c1"})
        resp = await client.post(f"/api/jobs/{owned_job_id}/candidates/c1/evaluation", json=self.EVAL)
        assert resp.status_code == 200


class TestFencing:
    @pytest.mark.parametrize("by", ["booking", "removal"])
    async def test_removal_whose_lease_expired_and_was_taken_over_stops(self, client, mock_db, owned_job_id, monkeypatch, by):
        """The removal stalls past its lease; a booking (or another removal) takes the application over.
        The stalled removal must not delete anything after that."""
        from app.routes import resume
        from app.services import erasure
        await add_candidate(mock_db, owned_job_id, "c1")
        taken = {}

        async def take_over():
            await mock_db.applications.update_one({"candidate_id": "c1"},
                                                  {"$set": {"removing.at": datetime.utcnow() - timedelta(hours=1)}})
            taken["token"] = await (erasure.start_booking(owned_job_id, "c1") if by == "booking"
                                    else erasure.start_removal(owned_job_id, "c1", "other"))

        _during(monkeypatch, candidate_removal, "upcoming_interview", take_over)
        resp = await client.delete(url(owned_job_id, "c1"))
        assert resp.status_code == 409 and "stopped" in resp.json()["detail"]
        assert (await leftovers(mock_db, owned_job_id, "c1"))["applications"] == 1
        assert await mock_db.evaluations.count_documents({}) == 1 and await mock_db.candidates.count_documents({}) == 1
        app_doc = await mock_db.applications.find_one({"candidate_id": "c1"})
        if by == "removal":
            assert app_doc["removing"]["token"] == taken["token"]  # the stalled removal didn't release the new one
        else:
            assert app_doc["booking"]["token"] == taken["token"]

    async def test_long_removal_renews_its_lease(self, mock_db, owned_job_id):
        from app.services import erasure
        await add_candidate(mock_db, owned_job_id, "c1")
        token = await erasure.start_removal(owned_job_id, "c1", "u")
        old = datetime.utcnow() - timedelta(seconds=erasure.LEASE_SECONDS - 5)
        await mock_db.applications.update_one({}, {"$set": {"removing.at": old}})
        await erasure.renew_removal(owned_job_id, "c1", token)
        assert (await mock_db.applications.find_one({}))["removing"]["at"] > old


class TestScreeningElsewhere:
    async def test_screening_finishing_after_the_purge_does_not_bring_the_candidate_back(self, client, mock_db, owned_job_id,
                                                                                         monkeypatch):
        """Another job's screening read the candidate before the purge and finishes after it."""
        from app.routes import resume
        other = await create_owned_job(mock_db)
        await add_candidate(mock_db, owned_job_id, "c1")
        await mock_db.tasks.insert_one({"task_id": "t2", "job_id": other, "status": "verifying"})

        class Verifier:
            async def run_unified_verification(self, **kw):
                # The removal runs while verification is in flight, then verification saves its result
                assert (await client.delete(url(owned_job_id, "c1"))).status_code == 200
                await mock_db.verification_data.insert_one({"candidateId": "c1", "matchScore": {}})
                return None

        monkeypatch.setattr(resume_pipeline, "unified_verification_service", Verifier())
        await mock_db.candidates.update_one({"candidate_id": "c1"}, {"$set": {"github_username": "octocat"}})
        await resume_pipeline._run_unified_verification("c1", other, "t2")
        assert await mock_db.applications.count_documents({"candidate_id": "c1"}) == 0
        assert await mock_db.candidates.count_documents({}) == 0
        assert await mock_db.verification_data.count_documents({}) == 0
        task = await mock_db.tasks.find_one({"task_id": "t2"})
        assert task["status"] == "failed" and "removed" in task["error"]

    async def test_create_application_refuses_a_purged_candidate(self, mock_db, owned_job_id):
        from app.routes import resume
        with pytest.raises(resume_pipeline.CandidateRemoved):
            await resume_pipeline._create_application("gone", owned_job_id)
        assert await mock_db.applications.count_documents({}) == 0


class TestFiles:
    async def test_file_that_cannot_be_deleted_is_kept_for_retry(self, client, mock_db, owned_job_id, resumes_dir, monkeypatch):
        from app.services import erasure
        await add_candidate(mock_db, owned_job_id, "c1", files_dir=resumes_dir)
        stuck = os.path.abspath(os.path.join(resumes_dir, "c1_cv.pdf"))
        real = erasure._unlink
        monkeypatch.setattr(erasure, "_unlink", lambda p: False if p == stuck else real(p))

        body = (await client.delete(url(owned_job_id, "c1"))).json()
        assert body["candidate_purged"] is False and body["files_pending_cleanup"] == 1
        assert await mock_db.candidates.count_documents({}) == 0  # records go; the file is tracked
        assert [d["path"] for d in await mock_db.file_cleanup.find().to_list(None)] == [stuck]
        assert os.path.exists(stuck)

        assert await erasure.retry_file_cleanup() == 1  # still failing: kept, attempts counted
        assert (await mock_db.file_cleanup.find_one())["attempts"] == 2
        monkeypatch.setattr(erasure, "_unlink", real)
        # The next removal call (any candidate) retries first; the task dispatcher sweeps too
        assert (await client.delete(url(owned_job_id, "nobody"))).status_code == 404
        assert not os.path.exists(stuck)
        assert await mock_db.file_cleanup.count_documents({}) == 0

    def test_missing_file_counts_as_deleted(self, tmp_path):
        from app.services import erasure
        assert erasure._unlink(str(tmp_path / "never-existed.pdf")) is True

    async def test_dispatcher_sweeps_pending_files(self, mock_db, tmp_path):
        from app.services import erasure
        path = tmp_path / "left.pdf"
        path.write_bytes(b"x")
        await mock_db.file_cleanup.insert_one({"path": str(path)})
        assert await erasure.retry_file_cleanup() == 0
        assert not path.exists()


class TestCalendarEvents:
    async def test_event_left_on_a_calendar_keeps_a_tombstone(self, client, mock_db, owned_job_id):
        await add_candidate(mock_db, owned_job_id, "c1")
        await mock_db.interviews.insert_one({
            "org_id": "o", "job_id": owned_job_id, "candidate_id": "c1", "candidate_name": "Casey Example",
            "candidate_email": "casey@example.com", "status": "cancelled", "provider": "google",
            "provider_account": "rec@example.com", "provider_event_id": "ev-1", "organizer_uid": "rec",
            "start": datetime.utcnow() + timedelta(days=1), "end": datetime.utcnow() + timedelta(days=1, hours=1),
            "history": [{"action": "cancelled", "calendar_event_deleted": False}]})
        body = (await client.delete(url(owned_job_id, "c1"))).json()
        assert body["calendar_events_left"] == 1
        assert set((await leftovers(mock_db, owned_job_id, "c1")).values()) == {0}
        tomb = await mock_db.calendar_tombstones.find_one({}, {"_id": 0, "created_at": 0})
        assert tomb["provider_event_id"] == "ev-1" and tomb["provider_account"] == "rec@example.com"
        assert not {"candidate_id", "candidate_name", "candidate_email"} & set(tomb)

    async def test_deleted_events_leave_nothing(self, client, mock_db, owned_job_id):
        await add_candidate(mock_db, owned_job_id, "c1")
        await mock_db.interviews.insert_one({"job_id": owned_job_id, "candidate_id": "c1", "status": "cancelled",
                                             "provider_event_id": "ev-2",
                                             "history": [{"action": "cancelled", "calendar_event_deleted": True}]})
        assert (await client.delete(url(owned_job_id, "c1"))).json()["calendar_events_left"] == 0
        assert await mock_db.calendar_tombstones.count_documents({}) == 0
