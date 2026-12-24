"""Interview evaluations: one per interviewer, scored by the server."""
from datetime import datetime, timedelta

import pytest

from tests.test_scorecards import _add_member, _sign_in_as

PAIR = {"candidate_id": "c1"}


def ticks(*tags, total=4):
    return {"questions": [{"question_id": 1, "question": "Q1", "total_tags": total, "selected_tags": list(tags)}]}


@pytest.fixture()
async def url(client, mock_db, owned_job_id):
    await mock_db.applications.insert_one({"job_id": owned_job_id, "candidate_id": "c1", "status": "Shortlisted"})
    await mock_db.candidates.insert_one({"candidate_id": "c1", "parsed": {}})
    return f"/api/jobs/{owned_job_id}/candidates/c1/evaluation"


async def test_interviewers_keep_their_own_and_the_score_is_the_average(client, mock_db, owned_job_id, url, test_user):
    ana = await _add_member(client, mock_db, "ana", "Ana", role="interviewer")
    await mock_db.jobs.update_one({}, {"$set": {"team_uids": ["ana"]}})
    assert (await client.post(url, json=ticks("a", "b", "c", "d"))).json()["total_score"] == 100
    _sign_in_as(ana)
    seen = (await client.get(url)).json()
    assert seen["evaluation"] is None and seen["others"][0]["total_score"] is None  # not before giving their own
    assert (await client.post(url, json=ticks("a"))).status_code == 200
    seen = (await client.get(url)).json()
    assert seen["evaluation"]["total_score"] == 25 and seen["others"][0]["total_score"] == 100
    _sign_in_as(test_user)
    await client.post(url, json=ticks("a", "b", "c"))  # replaces only the owner's
    assert await mock_db.evaluations.count_documents(PAIR) == 2
    [row] = (await client.get(f"/api/v1/jobs/{owned_job_id}/candidates")).json()["candidates"]
    assert row["interview_score"] == 50


async def test_the_score_comes_from_the_ticks(client, url, mock_db):
    body = {**ticks("a", "a"), "total_score": 100, "total_selected": 4, "total_possible": 4}
    assert (await client.post(url, json=body)).json()["total_score"] == 25
    assert (await client.post(url, json=ticks())).json()["total_score"] == 0
    assert (await client.post(url, json=ticks("a", "b", total=1))).status_code == 400
    assert (await client.post(url, json={"questions": []})).status_code == 400


async def test_evaluation_from_before_submitters_were_stored(client, mock_db, owned_job_id, url):
    saved = datetime(2026, 6, 1, 10, 0, 0)
    await mock_db.evaluations.insert_one({**PAIR, "job_id": owned_job_id, "total_score": 80, "questions": [], "submitted_at": saved})
    assert (await client.get(url)).json()["others"][0]["name"] == "Interviewer not recorded"
    # A colleague's own evaluation, submitted since, must not hide whose the old one is
    for uid, at in (("test-user", saved + timedelta(milliseconds=40)), ("colleague", saved + timedelta(days=3))):
        await mock_db.audit_events.insert_one({"action": "evaluation.submitted", "actor": {"uid": uid},
                                               "target": {"job_id": owned_job_id, "candidate_id": "c1"}, "at": at})
    await client.post(url, json=ticks("a"))
    assert [e["total_score"] async for e in mock_db.evaluations.find(PAIR)] == [25]
