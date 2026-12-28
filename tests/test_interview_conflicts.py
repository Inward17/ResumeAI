"""Interviews booked in the app: no double booking, no booking for a rejected candidate or closed job,
no interview left behind by a deleted job, and odd dates refused."""
import asyncio
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit

import pytest

from scripts.purge_orphan_candidates import purge_orphans
from tests.test_scheduling import at, next_monday, setup, z  # noqa: F401 (fixture)
from tests.test_user_connections import _env, fake  # noqa: F401 (fixtures)

MON = next_monday()


@pytest.fixture()
async def two(setup, mock_db):
    """A second candidate in the same job."""
    await mock_db.applications.insert_one({"job_id": setup["job_id"], "candidate_id": "cand-2", "status": "Shortlisted"})
    await mock_db.candidates.insert_one({"candidate_id": "cand-2", "parsed": {"personal_info": {
        "full_name": "Robin Second", "email": "robin@example.com"}}})
    return {**setup, "base2": setup["base"].replace("cand-1", "cand-2")}


def body(start, uids=("ben",)):  # Ben has no calendar connected
    return {"interviewer_uids": list(uids), "duration_minutes": 60, "timezone": "UTC", "start": z(start)}


async def token_for(client, base, *slots, uids=("ben",)):
    resp = await client.post(f"{base}/link", json={"interviewer_uids": list(uids), "duration_minutes": 60, "timezone": "UTC",
                                                   "slots": [z(s) for s in slots]})
    assert resp.status_code == 200, resp.text
    return urlsplit(resp.json()["url"]).path.rsplit("/", 1)[-1]


async def test_interviewer_without_a_calendar_is_not_booked_twice(client, two, fake, mock_db):
    assert (await client.post(two["base"], json=body(at(MON, 10)))).status_code == 200
    clash = await client.post(two["base2"], json=body(at(MON, 10, 30)))
    assert clash.status_code == 409 and "Ben Example" in clash.json()["detail"]
    assert (await client.post(two["base2"], json=body(at(MON, 11)))).status_code == 200  # back to back is fine

    slots = (await client.post(f"{two['base']}/availability", json={
        "interviewer_uids": ["ben"], "duration_minutes": 60, "timezone": "UTC", "start_date": MON.isoformat(),
        "end_date": MON.isoformat(), "work_start": "09:00", "work_end": "13:00"})).json()["slots"]
    assert [s["start"] for s in slots] == [z(at(MON, 9)), z(at(MON, 12))]


async def test_two_candidates_picking_the_same_time_at_once(client, anon_client, two, fake, mock_db):
    a, b = await token_for(client, two["base"], at(MON, 10)), await token_for(client, two["base2"], at(MON, 10))
    codes = [r.status_code for r in await asyncio.gather(*(
        anon_client.post(f"/api/public/schedule/{t}", json={"start": z(at(MON, 10))}) for t in (a, b)))]
    assert sorted(codes) == [200, 409]
    assert await mock_db.interviews.count_documents({"status": "scheduled"}) == 1
    assert await mock_db.interviewer_locks.count_documents({}) == 0


async def test_moving_onto_another_interview_is_refused_but_within_its_own_slot_works(client, two, fake):
    first = (await client.post(two["base"], json=body(at(MON, 10)))).json()["interview"]
    await client.post(two["base2"], json=body(at(MON, 12)))
    assert (await client.patch(f"/api/interviews/{first['id']}", json={"start": z(at(MON, 11, 30))})).status_code == 409
    assert (await client.patch(f"/api/interviews/{first['id']}", json={"start": z(at(MON, 10, 30))})).status_code == 200


async def test_a_held_interviewer_blocks_for_a_moment_only(client, two, fake, mock_db, monkeypatch):
    from app.routes import scheduling_routes
    monkeypatch.setattr(scheduling_routes, "LOCK_WAIT_SECONDS", 0)
    lock = {"_id": "ben", "token": "x", "until": datetime.utcnow() + timedelta(seconds=60)}
    await mock_db.interviewer_locks.insert_one(lock)
    assert (await client.post(two["base"], json=body(at(MON, 10)))).status_code == 409
    await mock_db.interviewer_locks.update_one({"_id": "ben"}, {"$set": {"until": datetime.utcnow() - timedelta(seconds=1)}})
    assert (await client.post(two["base"], json=body(at(MON, 10)))).status_code == 200  # left by a crash


@pytest.mark.parametrize("change", ["rejected", "closed"])
async def test_no_booking_once_rejected_or_closed(client, anon_client, two, fake, mock_db, change):
    token = await token_for(client, two["base"], at(MON, 10))
    if change == "rejected":
        await client.put(f"/api/v1/jobs/{two['job_id']}/candidates/cand-1/status", json={"status": "Rejected"})
    else:
        await mock_db.jobs.update_one({}, {"$set": {"status": "Closed", "is_active": False}})
    page = await anon_client.get(f"/api/public/schedule/{token}")
    assert page.status_code == 410 and "reject" not in page.text.lower()
    assert (await anon_client.post(f"/api/public/schedule/{token}", json={"start": z(at(MON, 10))})).status_code == 410
    assert (await client.post(two["base"], json=body(at(MON, 10)))).status_code == 409
    [iv] = (await client.get("/api/interviews")).json()["interviews"]
    assert iv["notes"] == ["The candidate was rejected." if change == "rejected" else "The job is closed."]


async def test_rejecting_says_the_interview_is_still_booked_and_leavers_are_flagged(client, two, fake, mock_db):
    await client.post(two["base"], json=body(at(MON, 10)))
    url = f"/api/v1/jobs/{two['job_id']}/candidates/cand-1/status"
    assert (await client.put(url, json={"status": "Offer"})).json()["interview_still_booked"] is False
    assert (await client.put(url, json={"status": "Rejected"})).json()["interview_still_booked"] is True
    await mock_db.org_members.delete_one({"uid": "ben"})
    [iv] = (await client.get("/api/interviews")).json()["interviews"]
    assert iv["notes"] == ["The candidate was rejected.", "Ben Example is no longer in this workspace."]


async def test_job_with_a_booked_interview_is_not_deleted(client, two, fake, mock_db):
    iv = (await client.post(two["base"], json=body(at(MON, 10)))).json()["interview"]
    refused = await client.delete(f"/api/jobs/{two['job_id']}")
    assert refused.status_code == 409 and "upcoming interviews" in refused.json()["detail"]
    assert await mock_db.jobs.count_documents({}) == 1
    assert (await client.post(f"/api/interviews/{iv['id']}/cancel")).status_code == 200  # the lease was given back
    assert (await client.delete(f"/api/jobs/{two['job_id']}")).status_code == 200
    assert await mock_db.interviews.count_documents({}) == 0


async def test_script_removes_interviews_left_by_deleted_jobs(mock_db):
    now = datetime.utcnow()
    gone = {"org_id": "o1", "job_id": "gone", "candidate_name": "Casey"}
    await mock_db.interviews.insert_many([
        {**gone, "status": "cancelled"},
        {**gone, "status": "scheduled", "end": now - timedelta(days=1)},
        {**gone, "status": "scheduled", "end": now + timedelta(days=1)}])
    await purge_orphans(mock_db, log=lambda *_: None)
    assert await mock_db.interviews.count_documents({}) == 3
    await purge_orphans(mock_db, apply=True, log=lambda *_: None)
    assert await mock_db.interviews.count_documents({}) == 1  # still to come: it can be cancelled in the app


@pytest.mark.parametrize("start", ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:00-05:00", "2099-01-01T10:00:00Z",
                                   "2020-01-01T10:00:00Z"])
async def test_odd_dates_are_refused(client, anon_client, two, fake, start):
    token = await token_for(client, two["base2"], at(MON, 15))
    for resp in (await client.post(two["base"], json={**body(at(MON, 10)), "start": start}),
                 await client.post(f"{two['base']}/link", json={**body(at(MON, 10)), "slots": [start]}),
                 await anon_client.post(f"/api/public/schedule/{token}", json={"start": start})):
        assert resp.status_code == 400, resp.text


async def test_odd_availability_is_refused(client, two, fake):
    base = {"interviewer_uids": ["ben"], "duration_minutes": 60, "timezone": "UTC"}
    for day in (date(1, 1, 1), date(9999, 12, 31)):
        resp = await client.post(f"{two['base']}/availability", json={**base, "start_date": day.isoformat(), "end_date": day.isoformat()})
        assert resp.status_code == 400
    resp = await client.post(f"{two['base']}/availability", json={**base, "start_date": MON.isoformat(), "end_date": MON.isoformat(),
                                                                  "work_start": "09:00+05:00"})
    assert resp.status_code == 422


async def test_public_page_says_when_the_database_is_down(anon_client, monkeypatch):
    from unittest.mock import AsyncMock
    from pymongo.errors import ServerSelectionTimeoutError
    from app.routes import scheduling_routes
    monkeypatch.setattr(scheduling_routes, "_by_token", AsyncMock(side_effect=ServerSelectionTimeoutError("cluster0.example:27017")))
    resp = await anon_client.get("/api/public/schedule/abc")
    assert resp.status_code == 503 and "temporarily unavailable" in resp.json()["detail"]
    assert "cluster0" not in resp.text


@pytest.mark.parametrize("step", ["create", "move"])
async def test_a_booking_slower_than_its_lock_gives_the_time_up(client, two, fake, mock_db, monkeypatch, step):
    """While one booking waits for the calendar, its lock runs out and someone else books the interviewer."""
    from app.services import scheduling
    first = (await client.post(two["base"], json=body(at(MON, 9)))).json()["interview"] if step == "move" else None
    real, moves = getattr(scheduling, f"{step}_event"), []

    async def slow(*args):
        moves.append(args)
        if len(moves) == 1:
            await mock_db.interviewer_locks.update_one({"_id": "ben"}, {"$set": {"token": "someone else"}})
        return await real(*args)
    monkeypatch.setattr(scheduling, f"{step}_event", slow)
    taken_back = []
    real_cancel = scheduling.cancel_event

    async def cancel(conn, event_id):
        taken_back.append(event_id)
        return await real_cancel(conn, event_id)
    monkeypatch.setattr(scheduling, "cancel_event", cancel)

    if step == "create":
        resp = await client.post(two["base"], json=body(at(MON, 10)))
        assert await mock_db.interviews.count_documents({}) == 0 and len(taken_back) == 1
    else:
        resp = await client.patch(f"/api/interviews/{first['id']}", json={"start": z(at(MON, 10))})
        assert len(moves) == 2 and z(moves[1][2]) == z(at(MON, 9))  # the event is put back
        assert (await mock_db.interviews.find_one({}))["start"] == at(MON, 9).replace(tzinfo=None)
    assert resp.status_code == 409 and "took too long" in resp.json()["detail"]
    assert (await mock_db.interviewer_locks.find_one({"_id": "ben"}))["token"] == "someone else"
