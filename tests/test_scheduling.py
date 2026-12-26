"""
Interview scheduling (app/services/scheduling.py, app/routes/scheduling_routes.py):
free-slot intersection, booking, self-scheduling links, reschedule/cancel and access checks.
Provider HTTP goes to tests.test_user_connections.FakeProviders.
"""
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlsplit

import pytest

from tests.conftest import create_owned_job
from tests.test_user_connections import _env, add_member, connect_calendar, fake, org_of, sign_in_as  # noqa: F401 (fixtures)


def next_monday(weeks=1) -> date:
    today = datetime.now(timezone.utc).date()
    return today + timedelta(days=(7 - today.weekday()) % 7 or 7) + timedelta(weeks=weeks - 1)


def at(day: date, hh: int, mm: int = 0) -> datetime:
    return datetime.combine(day, time(hh, mm), timezone.utc)


def z(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture()
async def setup(client, mock_db, owned_job_id):
    """Workspace with the signed-in organizer (Google) + Ana (Microsoft) + Ben (no calendar), and one candidate."""
    org_id = await org_of(client, mock_db)
    await mock_db.org_members.update_one({"uid": "test-user"}, {"$set": {"name": "Test User", "email": "tester@example.com"}})
    await add_member(mock_db, org_id, "ana", email="ana@example.com", name="Ana Example")
    await add_member(mock_db, org_id, "ben", email="ben@example.com", name="Ben Example")
    await connect_calendar(mock_db, "test-user", org_id, token="org-token", email="tester@example.com")
    await connect_calendar(mock_db, "ana", org_id, provider="microsoft", token="ana-token", email="ana@example.com")
    await mock_db.applications.insert_one({"job_id": owned_job_id, "candidate_id": "cand-1", "status": "Shortlisted"})
    await mock_db.candidates.insert_one({"candidate_id": "cand-1", "parsed": {"personal_info": {
        "full_name": "Casey Candidate", "email": "casey@example.com", "phone_number": "+1 555 0100"}}})
    await mock_db.jobs.update_one({}, {"$set": {"job_title": "Backend Engineer"}})
    return {"org_id": org_id, "job_id": owned_job_id, "base": f"/api/jobs/{owned_job_id}/candidates/cand-1/interviews"}


def gmail_text(request) -> str:
    import base64, json
    from email import message_from_bytes, policy
    raw = base64.urlsafe_b64decode(json.loads(request.content)["raw"])
    return message_from_bytes(raw, policy=policy.default).get_content()


def book_body(start, **extra):
    return {"interviewer_uids": ["test-user", "ana"], "duration_minutes": 60, "timezone": "Europe/London",
            "start": z(start), **extra}


class TestFreeSlots:
    def test_timezone_working_hours_weekends_and_past(self):
        from app.services.scheduling import free_slots
        fri = date(2026, 12, 4)  # Friday; Kolkata is UTC+5:30
        busy = [(at(fri, 4, 30), at(fri, 5, 0))]
        slots = free_slots(busy, fri, fri + timedelta(days=3), "Asia/Kolkata", time(9), time(11), 30,
                           now=at(fri, 3, 45))
        # 09:00 IST (03:30 UTC) is in the past, 10:00 IST is busy, Sat/Sun skipped, Mon has all four
        assert [z(s) for s, _ in slots] == [z(at(fri, 4)), z(at(fri, 5)),
                                            *[z(at(fri + timedelta(days=3), h, m)) for h, m in ((3, 30), (4, 0), (4, 30), (5, 0))]]
        assert all(e - s == timedelta(minutes=30) for s, e in slots)

    def test_slot_must_fit_and_weekends_optional(self):
        from app.services.scheduling import free_slots
        sat = date(2026, 12, 5)
        assert free_slots([], sat, sat, "UTC", time(9), time(10), 60, now=at(sat, 0)) == []
        assert [z(s) for s, _ in free_slots([], sat, sat, "UTC", time(9), time(10), 60, include_weekends=True,
                                             now=at(sat, 0))] == [z(at(sat, 9))]
        assert free_slots([], sat, sat, "UTC", time(9), time(10), 90, include_weekends=True, now=at(sat, 0)) == []

    def test_dst_change_keeps_local_hours(self):
        from app.services.scheduling import free_slots
        # London moves to BST on 2027-03-28: 09:00 local is 09:00 UTC before, 08:00 UTC after
        before, after = date(2027, 3, 26), date(2027, 3, 29)
        s1 = free_slots([], before, before, "Europe/London", time(9), time(10), 60, now=at(before, 0))
        s2 = free_slots([], after, after, "Europe/London", time(9), time(10), 60, now=at(before, 0))
        assert s1[0][0].hour == 9 and s2[0][0].hour == 8


class TestAvailability:
    async def test_intersection_and_unconnected_interviewers_reported(self, client, setup, fake):
        mon = next_monday()
        fake.busy["org-token"] = [(at(mon, 9), at(mon, 10))]
        fake.busy["ana-token"] = [(at(mon, 11), at(mon, 12, 30))]
        resp = await client.post(f"{setup['base']}/availability", json={
            "interviewer_uids": ["test-user", "ana", "ben"], "duration_minutes": 60, "timezone": "UTC",
            "start_date": mon.isoformat(), "end_date": mon.isoformat(), "work_start": "09:00", "work_end": "14:00"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert [s["start"] for s in body["slots"]] == [z(at(mon, 10)), z(at(mon, 12, 30)), z(at(mon, 13))]
        assert {c["uid"] for c in body["checked"]} == {"test-user", "ana"}
        assert body["unchecked"] == [{"uid": "ben", "name": "Ben Example", "reason": "No calendar connected"}]
        assert fake.calls("graph.microsoft.com", "getSchedule") and fake.calls("www.googleapis.com", "freeBusy")

    async def test_expired_calendar_is_reported(self, client, setup, fake, mock_db):
        await mock_db.user_connections.update_one({"uid": "ana"}, {"$set": {"status": "expired"}})
        mon = next_monday()
        resp = await client.post(f"{setup['base']}/availability", json={
            "interviewer_uids": ["ana"], "duration_minutes": 30, "timezone": "UTC",
            "start_date": mon.isoformat(), "end_date": mon.isoformat()})
        assert "Microsoft calendar access expired" in resp.json()["unchecked"][0]["reason"]

    async def test_bad_input(self, client, setup):
        mon = next_monday()
        base = {"interviewer_uids": ["ana"], "duration_minutes": 30, "start_date": mon.isoformat(), "end_date": mon.isoformat()}
        assert (await client.post(f"{setup['base']}/availability", json={**base, "timezone": "Mars/Base"})).status_code == 422
        assert (await client.post(f"{setup['base']}/availability", json={**base, "end_date": (mon - timedelta(days=1)).isoformat()})).status_code == 400
        assert (await client.post(f"{setup['base']}/availability", json={**base, "interviewer_uids": ["stranger"]})).status_code == 400


class TestBooking:
    async def test_book_creates_event_emails_and_notifies(self, client, setup, fake, mock_db):
        from app.services import provider_keys
        await mock_db.slack_connections.insert_one({"org_id": setup["org_id"], "bot_token": provider_keys.encrypt("xoxb-test", setup["org_id"]),
                                                    "channel_id": "C0123456"})
        start = at(next_monday(), 14)
        resp = await client.post(setup["base"], json=book_body(start))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        iv = body["interview"]
        assert iv["status"] == "scheduled" and iv["start"] == z(start) and iv["end"] == z(start + timedelta(hours=1))
        assert iv["join_url"] == "https://meet.google.com/abc-defg-hij" and iv["provider"] == "google"

        event = next(r for r in fake.calls("www.googleapis.com", "/events") if r.method == "POST")
        import json
        sent = json.loads(event.content)
        assert {a["email"] for a in sent["attendees"]} == {"tester@example.com", "ana@example.com", "casey@example.com"}
        assert "conferenceData" in sent and event.url.params["sendUpdates"] == "all"
        assert event.headers["authorization"] == "Bearer org-token"

        assert body["email"]["sent"] is True and body["email"]["via"] == "google"
        assert fake.calls("gmail.googleapis.com")
        assert body["slack"]["sent"] is True and body["candidate_status"] == "Interview"
        app_doc = await mock_db.applications.find_one({"candidate_id": "cand-1"})
        assert app_doc["status"] == "Interview"
        # Recorded in the status history that hiring reports read
        assert app_doc["status_history"][-1]["status"] == "Interview"
        stored = await mock_db.interviews.find_one({})
        assert stored["provider_event_id"] == "g-evt" and stored["history"][-1]["action"] == "scheduled"

    async def test_conflict_is_refused(self, client, setup, fake, mock_db):
        start = at(next_monday(), 14)
        fake.busy["ana-token"] = [(start + timedelta(minutes=30), start + timedelta(hours=2))]
        resp = await client.post(setup["base"], json=book_body(start))
        assert resp.status_code == 409 and "Ana Example" in resp.json()["detail"]
        assert not [r for r in fake.calls("www.googleapis.com", "/events") if r.method == "POST"]
        assert await mock_db.interviews.count_documents({}) == 0

    async def test_needs_organizer_calendar_and_future_time(self, client, setup, mock_db):
        assert (await client.post(setup["base"], json=book_body(at(date(2020, 1, 6), 9)))).status_code == 400
        await mock_db.user_connections.delete_many({"uid": "test-user"})
        resp = await client.post(setup["base"], json=book_body(at(next_monday(), 14)))
        assert resp.status_code == 400 and "Settings > Integrations" in resp.json()["detail"]

    async def test_provider_failure_leaves_no_interview(self, client, setup, fake, mock_db):
        from app.services import integrations
        async def boom(*a, **k):
            raise integrations.ProviderError("Google couldn't create the event (HTTP 500).")
        from unittest.mock import patch
        with patch("app.services.scheduling.create_event", boom):
            resp = await client.post(setup["base"], json=book_body(at(next_monday(), 14)))
        assert resp.status_code == 502 and "HTTP 500" in resp.json()["detail"]
        assert await mock_db.interviews.count_documents({}) == 0

    async def test_email_falls_back_to_copyable_text(self, client, setup, fake, mock_db):
        from unittest.mock import AsyncMock, patch
        from app.services import integrations
        with patch("app.services.scheduling.send_mail", AsyncMock(side_effect=integrations.ProviderError("Gmail down"))):
            body = (await client.post(setup["base"], json=book_body(at(next_monday(), 14)))).json()
        email = body["email"]
        assert email["sent"] is False and email["to"] == "casey@example.com"
        assert "Backend Engineer" in email["body"] and "meet.google.com" in email["body"] and "(Europe/London)" in email["body"]


class TestSelfScheduling:
    async def make_link(self, client, setup, slots):
        resp = await client.post(f"{setup['base']}/link", json={
            "interviewer_uids": ["test-user", "ana"], "duration_minutes": 45, "timezone": "UTC",
            "slots": [z(s) for s in slots]})
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def test_link_flow(self, client, anon_client, setup, fake, mock_db):
        mon = next_monday()
        slots = [at(mon, 10), at(mon, 15)]
        out = await self.make_link(client, setup, slots)
        token = urlsplit(out["url"]).path.rsplit("/", 1)[-1]
        assert out["url"].endswith(f"/schedule/{token}") and out["interview"]["status"] == "proposed"
        assert out["email"]["sent"] is True and out["url"] in gmail_text(fake.calls("gmail.googleapis.com")[0])
        stored = await mock_db.interviews.find_one({})
        assert token not in str(stored) and stored["token_hash"]

        page = await anon_client.get(f"/api/public/schedule/{token}")
        assert page.status_code == 200
        data = page.json()
        assert data["slots"] == [z(s) for s in slots] and data["job_title"] == "Backend Engineer"
        assert data["interviewers"] == ["Test User", "Ana Example"]
        text = page.text
        for secret in ("example.com", "cand-1", setup["job_id"], setup["org_id"], "Casey", "+1 555"):
            assert secret not in text

        assert (await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(mon, 11))})).status_code == 400
        picked = await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(slots[1]), "timezone": "Asia/Kolkata"})
        assert picked.status_code == 200, picked.text
        assert picked.json()["status"] == "scheduled" and picked.json()["start"] == z(slots[1])
        assert (await mock_db.interviews.find_one({}))["end"] == (slots[1] + timedelta(minutes=45)).replace(tzinfo=None)
        assert "(Asia/Kolkata)" in gmail_text(fake.calls("gmail.googleapis.com")[-1])

        again = await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(slots[0])})
        assert again.status_code == 409
        assert len([r for r in fake.calls("www.googleapis.com", "/events") if r.method == "POST"]) == 1
        assert (await anon_client.get(f"/api/public/schedule/{token}")).json()["status"] == "scheduled"

    async def test_conflict_on_recheck_removes_slot(self, client, anon_client, setup, fake, mock_db):
        mon = next_monday()
        out = await self.make_link(client, setup, [at(mon, 10), at(mon, 15)])
        token = urlsplit(out["url"]).path.rsplit("/", 1)[-1]
        fake.busy["ana-token"] = [(at(mon, 10), at(mon, 11))]  # Ana booked something meanwhile
        resp = await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(mon, 10))})
        assert resp.status_code == 409
        page = (await anon_client.get(f"/api/public/schedule/{token}")).json()
        assert page["status"] == "open" and page["slots"] == [z(at(mon, 15))]

    async def test_expired_and_unknown_links(self, client, anon_client, setup, fake, mock_db):
        mon = next_monday()
        out = await self.make_link(client, setup, [at(mon, 10)])
        token = urlsplit(out["url"]).path.rsplit("/", 1)[-1]
        await mock_db.interviews.update_one({}, {"$set": {"token_expires_at": datetime.utcnow() - timedelta(minutes=1)}})
        assert (await anon_client.get(f"/api/public/schedule/{token}")).status_code == 410
        assert (await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(mon, 10))})).status_code == 410
        assert (await anon_client.get("/api/public/schedule/" + "x" * 43)).status_code == 404

    async def test_cancelled_link_stops_working(self, client, anon_client, setup, fake):
        out = await self.make_link(client, setup, [at(next_monday(), 10)])
        token = urlsplit(out["url"]).path.rsplit("/", 1)[-1]
        assert (await client.post(f"/api/interviews/{out['interview']['id']}/cancel")).status_code == 200
        assert (await anon_client.get(f"/api/public/schedule/{token}")).status_code == 404

    async def test_public_page_is_rate_limited(self, anon_client, monkeypatch):
        monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "3")
        codes = [(await anon_client.get("/api/public/schedule/" + "y" * 43)).status_code for _ in range(4)]
        assert codes == [404, 404, 404, 429]


class TestRescheduleCancel:
    async def booked(self, client, setup, start):
        return (await client.post(setup["base"], json=book_body(start))).json()["interview"]

    async def test_reschedule_moves_event(self, client, setup, fake, mock_db):
        start = at(next_monday(), 14)
        iv = await self.booked(client, setup, start)
        fake.busy["org-token"] = [(start, start + timedelta(hours=1))]  # its own event doesn't count
        new = start + timedelta(days=1)
        resp = await client.patch(f"/api/interviews/{iv['id']}", json={"start": z(new)})
        assert resp.status_code == 200, resp.text
        assert resp.json()["interview"]["start"] == z(new)
        patch_call = next(r for r in fake.calls("www.googleapis.com", "/events/g-evt") if r.method == "PATCH")
        assert z(new) in patch_call.content.decode()
        assert (await mock_db.interviews.find_one({}))["history"][-1]["action"] == "rescheduled"

    async def test_reschedule_conflict(self, client, setup, fake):
        start = at(next_monday(), 14)
        iv = await self.booked(client, setup, start)
        new = start + timedelta(days=1)
        fake.busy["ana-token"] = [(new, new + timedelta(hours=1))]
        assert (await client.patch(f"/api/interviews/{iv['id']}", json={"start": z(new)})).status_code == 409

    async def test_cancel_deletes_event(self, client, setup, fake, mock_db):
        iv = await self.booked(client, setup, at(next_monday(), 14))
        resp = await client.post(f"/api/interviews/{iv['id']}/cancel")
        assert resp.status_code == 200 and resp.json()["interview"]["status"] == "cancelled"
        assert [r for r in fake.calls("www.googleapis.com", "/events/g-evt") if r.method == "DELETE"]
        assert (await client.post(f"/api/interviews/{iv['id']}/cancel")).status_code == 409
        assert (await client.get("/api/interviews")).json()["interviews"] == []

    async def test_cancel_when_event_already_gone(self, client, setup, fake):
        iv = await self.booked(client, setup, at(next_monday(), 14))
        fake.event_status = 410
        assert (await client.post(f"/api/interviews/{iv['id']}/cancel")).status_code == 200


class TestListAndAccess:
    async def test_list_mine_and_by_job(self, client, setup, fake, mock_db):
        from app.auth import AuthUser
        await client.post(setup["base"], json=book_body(at(next_monday(), 14), interviewer_uids=["ana"]))
        assert len((await client.get("/api/interviews")).json()["interviews"]) == 1
        assert len((await client.get(f"/api/interviews?job_id={setup['job_id']}")).json()["interviews"]) == 1
        assert (await client.get("/api/interviews?job_id=other")).json()["interviews"] == []
        sign_in_as(AuthUser(uid="ben", email="ben@example.com", provider="google.com"))
        assert len((await client.get("/api/interviews")).json()["interviews"]) == 1
        assert (await client.get("/api/interviews?mine=true")).json()["interviews"] == []
        sign_in_as(AuthUser(uid="ana", email="ana@example.com", provider="google.com"))
        assert len((await client.get("/api/interviews?mine=true")).json()["interviews"]) == 1

    async def test_other_workspace_is_404(self, client, setup, fake, mock_db):
        from app.auth import AuthUser
        iv = (await client.post(setup["base"], json=book_body(at(next_monday(), 14)))).json()["interview"]
        sign_in_as(AuthUser(uid="mallory", email="mallory@example.com", provider="google.com"))
        await client.get("/api/integrations/me")  # gets her own workspace
        assert (await client.get("/api/interviews")).json()["interviews"] == []
        assert (await client.patch(f"/api/interviews/{iv['id']}", json={"start": z(at(next_monday(2), 9))})).status_code == 404
        assert (await client.post(f"/api/interviews/{iv['id']}/cancel")).status_code == 404
        mon = next_monday()
        resp = await client.post(f"{setup['base']}/availability", json={
            "interviewer_uids": ["ana"], "duration_minutes": 30, "start_date": mon.isoformat(), "end_date": mon.isoformat()})
        assert resp.status_code == 404
        assert (await client.post(setup["base"], json=book_body(at(mon, 14)))).status_code == 404

    async def test_candidate_must_have_applied(self, client, setup, mock_db, fake):
        other = await create_owned_job(mock_db, owner_uid="someone-else")
        await mock_db.applications.insert_one({"job_id": other, "candidate_id": "theirs"})
        resp = await client.post(f"/api/jobs/{setup['job_id']}/candidates/theirs/interviews", json=book_body(at(next_monday(), 14)))
        assert resp.status_code == 404

    async def test_interviewer_from_another_workspace_is_refused(self, client, setup, mock_db, fake):
        await add_member(mock_db, "other-org", "eve", email="eve@example.com")
        resp = await client.post(setup["base"], json=book_body(at(next_monday(), 14), interviewer_uids=["eve"]))
        assert resp.status_code == 400

    async def test_api_keys_cannot_schedule(self, client, setup):
        from app.auth import AuthUser
        sign_in_as(AuthUser(uid="test-user", provider="api_key", org_id=setup["org_id"]))
        assert (await client.post(setup["base"], json=book_body(at(next_monday(), 14)))).status_code == 403
        mon = next_monday()
        assert (await client.post(f"{setup['base']}/availability", json={
            "interviewer_uids": ["ana"], "start_date": mon.isoformat(), "end_date": mon.isoformat()})).status_code == 403


async def test_roles_limit_scheduling(client, mock_db):
    from datetime import datetime as _dt
    from bson import ObjectId
    from tests.test_rbac import _sign_in_as, _user, _workspace
    org_id, assigned, other = await _workspace(client, mock_db)
    now = _dt.utcnow()
    for job_id in (assigned, other):
        await mock_db.interviews.insert_one({"_id": ObjectId(), "org_id": org_id, "job_id": job_id, "candidate_id": "c",
                                             "status": "scheduled", "start": now, "end": now.replace(year=now.year + 1)})
    body = {"interviewer_uids": ["iv"], "duration_minutes": 30, "timezone": "UTC",
            "start_date": now.date().isoformat(), "end_date": now.date().isoformat()}

    _sign_in_as(_user("iv"))  # interviewer: can't schedule, sees only assigned jobs' interviews
    assert (await client.post(f"/api/jobs/{assigned}/candidates/cand-a/interviews/availability", json=body)).status_code == 403
    assert {i["job_id"] for i in (await client.get("/api/interviews")).json()["interviews"]} == {assigned}

    _sign_in_as(_user("hm"))  # hiring manager: may schedule on assigned jobs only
    listed = (await client.get("/api/interviews")).json()["interviews"]
    assert {i["job_id"] for i in listed} == {assigned}
    assert (await client.post(f"/api/jobs/{other}/candidates/cand-b/interviews/availability", json=body)).status_code == 404


class TestReviewFixes:
    """PR #85 review: unreadable calendars, original connection, deleted jobs, withdraw race, departed members."""

    async def link_token(self, client, setup, slots):
        out = await TestSelfScheduling().make_link(client, setup, slots)
        return out, urlsplit(out["url"]).path.rsplit("/", 1)[-1]

    async def test_unreadable_connected_calendar_blocks_booking(self, client, anon_client, setup, fake, mock_db):
        mon = next_monday()
        out, token = await self.link_token(client, setup, [at(mon, 10)])
        await mock_db.user_connections.update_one({"uid": "ana"}, {"$set": {"status": "expired"}})
        resp = await client.post(setup["base"], json=book_body(at(mon, 14)))
        assert resp.status_code == 502 and "Ana Example" in resp.json()["detail"]
        picked = await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(mon, 10))})
        assert picked.status_code == 502
        assert (await mock_db.interviews.find_one({"_id": __import__("bson").ObjectId(out["interview"]["id"])}))["status"] == "proposed"
        assert not [r for r in fake.calls("www.googleapis.com", "/events") if r.method == "POST"]
        # Ben has no calendar at all: still bookable, as before
        resp = await client.post(setup["base"], json=book_body(at(mon, 14), interviewer_uids=["test-user", "ben"]))
        assert resp.status_code == 200, resp.text

    @pytest.mark.parametrize("uid, token, body", [
        ("test-user", "org-token", {"calendars": {"primary": {"errors": [{"domain": "global", "reason": "internalError"}], "busy": []}}}),
        ("test-user", "org-token", {}),
        ("ana", "ana-token", {"value": [{"scheduleId": "ana@example.com", "error": {"responseCode": "ErrorMailRecipientNotFound"}}]}),
        ("ana", "ana-token", {"value": []}),
    ])
    async def test_calendar_error_inside_a_200_is_not_free(self, client, setup, fake, uid, token, body):
        mon = next_monday()
        fake.unreadable[token] = body
        resp = await client.post(f"{setup['base']}/availability", json={
            "interviewer_uids": [uid], "duration_minutes": 30, "timezone": "UTC",
            "start_date": mon.isoformat(), "end_date": mon.isoformat()})
        assert resp.status_code == 200 and "couldn't read this calendar" in resp.json()["unchecked"][0]["reason"]
        assert resp.json()["checked"] == []
        resp = await client.post(setup["base"], json=book_body(at(mon, 14)))
        assert resp.status_code == 502, resp.text
        assert not [r for r in fake.calls("www.googleapis.com", "/events") if r.method == "POST"]

    async def test_reschedule_and_cancel_use_the_connection_that_made_the_event(self, client, setup, fake, mock_db):
        iv = (await client.post(setup["base"], json=book_body(at(next_monday(), 14)))).json()["interview"]
        assert (await mock_db.interviews.find_one({}))["provider_account"] == "tester@example.com"
        # Organizer reconnects Google with another account: the event isn't in that calendar
        await mock_db.user_connections.update_one({"uid": "test-user"}, {"$set": {"email": "other@example.com"}})
        resp = await client.patch(f"/api/interviews/{iv['id']}", json={"start": z(at(next_monday(), 16))})
        assert resp.status_code == 400
        await mock_db.user_connections.update_one({"uid": "test-user"}, {"$set": {"email": "tester@example.com"}})
        # A Microsoft connection added later is not used for the Google event
        await connect_calendar(mock_db, "test-user", setup["org_id"], provider="microsoft", token="ms-token")
        from app.services import integrations
        conn = await integrations.calendar_connection("test-user", setup["org_id"], "microsoft")
        assert conn["provider"] == "microsoft"
        resp = await client.post(f"/api/interviews/{iv['id']}/cancel")
        assert resp.status_code == 200 and resp.json()["calendar"]["deleted"] is True
        assert [r for r in fake.calls("www.googleapis.com", "/events/g-evt") if r.method == "DELETE"]

    async def test_cancel_after_disconnect_says_the_event_is_left(self, client, setup, fake, mock_db):
        iv = (await client.post(setup["base"], json=book_body(at(next_monday(), 14)))).json()["interview"]
        await mock_db.user_connections.delete_many({"uid": "test-user"})
        resp = await client.post(f"/api/interviews/{iv['id']}/cancel")
        assert resp.status_code == 200
        assert resp.json()["calendar"]["deleted"] is False and "still on" in resp.json()["calendar"]["error"]
        assert (await mock_db.interviews.find_one({}))["history"][-1]["calendar_event_deleted"] is False

    async def test_link_dies_with_its_job(self, client, anon_client, setup, fake, mock_db):
        mon = next_monday()
        out, token = await self.link_token(client, setup, [at(mon, 10)])
        assert (await client.delete(f"/api/jobs/{setup['job_id']}")).status_code == 200
        assert (await anon_client.get(f"/api/public/schedule/{token}")).status_code == 404
        assert (await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(mon, 10))})).status_code == 404
        assert await mock_db.interviews.count_documents({}) == 0  # it held the name and email

    async def test_link_dies_with_the_application(self, client, anon_client, setup, fake, mock_db):
        out, token = await self.link_token(client, setup, [at(next_monday(), 10)])
        await mock_db.applications.delete_many({"candidate_id": "cand-1"})
        assert (await anon_client.get(f"/api/public/schedule/{token}")).status_code == 404

    async def test_withdraw_loses_to_a_pick_in_progress(self, client, setup, fake, mock_db):
        out, _ = await self.link_token(client, setup, [at(next_monday(), 10)])
        from unittest.mock import patch
        from app.routes import scheduling_routes
        real = scheduling_routes._interview

        async def read_then_claimed(interview_id, user):  # the candidate's pick claims it right after our read
            m, iv = await real(interview_id, user)
            await mock_db.interviews.update_one({"_id": iv["_id"]}, {"$set": {"status": "booking",
                                                                              "booking_started_at": datetime.utcnow()}})
            return m, iv
        with patch.object(scheduling_routes, "_interview", read_then_claimed):
            resp = await client.post(f"/api/interviews/{out['interview']['id']}/cancel")
        assert resp.status_code == 409
        assert (await mock_db.interviews.find_one({}))["status"] == "booking"

    async def test_departed_member_connection_stops_working(self, client, anon_client, setup, fake, mock_db):
        from app.services import integrations
        out, token = await self.link_token(client, setup, [at(next_monday(), 10)])
        # Ana's connection: gone once she is removed (and revoked)
        assert (await client.delete("/api/org/members/ana")).status_code == 200
        assert await mock_db.user_connections.count_documents({"uid": "ana"}) == 0
        # The organizer's: unusable as soon as membership ends, even if the row is still there
        await mock_db.org_members.delete_one({"uid": "test-user"})
        assert await integrations.calendar_connection("test-user", setup["org_id"]) is None
        picked = await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(next_monday(), 10))})
        assert picked.status_code == 502
        assert not [r for r in fake.calls("www.googleapis.com", "/events") if r.method == "POST"]


class TestBlindScreening:
    """PR #122 review: while the candidate is masked, scheduling answers carry a delivery status only."""

    async def blind(self, mock_db):
        await mock_db.jobs.update_many({}, {"$set": {"blind_screening": True}})

    @staticmethod
    def assert_no_identity(body):
        text = str(body)
        for secret in ("Casey", "casey@example.com", "Hi ", "Pick a time", "Gmail down", "Composio"):
            assert secret not in text, secret
        assert body["email"]["to"] is None and body["email"]["body"] is None and body["email"]["subject"] is None
        assert body["email"]["error"] is None and body["interview"]["candidate_name"].startswith("Candidate ")

    async def test_link_email_sent(self, client, setup, fake, mock_db):
        await self.blind(mock_db)
        out = await TestSelfScheduling().make_link(client, setup, [at(next_monday(), 10)])
        assert out["email"]["sent"] is True and out["email"]["identity_hidden"] is True
        self.assert_no_identity(out)
        assert "Casey" in gmail_text(fake.calls("gmail.googleapis.com")[0])  # the candidate still gets a personal email

    async def test_link_email_failed(self, client, setup, fake, mock_db):
        from unittest.mock import AsyncMock, patch
        from app.services import integrations
        await self.blind(mock_db)
        with patch("app.services.scheduling.send_mail", AsyncMock(side_effect=integrations.ProviderError("Gmail down"))), \
                patch("app.routes.scheduling_routes.send_email", AsyncMock(return_value="Composio said no")):
            out = await TestSelfScheduling().make_link(client, setup, [at(next_monday(), 10)])
        assert out["email"]["sent"] is False
        self.assert_no_identity(out)

    async def test_booking_reveals_and_is_recorded(self, client, setup, fake, mock_db):
        await self.blind(mock_db)
        body = (await client.post(setup["base"], json=book_body(at(next_monday(), 14)))).json()
        assert body["interview"]["candidate_name"] == "Casey Candidate" and body["email"]["to"] == "casey@example.com"
        revealed = (await mock_db.applications.find_one({}))["identity_revealed"]
        assert revealed["by"] == "test-user" and revealed["reason"] == "Moved to Interview"


class TestStuckBooking:
    """A booking claim never stays stuck: failures release it, and an abandoned one expires (BOOKING_CLAIM_TIMEOUT)."""

    async def claim(self, mock_db, minutes_ago):
        await mock_db.interviews.update_one({}, {"$set": {
            "status": "booking", "booking_started_at": datetime.utcnow() - timedelta(minutes=minutes_ago)}})

    async def test_unexpected_error_before_the_event_releases_the_link(self, client, anon_client, setup, fake, mock_db):
        from unittest.mock import AsyncMock, patch
        mon = next_monday()
        out, token = await TestReviewFixes().link_token(client, setup, [at(mon, 10)])
        with patch("app.services.scheduling.create_event", AsyncMock(side_effect=RuntimeError("boom"))):
            try:
                resp = await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(mon, 10))})
                assert resp.status_code == 500
            except RuntimeError:
                pass
        doc = await mock_db.interviews.find_one({})
        assert doc["status"] == "proposed" and "booking_started_at" not in doc
        assert (await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(mon, 10))})).status_code == 200

    async def test_email_and_slack_failures_keep_the_booking(self, client, anon_client, setup, fake, mock_db):
        from unittest.mock import AsyncMock, patch
        mon = next_monday()
        out, token = await TestReviewFixes().link_token(client, setup, [at(mon, 10)])
        with patch("app.routes.scheduling_routes._deliver_email", AsyncMock(side_effect=RuntimeError("mail"))), \
                patch("app.services.integrations.slack_notify", AsyncMock(side_effect=RuntimeError("slack"))):
            resp = await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(mon, 10))})
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "scheduled" and resp.json()["email_sent"] is False
            doc = await mock_db.interviews.find_one({})
            assert doc["status"] == "scheduled" and doc["provider_event_id"] == "g-evt"
            # Signed-in booking too: the interview and its event stay
            await mock_db.interviews.delete_many({})
            body = (await client.post(setup["base"], json=book_body(at(mon, 14)))).json()
            assert body["interview"]["status"] == "scheduled" and body["email"]["sent"] is False
            assert body["slack"]["sent"] is False
        assert await mock_db.interviews.count_documents({"status": "scheduled"}) == 1
        assert not [r for r in fake.calls("www.googleapis.com", "/events/g-evt") if r.method == "DELETE"]

    async def test_abandoned_claim_can_be_rebooked(self, client, anon_client, setup, fake, mock_db):
        mon = next_monday()
        out, token = await TestReviewFixes().link_token(client, setup, [at(mon, 10)])
        await self.claim(mock_db, minutes_ago=10)
        listed = (await client.get("/api/interviews")).json()["interviews"]
        assert listed[0]["status"] == "proposed" and listed[0]["offered_slots"] == [z(at(mon, 10))]
        resp = await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(mon, 10))})
        assert resp.status_code == 200 and resp.json()["status"] == "scheduled"

    async def test_abandoned_claim_can_be_cancelled(self, client, anon_client, setup, fake, mock_db):
        out, token = await TestReviewFixes().link_token(client, setup, [at(next_monday(), 10)])
        await self.claim(mock_db, minutes_ago=10)
        resp = await client.post(f"/api/interviews/{out['interview']['id']}/cancel")
        assert resp.status_code == 200 and resp.json()["interview"]["status"] == "cancelled"
        assert (await anon_client.get(f"/api/public/schedule/{token}")).status_code == 404

    async def test_fresh_claim_still_blocks(self, client, anon_client, setup, fake, mock_db):
        mon = next_monday()
        out, token = await TestReviewFixes().link_token(client, setup, [at(mon, 10)])
        await self.claim(mock_db, minutes_ago=1)
        assert (await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(mon, 10))})).status_code == 409
        assert (await client.post(f"/api/interviews/{out['interview']['id']}/cancel")).status_code == 409
        assert (await client.get("/api/interviews")).json()["interviews"][0]["status"] == "booking"
        assert (await mock_db.interviews.find_one({}))["status"] == "booking"

    async def test_failed_email_keeps_the_text_to_copy(self, client, setup, fake, mock_db):
        from unittest.mock import AsyncMock, patch
        with patch("app.routes.scheduling_routes._deliver_email", AsyncMock(side_effect=RuntimeError("mail"))):
            email = (await client.post(setup["base"], json=book_body(at(next_monday(), 14)))).json()["email"]
        assert email["sent"] is False and email["error"] == "The email couldn't be sent"
        assert email["to"] == "casey@example.com" and "Backend Engineer" in email["subject"] and email["body"]
        assert "identity_hidden" not in email

    async def test_attempt_that_lost_its_claim_takes_its_event_back(self, client, anon_client, setup, fake, mock_db):
        from unittest.mock import patch
        from app.services import scheduling
        mon = next_monday()
        out, token = await TestReviewFixes().link_token(client, setup, [at(mon, 10)])
        real = scheduling.create_event

        async def slow(*a, **k):  # outlasted the claim: the recruiter cancelled meanwhile
            event = await real(*a, **k)
            await mock_db.interviews.update_one({}, {"$set": {"status": "cancelled"}, "$unset": {"booking_started_at": ""}})
            return event
        with patch("app.services.scheduling.create_event", slow):
            resp = await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(mon, 10))})
        assert resp.status_code == 409
        doc = await mock_db.interviews.find_one({})
        assert doc["status"] == "cancelled" and "provider_event_id" not in doc
        assert [r for r in fake.calls("www.googleapis.com", "/events/g-evt") if r.method == "DELETE"]

    async def test_save_whose_reply_was_lost_keeps_the_event(self, client, anon_client, setup, fake, mock_db):
        from unittest.mock import patch
        mon = next_monday()
        out, token = await TestReviewFixes().link_token(client, setup, [at(mon, 10)])

        class Interviews:  # the scheduled write lands, then the reply is lost
            def __getattr__(self, name):
                return getattr(mock_db.interviews, name)

            async def find_one_and_update(self, q, u, **k):
                doc = await mock_db.interviews.find_one_and_update(q, u, **k)
                if u.get("$set", {}).get("status") == "scheduled":
                    raise RuntimeError("connection reset")
                return doc

        class Db:
            interviews = Interviews()

            def __getattr__(self, name):
                return getattr(mock_db, name)
        with patch("app.routes.scheduling_routes.db", Db()):
            resp = await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(mon, 10))})
        assert resp.status_code == 200 and resp.json()["status"] == "scheduled"
        assert (await mock_db.interviews.find_one({}))["provider_event_id"] == "g-evt"
        assert not [r for r in fake.calls("www.googleapis.com", "/events/g-evt") if r.method == "DELETE"]

    async def test_save_that_failed_takes_the_event_back(self, client, anon_client, setup, fake, mock_db):
        from unittest.mock import patch
        mon = next_monday()
        out, token = await TestReviewFixes().link_token(client, setup, [at(mon, 10)])

        class Interviews:
            def __getattr__(self, name):
                return getattr(mock_db.interviews, name)

            async def find_one_and_update(self, q, u, **k):
                if u.get("$set", {}).get("status") == "scheduled":
                    raise RuntimeError("write failed")
                return await mock_db.interviews.find_one_and_update(q, u, **k)

        class Db:
            interviews = Interviews()

            def __getattr__(self, name):
                return getattr(mock_db, name)
        with patch("app.routes.scheduling_routes.db", Db()):
            try:
                resp = await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(mon, 10))})
                assert resp.status_code == 500
            except RuntimeError:
                pass
        assert (await mock_db.interviews.find_one({}))["status"] == "proposed"
        assert [r for r in fake.calls("www.googleapis.com", "/events/g-evt") if r.method == "DELETE"]


class TestUnsavedEventCleanup:
    """A calendar event a booking couldn't record or delete is kept in calendar_tombstones and retried."""

    async def item(self, mock_db, setup, interview_id, minutes_ago=5, event="g-evt", **extra):
        created = datetime.utcnow() - timedelta(minutes=minutes_ago)
        await mock_db.calendar_tombstones.insert_one({
            "interview_id": str(interview_id), "org_id": setup["org_id"], "organizer_uid": "test-user",
            "provider": "google", "provider_account": "tester@example.com", "provider_event_id": event,
            "reason": "booking_unconfirmed", "attempts": 0, "created_at": created,
            "next_try_at": created + timedelta(minutes=1), **extra})

    def deletes(self, fake):
        return [r for r in fake.calls("www.googleapis.com", "/events/g-evt") if r.method == "DELETE"]

    async def test_failed_take_back_is_recorded(self, client, anon_client, setup, fake, mock_db):
        from unittest.mock import AsyncMock, patch
        from app.services import integrations, scheduling
        mon = next_monday()
        out, token = await TestReviewFixes().link_token(client, setup, [at(mon, 10)])
        real = scheduling.create_event

        async def slow(*a, **k):  # the claim is lost meanwhile, and the provider then refuses the delete
            event = await real(*a, **k)
            await mock_db.interviews.update_one({}, {"$set": {"status": "cancelled"}, "$unset": {"booking_started_at": ""}})
            return event
        with patch("app.services.scheduling.create_event", slow), \
                patch("app.services.scheduling.cancel_event", AsyncMock(side_effect=integrations.ProviderError("HTTP 503"))):
            assert (await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(mon, 10))})).status_code == 409
        item = await mock_db.calendar_tombstones.find_one({})
        assert item["provider_event_id"] == "g-evt" and item["reason"] == "booking_not_saved"
        assert item["interview_id"] == out["interview"]["id"] and item["provider_account"] == "tester@example.com"

    async def test_unconfirmed_save_is_recorded(self, client, anon_client, setup, fake, mock_db):
        from unittest.mock import patch
        mon = next_monday()
        out, token = await TestReviewFixes().link_token(client, setup, [at(mon, 10)])

        class Interviews:  # the save fails, and so does the read that would tell whether it landed
            def __getattr__(self, name):
                return getattr(mock_db.interviews, name)

            async def find_one_and_update(self, q, u, **k):
                if u.get("$set", {}).get("status") == "scheduled":
                    raise RuntimeError("connection reset")
                return await mock_db.interviews.find_one_and_update(q, u, **k)

            async def find_one(self, q, projection=None, **k):
                if projection == {"provider_event_id": 1}:
                    raise RuntimeError("still down")
                return await mock_db.interviews.find_one(q, projection, **k)

        class Db:
            interviews = Interviews()

            def __getattr__(self, name):
                return getattr(mock_db, name)
        with patch("app.routes.scheduling_routes.db", Db()):
            try:
                await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(mon, 10))})
            except RuntimeError:
                pass
        assert not self.deletes(fake)  # not deleted on a guess
        assert (await mock_db.calendar_tombstones.find_one({}))["reason"] == "booking_unconfirmed"

    async def test_sweep_keeps_a_valid_booking(self, client, setup, fake, mock_db):
        from app.services import erasure
        iv = (await client.post(setup["base"], json=book_body(at(next_monday(), 14)))).json()["interview"]
        from bson import ObjectId
        await self.item(mock_db, setup, ObjectId(iv["id"]))
        assert await erasure.retry_unsaved_events() == 0
        assert await mock_db.calendar_tombstones.count_documents({}) == 0 and not self.deletes(fake)

    async def test_sweep_deletes_an_unrecorded_event(self, client, setup, fake, mock_db):
        from bson import ObjectId
        from app.services import erasure
        out = await TestSelfScheduling().make_link(client, setup, [at(next_monday(), 10)])  # proposed, no event
        await self.item(mock_db, setup, ObjectId(out["interview"]["id"]))
        await self.item(mock_db, setup, ObjectId(), minutes_ago=0)  # too new: a write may still land
        assert await erasure.retry_unsaved_events() == 0
        assert len(self.deletes(fake)) == 1
        assert await mock_db.calendar_tombstones.count_documents({}) == 1

    async def test_sweep_keeps_the_item_while_the_delete_fails(self, client, setup, fake, mock_db):
        from bson import ObjectId
        from unittest.mock import AsyncMock, patch
        from app.services import erasure, integrations
        await self.item(mock_db, setup, ObjectId())
        with patch("app.services.scheduling.cancel_event", AsyncMock(side_effect=integrations.ProviderError("HTTP 503"))):
            assert await erasure.retry_unsaved_events() == 1
        item = await mock_db.calendar_tombstones.find_one({})
        assert item["attempts"] == 1 and item["next_try_at"] > datetime.utcnow() + timedelta(minutes=1)
        with patch("app.services.scheduling.cancel_event", AsyncMock(side_effect=integrations.ProviderError("HTTP 503"))):
            assert await erasure.retry_unsaved_events() == 0  # backed off: not due yet

    async def test_failing_backlog_does_not_starve_a_newer_item(self, client, setup, fake, mock_db):
        from bson import ObjectId
        from unittest.mock import patch
        from app.services import erasure, integrations
        for n in range(60):  # older items whose delete keeps failing
            await self.item(mock_db, setup, ObjectId(), minutes_ago=30, event=f"stuck-{n}")
        await self.item(mock_db, setup, ObjectId(), minutes_ago=5, event="g-evt")

        async def cancel(conn, event_id):
            if event_id.startswith("stuck-"):
                raise integrations.ProviderError("HTTP 503")
        with patch("app.services.scheduling.cancel_event", cancel):
            await erasure.retry_unsaved_events()  # first 50 stuck items fail and back off
            await erasure.retry_unsaved_events()  # the rest are due, then the newer one
        assert not await mock_db.calendar_tombstones.find_one({"provider_event_id": "g-evt"})
        assert await mock_db.calendar_tombstones.count_documents({}) == 60

    async def test_item_without_next_try_is_still_swept(self, client, setup, fake, mock_db):
        from bson import ObjectId
        from app.services import erasure
        await self.item(mock_db, setup, ObjectId())
        await mock_db.calendar_tombstones.update_many({}, {"$unset": {"next_try_at": ""}})
        assert await erasure.retry_unsaved_events() == 0
        assert await mock_db.calendar_tombstones.count_documents({}) == 0
