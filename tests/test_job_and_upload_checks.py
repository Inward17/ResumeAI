"""Job fields the API accepts, files that aren't one person's resume, and which check a caller may read."""
from types import SimpleNamespace

import pytest

from tests.conftest import create_owned_job

JOB = {"job_title": "Engineer", "job_description": "Build things", "required_skills": ["Python"]}


@pytest.mark.parametrize("change", [
    {"job_title": "   "}, {"job_title": "x" * 201}, {"job_description": "x" * 20001},
    {"required_skills": ["s%d" % i for i in range(101)]}, {"required_skills": ["x" * 101]},
])
async def test_bad_job_fields_refused(client, mock_db, change):
    assert (await client.post("/api/jobs", json={**JOB, **change})).status_code == 422


async def test_salary_order_and_skill_cleanup(client, mock_db):
    assert (await client.post("/api/jobs", json={**JOB, "salary_min": 9, "salary_max": 1})).status_code == 400
    job = (await client.post("/api/jobs", json={**JOB, "required_skills": [" Python ", "", "python", "SQL"], "salary_max": 5})).json()
    assert job["required_skills"] == ["Python", "SQL"]
    assert (await client.put(f"/api/jobs/{job['id']}", json={"salary_min": 6})).status_code == 400  # against the saved maximum
    assert (await client.put(f"/api/jobs/{job['id']}", json={"salary_min": 5})).status_code == 200


async def _parse(monkeypatch, text, *found):
    from app.services import parser
    async def extract(_):
        return SimpleNamespace(extractions=[SimpleNamespace(extraction_class=c, extraction_text=t, attributes={}) for c, t in found])
    monkeypatch.setattr(parser, "_extract_with_retries", extract)
    return await parser.parse_resume(text)


ASHA = [("full_name", "Asha Example"), ("email", "asha@example.com"), ("experience", "Engineer at Acme")]
BEN = [("full_name", "Ben Example"), ("email", "ben@example.com"), ("experience", "Analyst at Beta")]


async def test_file_must_be_one_persons_resume(monkeypatch):
    from app.utils.file_utils import UnreadableDocument
    with pytest.raises(UnreadableDocument, match="look like a resume"):
        await _parse(monkeypatch, "milk\neggs", ("skills", "eggs"))
    sections = "{}\nEXPERIENCE\nx\nEducation:\ny\n"
    with pytest.raises(UnreadableDocument, match="more than one person"):
        await _parse(monkeypatch, sections.format("Asha") + sections.format("Ben"), *ASHA, *BEN)
    # A referee's name and address is not a second resume
    one = await _parse(monkeypatch, sections.format("Asha") + "References\nBen Example, ben@example.com", *ASHA, *BEN[:2])
    assert one["personal_info"]["full_name"] == "Asha Example"


async def test_check_of_another_jobs_resume_is_not_shown(client, mock_db):
    from tests.test_rbac import _sign_in_as, _user
    await client.get("/api/org")
    org_id = (await mock_db.users.find_one({}))["org_id"]
    mine = await create_owned_job(mock_db, org_id=org_id, team_uids=["iv"])
    other = await create_owned_job(mock_db, org_id=org_id)
    await mock_db.org_members.insert_one({"org_id": org_id, "uid": "iv", "role": "interviewer"})
    await mock_db.users.insert_one({"uid": "iv", "org_id": org_id})
    for job, version, at in ((mine, "v1", 1), (other, "v2", 2)):
        await mock_db.applications.insert_one({"job_id": job, "candidate_id": "c1", "resume": {"version": version}})
        await mock_db.verification_data.insert_one({"candidateId": "c1", "resumeVersion": version, "updatedAt": at})
    path = "/api/v1/verification/verification-status/c1"
    assert (await client.get(path)).json()["data"]["resumeVersion"] == "v2"
    _sign_in_as(_user("iv"))
    assert (await client.get(path)).json()["data"]["resumeVersion"] == "v1"


@pytest.mark.parametrize("versioned", [True, False])
async def test_application_without_its_own_resume_reads_the_check_of_the_candidate_record(client, mock_db, versioned):
    from app.services import app_resume
    await client.get("/api/org")
    job = await create_owned_job(mock_db, org_id=(await mock_db.users.find_one({}))["org_id"])
    person = {"candidate_id": "old", "parsed": {"skills": "Python"}}
    await mock_db.candidates.insert_one(dict(person))
    await mock_db.applications.insert_one({"job_id": job, "candidate_id": "old"})
    await mock_db.verification_data.insert_one({"candidateId": "old", "updatedAt": 1,
                                                **({"resumeVersion": app_resume.version(person)} if versioned else {})})
    found = (await client.get("/api/v1/verification/verification-status/old")).json()
    assert found["status"] == "found"


def test_heading_search_is_fast_on_blank_lines():
    import time
    from app.services.parser import _require_one_person
    found = [SimpleNamespace(extraction_class=c, extraction_text=t) for c, t in ASHA + BEN]
    started = time.perf_counter()
    _require_one_person("\n " * 60_000 + "x", found, {"full_name": "Asha Example"})
    assert time.perf_counter() - started < 1  # used to grow with the square of the length
