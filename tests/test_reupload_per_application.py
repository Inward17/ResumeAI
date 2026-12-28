"""
A re-upload of the same person to another job of the workspace must not change what an earlier
application shows or is scored on: each application keeps its own resume (app.services.app_resume).
"""
import copy
import os
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from bson import ObjectId

from app.routes import resume
from app.services import resume_pipeline
from tests.conftest import TEST_USER_UID, create_owned_job
from tests.test_rbac import _sign_in_as, _user


def _resume(skills, email, github):
    return {"personal_info": {"full_name": "Jane Doe", "phone_number": "+1 555-987-6543", "email": email,
                              "github": f"https://github.com/{github}"},
            "skills": skills, "education": ["B.Tech in CS, Northfield Institute, 2021"], "experience": []}


FIRST = _resume("Python, FastAPI", "jane.a@example.com", "jane-first")
SECOND = _resume("Rust, Embedded C", "Jane.A@example.com", "jane-second")


async def _scoring(required_skills, preferred_skills, parsed, github_v2_data, weights=None):
    """Role match from the resume it is given: high for the Python resume, low otherwise."""
    return {"skill_scores": [], "jd_match_score": 9.0 if "Python" in parsed.get("skills", "") else 1.0}


@pytest.fixture(autouse=True)
def _pipeline():
    with patch.object(resume_pipeline, "run_unified_skill_scoring", side_effect=_scoring), \
         patch("app.services.embedding_service.generate_embedding", return_value=[0.0] * 384), \
         patch.object(resume_pipeline.unified_verification_service, "run_unified_verification", AsyncMock(return_value=None)):
        yield


async def _upload(mock_db, job_id, task_id, parsed):
    with open(os.path.join(resume_pipeline.RESUMES_DIR, f"{task_id}.txt"), "w") as f:
        f.write("resume")
    await mock_db.tasks.insert_one({"task_id": task_id, "job_id": job_id, "status": "processing"})
    with patch.object(resume_pipeline, "parse_resume", AsyncMock(return_value=copy.deepcopy(parsed))):
        await resume_pipeline._parse_and_verify(f"{task_id}.txt", task_id, job_id, TEST_USER_UID)
    return (await mock_db.tasks.find_one({"task_id": task_id}))["resolved_candidate_id"]


async def _two_jobs(client, mock_db):
    job_a = await create_owned_job(mock_db, job_title="A")
    job_b = await create_owned_job(mock_db, job_title="B")
    await client.get("/api/org")  # the owner's workspace; the jobs move into it
    org_id = (await mock_db.users.find_one({"uid": TEST_USER_UID}))["org_id"]
    cid = await _upload(mock_db, job_a, "t1", FIRST)
    assert await _upload(mock_db, job_b, "t2", SECOND) == cid  # same person: one candidate record
    return org_id, job_a, job_b, cid


async def _row(client, job_id):
    return (await client.get(f"/api/v1/jobs/{job_id}/candidates")).json()["candidates"][0]


async def test_earlier_job_keeps_its_resume_and_scores(client, mock_db):
    _, job_a, job_b, cid = await _two_jobs(client, mock_db)
    a, b = await _row(client, job_a), await _row(client, job_b)
    assert a["skills"] == ["Python", "FastAPI"] and a["email"] == "jane.a@example.com"
    assert a["github_url"] == "https://github.com/jane-first" and a["filename"] == "t1.txt"
    assert a["jd_match_score"] == 90.0
    assert b["skills"] == ["Rust", "Embedded C"] and b["email"] == "Jane.A@example.com" and b["jd_match_score"] == 10.0
    # The person record holds the latest upload (for matching the next one)
    assert (await mock_db.candidates.find_one({"candidate_id": cid}))["parsed"]["skills"] == "Rust, Embedded C"

    # A Verify run rescores every application on its own resume
    await resume_pipeline.process_verify_task({"task_id": "v1", "resolved_candidate_id": cid, "job_id": job_a})
    assert (await _row(client, job_a))["jd_match_score"] == 90.0
    assert (await _row(client, job_b))["jd_match_score"] == 10.0


async def test_reupload_to_the_same_job_replaces_its_resume(client, mock_db):
    _, job_a, _, _ = await _two_jobs(client, mock_db)
    await _upload(mock_db, job_a, "t3", SECOND)
    assert (await _row(client, job_a))["skills"] == ["Rust", "Embedded C"]


async def test_legacy_application_falls_back_to_candidate(client, mock_db):
    job = await create_owned_job(mock_db)
    await client.get("/api/org")
    await mock_db.candidates.insert_one({"candidate_id": "old", "parsed": FIRST, "filename": "old.pdf"})
    await mock_db.applications.insert_one({"job_id": job, "candidate_id": "old", "status": "Under Review",
                                           "application_date": datetime.utcnow(), "score_details": {}})
    row = await _row(client, job)
    assert row["skills"] == ["Python", "FastAPI"] and row["filename"] == "old.pdf"


async def test_hiring_manager_on_one_job_never_sees_the_other_upload(client, mock_db):
    org_id, job_a, job_b, cid = await _two_jobs(client, mock_db)
    await mock_db.org_members.insert_one({"org_id": org_id, "uid": "hm", "email": "hm@example.com", "role": "hiring_manager"})
    await mock_db.users.insert_one({"uid": "hm", "org_id": org_id})
    assert (await client.put(f"/api/jobs/{job_a}/team", json={"team_uids": ["hm"]})).status_code == 200
    seen = {}

    async def fake_questions(job, candidate, verification, cover_letter):
        seen["questions"] = candidate["parsed"]["skills"]
        return [{"question": "Q"}]

    async def fake_fact_check(candidate_id, user_message, candidate_name, job_id=None):
        from app.services.fact_checker_service import _fetch_candidate_context
        seen["fact"] = (await _fetch_candidate_context(candidate_id, job_id))["candidate"]["parsed"]["skills"]
        return {"response": "ok", "condition": "general_qa", "extracted_query": user_message}

    _sign_in_as(_user("hm"))
    try:
        assert (await client.get(f"/api/v1/jobs/{job_b}/candidates")).status_code == 404
        row = await _row(client, job_a)
        assert row["email"] == "jane.a@example.com" and "Rust" not in str(row)

        with patch("app.routes.interview_questions_routes.generate_interview_questions", side_effect=fake_questions), \
             patch("app.routes.fact_checker_routes.fact_check", side_effect=fake_fact_check):
            assert (await client.get(f"/api/jobs/{job_a}/candidates/{cid}/interview-questions")).status_code == 200
            # Asking for job B's resume is refused; without a job, the caller's own job is used
            r = await client.post(f"/api/fact-checker/{cid}", json={"message": "hi", "job_id": job_b})
            assert r.status_code == 404
            assert (await client.post(f"/api/fact-checker/{cid}", json={"message": "hi"})).status_code == 200
    finally:
        from app.main import app
        from app.auth import get_current_user
        app.dependency_overrides.pop(get_current_user, None)
    assert seen == {"questions": "Python, FastAPI", "fact": "Python, FastAPI"}


async def test_blind_masking_hides_every_uploads_details(client, mock_db):
    org_id, job_a, job_b, cid = await _two_jobs(client, mock_db)
    await mock_db.orgs.update_one({"_id": ObjectId(org_id)}, {"$set": {"blind_screening": True}})
    from app.services import blind
    masker = await blind.masker(job_a, cid)
    assert masker.text("jane.a@example.com jane-first jane-second") == "[hidden] [hidden] [hidden]"
    assert (await _row(client, job_a))["email"] is None


async def test_removal_and_anonymise_clear_the_kept_resume(client, mock_db):
    org_id, job_a, job_b, cid = await _two_jobs(client, mock_db)
    assert (await mock_db.applications.find_one({"job_id": job_a}))["resume"]["parsed"]["skills"] == "Python, FastAPI"
    assert (await client.delete(f"/api/v1/jobs/{job_a}/candidates/{cid}")).status_code == 200
    assert not await mock_db.applications.find_one({"job_id": job_a})

    from app.services import retention
    await retention.anonymise_candidate(job_b, cid, org_id)
    app = await mock_db.applications.find_one({"job_id": job_b})
    assert "resume" not in app and app.get("anonymized_at")
    assert "Rust" not in str(await mock_db.candidates.find_one({"candidate_id": cid}))


async def test_recovered_task_keeps_its_own_upload(client, mock_db):
    """A worker stops after parsing job A's upload; the same person is uploaded to job B; then A's task is
    recovered. A's application must get A's resume, not the candidate record's newer one."""
    job_a = await create_owned_job(mock_db, job_title="A")
    job_b = await create_owned_job(mock_db, job_title="B")
    await client.get("/api/org")
    with open(os.path.join(resume_pipeline.RESUMES_DIR, "t1.txt"), "w") as f:
        f.write("resume")
    await mock_db.tasks.insert_one({"task_id": "t1", "job_id": job_a, "status": "processing"})
    org_id = (await mock_db.users.find_one({"uid": TEST_USER_UID}))["org_id"]
    with patch.object(resume_pipeline, "parse_resume", AsyncMock(return_value=copy.deepcopy(FIRST))):
        cid = await resume_pipeline._parse_and_store("t1.txt", "t1", TEST_USER_UID, org_id)  # then the worker stops
    assert await _upload(mock_db, job_b, "t2", SECOND) == cid

    await resume_pipeline.process_resume_task({"task_id": "t1", "job_id": job_a, "filename": "t1.txt",
                                      "owner_uid": TEST_USER_UID, "resolved_candidate_id": cid})
    a = await _row(client, job_a)
    assert a["skills"] == ["Python", "FastAPI"] and a["jd_match_score"] == 90.0
    # The task holds resume data only until its application has it
    assert not await mock_db.tasks.find_one({"resume_snapshot": {"$exists": True}})


async def test_recovered_old_task_without_a_copy_keeps_the_applications_resume(client, mock_db):
    _, job_a, _, cid = await _two_jobs(client, mock_db)
    # A task from before uploads kept their resume, recovered after job B's upload
    await mock_db.tasks.insert_one({"task_id": "old", "job_id": job_a, "status": "parsed", "resolved_candidate_id": cid})
    await resume_pipeline.process_resume_task({"task_id": "old", "job_id": job_a, "filename": "old.txt",
                                      "owner_uid": TEST_USER_UID, "resolved_candidate_id": cid})
    assert (await mock_db.applications.find_one({"job_id": job_a}))["resume"]["parsed"]["skills"] == "Python, FastAPI"


def _fake_verification(mock_db, credibility):
    """Stands in for the verification service: stores a result per resume version, scored by GitHub handle."""
    from unittest.mock import MagicMock

    async def run(candidate_id, github_username=None, resume_version=None, **_):
        doc = {"candidateId": candidate_id, "resumeVersion": resume_version, "updatedAt": datetime.utcnow(),
               "verificationStatus": {"github": "verified", "checked": github_username},
               "matchScore": {"overallCredibility": credibility[github_username]}}
        await mock_db.verification_data.replace_one({"candidateId": candidate_id, "resumeVersion": resume_version},
                                                    doc, upsert=True)
        result = MagicMock()
        result.matchScore.overallCredibility = doc["matchScore"]["overallCredibility"]
        result.to_mongo_dict.return_value = dict(doc)
        return result
    return patch.object(resume_pipeline.unified_verification_service, "run_unified_verification", side_effect=run)


async def test_verify_from_one_job_leaves_other_resume_versions_alone(client, mock_db):
    credibility = {"jane-first": 80, "jane-second": 40}
    with _fake_verification(mock_db, credibility):
        _, job_a, job_b, cid = await _two_jobs(client, mock_db)
        a, b = await _row(client, job_a), await _row(client, job_b)
        assert (a["verification_score"], a["verification_status"]["checked"]) == (80, "jane-first")
        assert (b["verification_score"], b["verification_status"]["checked"]) == (40, "jane-second")
        assert await mock_db.verification_data.count_documents({}) == 2  # one per resume version

        # Verify started from job A checks A's resume and rescores only A
        credibility["jane-first"] = 95
        await resume_pipeline.process_verify_task({"task_id": "v1", "resolved_candidate_id": cid, "job_id": job_a})
    a, b = await _row(client, job_a), await _row(client, job_b)
    assert (a["verification_score"], a["verification_status"]["checked"]) == (95, "jane-first")
    assert (b["verification_score"], b["verification_status"]["checked"]) == (40, "jane-second")

    # Removing A takes its version's result; removing B (the last application) purges the rest
    assert (await client.delete(f"/api/v1/jobs/{job_a}/candidates/{cid}")).status_code == 200
    left = await mock_db.verification_data.find({}).to_list(None)
    assert [d["verificationStatus"]["checked"] for d in left] == ["jane-second"]
    assert (await client.delete(f"/api/v1/jobs/{job_b}/candidates/{cid}")).status_code == 200
    assert await mock_db.verification_data.count_documents({}) == 0


LEGACY_RESULT = {"verificationStatus": {"github": "verified", "checked": "legacy"}}


async def test_versioned_application_never_shows_a_result_from_before_versions(client, mock_db):
    _, job_a, _, cid = await _two_jobs(client, mock_db)
    await mock_db.verification_data.insert_one({"candidateId": cid, "updatedAt": datetime.utcnow(), **LEGACY_RESULT})
    # A's resume version wasn't checked: "not verified yet", not a result that may be for another upload
    assert (await _row(client, job_a))["verification_status"] is None
    from app.services import app_resume
    app = await mock_db.applications.find_one({"job_id": job_a})
    person = await mock_db.candidates.find_one({"candidate_id": cid})
    assert await app_resume.verification(cid, app_resume.overlay(person, app)) is None
    assert await resume_pipeline._current_verification(cid, app_resume.overlay(person, app)) is None


async def test_application_from_before_copies_still_reads_a_result_from_before_versions(client, mock_db):
    job = await create_owned_job(mock_db)
    await client.get("/api/org")
    await mock_db.candidates.insert_one({"candidate_id": "old", "parsed": FIRST})
    await mock_db.applications.insert_one({"job_id": job, "candidate_id": "old", "status": "Under Review",
                                           "application_date": datetime.utcnow(), "score_details": {}})
    await mock_db.verification_data.insert_one({"candidateId": "old", "updatedAt": datetime.utcnow(), **LEGACY_RESULT})
    assert (await _row(client, job))["verification_status"]["checked"] == "legacy"


EVALUATION = {"questions": [{"question_id": 1, "question": "Q", "total_tags": 10, "selected_tags": list("abcdefghi"), "score": 0.9}],
              "total_score": 90, "total_selected": 9, "total_possible": 10}


async def test_same_name_and_phone_with_another_email_stays_a_separate_candidate(client, mock_db):
    job = await create_owned_job(mock_db)
    await client.get("/api/org")
    first = await _upload(mock_db, job, "p1", FIRST)
    await client.post(f"/api/jobs/{job}/candidates/{first}/evaluation", json=EVALUATION)
    other = _resume("Rust, Embedded C", "someone.else@example.com", "jane-second")
    second = await _upload(mock_db, job, "p2", other)
    assert second != first
    rows = {r["candidate_id"]: r for r in (await client.get(f"/api/v1/jobs/{job}/candidates")).json()["candidates"]}
    assert rows[first]["skills"] == ["Python", "FastAPI"] and rows[first]["interview_score"] == 90
    assert rows[second]["interview_score"] is None and rows[second]["possible_duplicate"] is True
    assert rows[first]["interview_outdated"] is False


async def test_phone_format_or_a_missing_phone_does_not_duplicate_a_person(client, mock_db):
    job = await create_owned_job(mock_db)
    await client.get("/api/org")
    first = await _upload(mock_db, job, "p1", FIRST)
    for n, (name, phone, email) in enumerate([("jane  DOE", "(555) 987-6543", None), ("Jane Doe", None, "jane.a@example.com"),
                                              ("Jane Doe", "15559876543", "JANE.A@example.com")]):
        again = copy.deepcopy(FIRST)
        again["personal_info"].update(full_name=name, phone_number=phone, email=email)
        assert await _upload(mock_db, job, f"q{n}", again) == first
        await _upload(mock_db, job, f"r{n}", FIRST)  # the record holds the latest upload's contact details


async def test_evaluation_is_marked_when_the_resume_changes(client, mock_db):
    job = await create_owned_job(mock_db)
    await client.get("/api/org")
    cid = await _upload(mock_db, job, "p1", FIRST)
    await client.post(f"/api/jobs/{job}/candidates/{cid}/evaluation", json=EVALUATION)
    await _upload(mock_db, job, "p2", FIRST)
    assert (await _row(client, job))["interview_outdated"] is False  # the same resume again
    await _upload(mock_db, job, "p3", SECOND)
    row = await _row(client, job)
    assert row["interview_outdated"] is True and row["interview_score"] == 90


async def test_evaluation_of_an_application_without_its_own_resume_copy_is_marked_too(client, mock_db):
    """Applications from before resume copies show the candidate record, which the next upload replaces."""
    job, other = await create_owned_job(mock_db), await create_owned_job(mock_db)
    await client.get("/api/org")
    cid = await _upload(mock_db, job, "p1", FIRST)
    await client.post(f"/api/jobs/{job}/candidates/{cid}/evaluation", json=EVALUATION)
    await mock_db.applications.update_one({"job_id": job}, {"$unset": {"resume": ""}})
    await _upload(mock_db, job, "p2", FIRST)
    assert (await _row(client, job))["interview_outdated"] is False  # the same resume again
    await mock_db.applications.update_one({"job_id": job}, {"$unset": {"resume": ""}})
    await _upload(mock_db, other, "p3", SECOND)  # even through another job
    assert (await _row(client, job))["interview_outdated"] is True


async def test_no_email_and_two_people_with_that_name_and_phone_is_a_new_record(client, mock_db):
    job = await create_owned_job(mock_db)
    await client.get("/api/org")
    first = await _upload(mock_db, job, "p1", FIRST)
    other, unknown = copy.deepcopy(FIRST), copy.deepcopy(FIRST)
    other["personal_info"]["email"] = "another.jane@example.com"
    unknown["personal_info"]["email"] = None
    second = await _upload(mock_db, job, "p2", other)
    third = await _upload(mock_db, job, "p3", unknown)
    assert len({first, second, third}) == 3
    rows = {r["candidate_id"]: r for r in (await client.get(f"/api/v1/jobs/{job}/candidates")).json()["candidates"]}
    assert rows[third]["possible_duplicate"] is True
