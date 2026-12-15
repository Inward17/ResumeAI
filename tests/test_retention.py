"""
Data retention policies (app.services.retention) and the candidate data export.
"""
import io
import json
import os
import zipfile
from datetime import datetime, timedelta

import pytest
from bson import ObjectId

from tests.conftest import create_owned_job
from tests.test_rbac import _sign_in_as, _user, _workspace

NOW = datetime(2026, 12, 1, 12, 0)
LONG_AGO = NOW - timedelta(days=400)
RECENT = NOW - timedelta(days=30)
POLICY = {"enabled": True, "months": 12, "action": "delete", "statuses": ["Rejected"]}


async def org_of(client, mock_db):
    await client.get("/api/org")
    return (await mock_db.users.find_one({"uid": "test-user"}))["org_id"]


async def set_policy(mock_db, org_id, **changes):
    await mock_db.orgs.update_one({"_id": ObjectId(org_id)}, {"$set": {"retention": {**POLICY, **changes}}})


async def add(db, job_id, cid, org_id, status="Rejected", since=LONG_AGO, files_dir=None):
    """An application that reached ``status`` at ``since``, with the personal data hanging off it."""
    await db.applications.insert_one({
        "job_id": job_id, "candidate_id": cid, "status": status, "application_date": since - timedelta(days=5),
        "updated_at": since, "recruiter_notes": "Call back", "cover_letter": {"text": "Dear team"},
        "interview_questions": {"questions": ["Q"]},
        "status_history": [{"status": "Under Review", "at": since - timedelta(days=5)}, {"status": status, "at": since, "by": "u"}],
        "score_details": {"overall_score": 72, "score_source": "verified", "jd_match_score": 6.5,
                          "skill_matches": [{"skill": "Python", "evidence": "Built X at Acme"}]}})
    await db.candidates.update_one({"candidate_id": cid}, {"$set": {
        "org_id": org_id, "filename": f"{cid}_cv.pdf", "github_username": "casey-example",
        "linkedin_url": "https://www.linkedin.com/in/casey-example", "skills_embedding": [0.1, 0.2],
        "parsed": {"personal_info": {"full_name": "Casey Example", "email": "casey@example.com", "phone_number": "555-0100"},
                   "skills": "Python"}}}, upsert=True)
    await db.verification_data.update_one({"candidateId": cid}, {"$set": {
        "verificationStatus": {"github": "verified", "linkedin": "unverified",
                               "discrepancies": [{"severity": "major", "description": "Casey's title differs"}]},
        "githubData": {"success": True, "redFlags": ["forked repos"], "username": "casey-example"}}}, upsert=True)
    await db.evaluations.insert_one({"job_id": job_id, "candidate_id": cid, "total_score": 70,
                                     "questions": [{"answer": "personal story"}], "submitted_at": since})
    await db.scorecards.insert_one({"job_id": job_id, "candidate_id": cid, "author_uid": "x", "status": "submitted",
                                    "recommendation": "no", "summary": "Casey was vague",
                                    "ratings": [{"competency_id": "c1", "rating": 2, "evidence": "Casey said..."}]})
    if files_dir:
        open(os.path.join(files_dir, f"{cid}_cv.pdf"), "wb").close()


@pytest.fixture()
def resumes_dir():
    from app.routes import resume
    from app.services import resume_pipeline
    return resume_pipeline.RESUMES_DIR


class TestPolicySelection:
    def test_due_date_and_statuses(self):
        from app.services.retention import due
        app = {"status": "Rejected", "status_history": [{"status": "Rejected", "at": datetime(2026, 1, 31)}]}
        assert due(app, {**POLICY, "enabled": False}) is None
        assert due(app, POLICY) == {"action": "delete", "due_at": datetime(2027, 1, 31)}
        assert due({**app, "status": "Hired"}, POLICY) is None
        hired = {"status": "Hired", "status_history": [{"status": "Hired", "at": datetime(2026, 3, 1)}]}
        assert due(hired, {**POLICY, "statuses": ["Rejected", "Hired"], "months": 1})["due_at"] == datetime(2026, 4, 1)
        # Month arithmetic clamps to the month's last day
        assert due(app, {**POLICY, "months": 1})["due_at"] == datetime(2026, 2, 28)
        # Without history for the current status, the last update counts
        assert due({"status": "rejected", "updated_at": datetime(2026, 3, 1)}, POLICY)["due_at"] == datetime(2027, 3, 1)
        # Anonymising twice is pointless
        assert due({**app, "anonymized_at": NOW}, {**POLICY, "action": "anonymise"}) is None

    async def test_only_due_final_applications(self, client, mock_db, owned_job_id):
        from app.services.retention import due_applications
        org_id = await org_of(client, mock_db)
        await add(mock_db, owned_job_id, "old", org_id)
        await add(mock_db, owned_job_id, "recent", org_id, since=RECENT)
        await add(mock_db, owned_job_id, "active", org_id, status="Interview")
        await add(mock_db, owned_job_id, "hired", org_id, status="Hired")
        foreign = await create_owned_job(mock_db, owner_uid="stranger", org_id="other-org")
        await add(mock_db, foreign, "foreign", "other-org")
        assert [a["candidate_id"] for a in await due_applications(org_id, POLICY, NOW)] == ["old"]
        both = {**POLICY, "statuses": ["Rejected", "Hired"]}
        assert sorted(a["candidate_id"] for a in await due_applications(org_id, both, NOW)) == ["hired", "old"]


class TestLease:
    async def test_one_holder_per_interval(self, mock_db):
        from app.services.retention import take_lease
        assert await take_lease(NOW, 3600) is True
        assert await take_lease(NOW + timedelta(minutes=5), 3600) is False  # another instance, same interval
        assert await take_lease(NOW + timedelta(hours=1), 3600) is True  # expired: next interval

    async def test_second_instance_does_nothing(self, client, mock_db, owned_job_id):
        from app.services.retention import run_once
        org_id = await org_of(client, mock_db)
        await set_policy(mock_db, org_id)
        assert await run_once(NOW, 3600) == {org_id: {"removed": 0, "anonymised": 0, "skipped": 0, "failed": 0}}
        await add(mock_db, owned_job_id, "c1", org_id)
        assert await run_once(NOW + timedelta(minutes=1), 3600) is None
        assert await mock_db.applications.count_documents({}) == 1


class TestDeleteRun:
    async def test_removes_due_and_skips_blocked(self, client, mock_db, owned_job_id, resumes_dir):
        from app.services.retention import run_once
        org_id = await org_of(client, mock_db)
        await set_policy(mock_db, org_id)
        await add(mock_db, owned_job_id, "gone", org_id, files_dir=resumes_dir)
        await add(mock_db, owned_job_id, "kept", org_id, since=RECENT)
        await add(mock_db, owned_job_id, "booked", org_id)
        await mock_db.interviews.insert_one({"job_id": owned_job_id, "candidate_id": "booked", "status": "scheduled",
                                             "end": datetime.utcnow() + timedelta(days=2)})
        await add(mock_db, owned_job_id, "screening", org_id)
        await mock_db.tasks.insert_one({"task_id": "t", "job_id": owned_job_id, "resolved_candidate_id": "screening",
                                        "status": "verifying"})

        counts = await run_once(NOW, 3600)
        assert counts[org_id] == {"removed": 1, "anonymised": 0, "skipped": 2, "failed": 0}
        left = sorted(a["candidate_id"] for a in await mock_db.applications.find().to_list(10))
        assert left == ["booked", "kept", "screening"]
        assert await mock_db.candidates.count_documents({"candidate_id": "gone"}) == 0
        assert await mock_db.verification_data.count_documents({"candidateId": "gone"}) == 0
        assert not os.path.exists(os.path.join(resumes_dir, "gone_cv.pdf"))
        org = await mock_db.orgs.find_one({"_id": ObjectId(org_id)})
        assert org["retention_last_run"]["removed"] == 1

    async def test_disabled_policy_does_nothing(self, client, mock_db, owned_job_id):
        from app.services.retention import run_once
        org_id = await org_of(client, mock_db)
        await set_policy(mock_db, org_id, enabled=False)
        await add(mock_db, owned_job_id, "c1", org_id)
        assert await run_once(NOW, 3600) == {}
        assert await mock_db.applications.count_documents({}) == 1

    async def test_removes_the_stored_upload_from_the_database(self, client, mock_db, owned_job_id):
        from app.services.retention import run_once
        org_id = await org_of(client, mock_db)
        await set_policy(mock_db, org_id)
        await add(mock_db, owned_job_id, "gone", org_id)
        await mock_db.upload_files.insert_one({"_id": "gone_cv.pdf", "data": b"%PDF", "size": 4})
        assert (await run_once(NOW, 3600))[org_id]["removed"] == 1
        assert await mock_db.upload_files.count_documents({"_id": "gone_cv.pdf"}) == 0


class TestAnonymise:
    async def test_strips_personal_data_keeps_stats(self, client, mock_db, owned_job_id, resumes_dir):
        from app.services.retention import ANONYMISED_NAME, run_once
        from app.routes.reports import credibility, has_red_flags
        org_id = await org_of(client, mock_db)
        await set_policy(mock_db, org_id, action="anonymise")
        await add(mock_db, owned_job_id, "c1", org_id, files_dir=resumes_dir)
        await mock_db.tasks.insert_one({"task_id": "c1", "job_id": owned_job_id, "status": "done",
                                        "filename": "c1_cv.pdf", "original_filename": "Casey_Example_CV.pdf"})

        assert (await run_once(NOW, 3600))[org_id]["anonymised"] == 1
        app = await mock_db.applications.find_one({"candidate_id": "c1"})
        assert app["status"] == "Rejected" and len(app["status_history"]) == 2 and app["anonymized_at"]
        assert app["score_details"] == {"overall_score": 72, "score_source": "verified", "jd_match_score": 6.5}
        for gone in ("recruiter_notes", "cover_letter", "interview_questions"):
            assert gone not in app
        assert credibility(app["score_details"]) == 72

        cand = await mock_db.candidates.find_one({"candidate_id": "c1"})
        assert cand["parsed"] == {"personal_info": {"full_name": ANONYMISED_NAME}}
        for gone in ("filename", "github_username", "linkedin_url", "skills_embedding"):
            assert gone not in cand
        assert "casey" not in json.dumps(cand, default=str).lower()

        v = await mock_db.verification_data.find_one({"candidateId": "c1"})
        assert "casey" not in json.dumps(v, default=str).lower()
        assert v["verificationStatus"]["github"] == "verified" and has_red_flags(v)

        e = await mock_db.evaluations.find_one({"candidate_id": "c1"})
        assert e["total_score"] == 70 and "questions" not in e
        card = await mock_db.scorecards.find_one({"candidate_id": "c1"})
        assert card["ratings"] == [{"competency_id": "c1", "rating": 2}] and "summary" not in card
        task = await mock_db.tasks.find_one({"task_id": "c1"})
        assert task["status"] == "done" and "filename" not in task and "original_filename" not in task
        assert os.listdir(resumes_dir) == []

        # Already anonymised: the next run leaves it alone
        assert (await run_once(NOW + timedelta(hours=2), 3600))[org_id]["anonymised"] == 0

    async def test_person_kept_while_another_job_needs_them(self, client, mock_db, owned_job_id):
        from app.services.retention import anonymise_candidate
        org_id = await org_of(client, mock_db)
        other = await create_owned_job(mock_db, org_id=org_id)
        await add(mock_db, owned_job_id, "c1", org_id)
        await add(mock_db, other, "c1", org_id, status="Interview")
        r = await anonymise_candidate(owned_job_id, "c1", org_id)
        assert r["candidate_anonymised"] is False
        assert (await mock_db.candidates.find_one({"candidate_id": "c1"}))["parsed"]["personal_info"]["email"]
        assert "cover_letter" in await mock_db.applications.find_one({"job_id": other})


class TestRaces:
    """The run acts on a snapshot; a recruiter may change the candidate (or the policy) in between."""

    @pytest.mark.parametrize("action", ["delete", "anonymise"])
    @pytest.mark.parametrize("when", ["after_scan", "after_recheck"])
    async def test_status_change_after_the_scan_wins(self, client, mock_db, owned_job_id, monkeypatch, action, when):
        from app.auth import AuthUser
        from app.services import retention
        from app.services.status_history import set_status
        org_id = await org_of(client, mock_db)
        await set_policy(mock_db, org_id, action=action)
        await add(mock_db, owned_job_id, "c1", org_id)

        name = "due_applications" if when == "after_scan" else "_still_due"
        real = getattr(retention, name)

        async def then_reopen(*args, **kwargs):
            out = await real(*args, **kwargs)
            await set_status(owned_job_id, "c1", "Under Review", AuthUser(uid="recruiter"), source="human")  # reopened
            return out

        monkeypatch.setattr(retention, name, then_reopen)
        counts = await retention.run_once(NOW, 3600)
        assert counts[org_id]["skipped"] == 1 and counts[org_id]["removed"] == counts[org_id]["anonymised"] == 0
        app = await mock_db.applications.find_one({"candidate_id": "c1"})
        assert app["status"] == "Under Review" and "anonymized_at" not in app and app["cover_letter"]
        assert await mock_db.evaluations.count_documents({"candidate_id": "c1"}) == 1
        assert (await mock_db.candidates.find_one({"candidate_id": "c1"}))["parsed"]["personal_info"]["email"]

    async def test_policy_change_after_the_scan_wins(self, client, mock_db, owned_job_id, monkeypatch):
        from app.services import retention
        org_id = await org_of(client, mock_db)
        await set_policy(mock_db, org_id)
        await add(mock_db, owned_job_id, "c1", org_id)
        real = retention.due_applications

        async def then_change_policy(*args, **kwargs):
            out = await real(*args, **kwargs)
            await set_policy(mock_db, org_id, months=24)  # not due any more
            return out

        monkeypatch.setattr(retention, "due_applications", then_change_policy)
        assert (await retention.run_once(NOW, 3600))[org_id]["skipped"] == 1
        assert await mock_db.applications.count_documents({}) == 1


class TestInterruptedAnonymise:
    async def test_pending_until_cleanup_succeeds_then_retried(self, client, mock_db, owned_job_id, resumes_dir, monkeypatch):
        from app.services.retention import ANONYMISED_NAME, run_once
        org_id = await org_of(client, mock_db)
        await set_policy(mock_db, org_id, action="anonymise")
        await add(mock_db, owned_job_id, "c1", org_id, files_dir=resumes_dir)
        stuck = os.path.join(resumes_dir, "c1_cv.pdf")
        real_remove = os.remove

        def failing_remove(path, *a, **kw):
            if os.path.abspath(path) == os.path.abspath(stuck):
                raise PermissionError("in use")
            return real_remove(path, *a, **kw)

        monkeypatch.setattr(os, "remove", failing_remove)
        assert (await run_once(NOW, 3600))[org_id] == {"removed": 0, "anonymised": 0, "skipped": 0, "failed": 1}
        app = await mock_db.applications.find_one({"candidate_id": "c1"})
        assert "anonymized_at" not in app and app["anonymize_pending"]  # not treated as done
        assert "cover_letter" not in app  # what could be cleaned is
        cand = await mock_db.candidates.find_one({"candidate_id": "c1"})
        assert cand["filename"] == "c1_cv.pdf" and "anonymized_at" not in cand  # kept for the retry
        assert os.path.exists(stuck)

        monkeypatch.setattr(os, "remove", real_remove)
        assert (await run_once(NOW + timedelta(hours=2), 3600))[org_id]["anonymised"] == 1
        app = await mock_db.applications.find_one({"candidate_id": "c1"})
        assert app["anonymized_at"] and "anonymize_pending" not in app
        assert app["status"] == "Rejected" and len(app["status_history"]) == 2
        cand = await mock_db.candidates.find_one({"candidate_id": "c1"})
        assert cand["parsed"] == {"personal_info": {"full_name": ANONYMISED_NAME}} and "filename" not in cand
        assert not os.path.exists(stuck)


class TestPolicyApi:
    async def test_managers_only_and_validation(self, client, mock_db):
        await _workspace(client, mock_db)
        r = await client.get("/api/org/retention")
        assert r.status_code == 200 and r.json()["policy"]["enabled"] is False and r.json()["can_manage"]
        assert (await client.put("/api/org/retention", json={**POLICY, "months": 0})).status_code == 422
        assert (await client.put("/api/org/retention", json={**POLICY, "statuses": ["Interview"]})).status_code == 422
        assert (await client.put("/api/org/retention", json=POLICY)).status_code == 200
        assert (await client.get("/api/org/retention")).json()["policy"] == POLICY
        _sign_in_as(_user("rec"))
        assert (await client.get("/api/org/retention")).json()["can_manage"] is False
        assert (await client.put("/api/org/retention", json={**POLICY, "enabled": False})).status_code == 403
        assert (await client.post("/api/org/retention/preview", json=POLICY)).status_code == 403

    async def test_preview_changes_nothing(self, client, mock_db, owned_job_id):
        org_id = await org_of(client, mock_db)
        await add(mock_db, owned_job_id, "c1", org_id)
        await add(mock_db, owned_job_id, "c2", org_id)
        await mock_db.tasks.insert_one({"task_id": "t", "job_id": owned_job_id, "resolved_candidate_id": "c2", "status": "queued"})
        await add(mock_db, owned_job_id, "c3", org_id, since=datetime.utcnow())
        r = await client.post("/api/org/retention/preview", json={**POLICY, "enabled": False})
        assert r.json() == {"applications": 1, "candidates": 1, "skipped": 1, "action": "delete"}
        assert await mock_db.applications.count_documents({}) == 3

    async def test_dossier_shows_the_date(self, client, mock_db, owned_job_id):
        org_id = await org_of(client, mock_db)
        await add(mock_db, owned_job_id, "c1", org_id, since=datetime(2026, 5, 10))
        await add(mock_db, owned_job_id, "c2", org_id, status="Offer")
        rows = lambda r: {c["candidate_id"]: c for c in r.json()["candidates"]}
        assert rows(await client.get(f"/api/v1/jobs/{owned_job_id}/candidates"))["c1"]["retention"] is None
        await set_policy(mock_db, org_id)
        got = rows(await client.get(f"/api/v1/jobs/{owned_job_id}/candidates"))
        assert got["c1"]["retention"]["action"] == "delete"
        assert got["c1"]["retention"]["due_at"].startswith("2027-05-10")
        assert got["c2"]["retention"] is None and got["c1"]["anonymized"] is False


def export_url(job_id, cid):
    return f"/api/v1/jobs/{job_id}/candidates/{cid}/export"


class TestExport:
    async def test_refused_while_blind_screening_hides_the_identity(self, client, mock_db, owned_job_id):
        org_id = await org_of(client, mock_db)
        await add(mock_db, owned_job_id, "c1", org_id)
        blind_job = await create_owned_job(mock_db, org_id=org_id)
        await add(mock_db, blind_job, "c1", org_id)
        await mock_db.jobs.update_one({"_id": ObjectId(blind_job)}, {"$set": {"blind_screening": True}})
        for job_id in (owned_job_id, blind_job):
            r = await client.get(export_url(job_id, "c1"))
            assert r.status_code == 403 and "Reveal" in r.json()["detail"]
        await mock_db.applications.update_one(
            {"job_id": blind_job, "candidate_id": "c1"}, {"$set": {"identity_revealed": {"by": "u"}}}
        )
        assert (await client.get(export_url(owned_job_id, "c1"))).status_code == 200

    async def test_recorded_in_the_audit_log(self, client, mock_db, owned_job_id):
        from app.services.retention import run_once
        org_id = await org_of(client, mock_db)
        await set_policy(mock_db, org_id)
        assert (await client.put("/api/org/retention", json={**POLICY, "months": 6})).status_code == 200
        await add(mock_db, owned_job_id, "gone", org_id)
        assert (await client.get(export_url(owned_job_id, "gone"))).status_code == 200
        await set_policy(mock_db, org_id)
        assert (await run_once(NOW, 3600))[org_id]["removed"] == 1
        events = {e["action"]: e async for e in mock_db.audit_events.find({"org_id": org_id})}
        assert events["retention.policy_changed"]["details"]["months"] == 6
        assert events["candidate.exported"]["target"]["candidate_id"] == "gone"
        removed = events["candidate.deleted"]
        assert removed["actor"]["type"] == "system" and removed["details"]["reason"] == "retention"
        assert "casey" not in str(removed).lower()  # ids only, no personal data

        await set_policy(mock_db, org_id, action="anonymise")
        await add(mock_db, owned_job_id, "kept", org_id)
        assert (await run_once(NOW + timedelta(hours=1), 3600))[org_id]["anonymised"] == 1
        anonymised = await mock_db.audit_events.find_one({"org_id": org_id, "action": "candidate.anonymised"})
        assert anonymised["actor"]["type"] == "system" and anonymised["details"]["reason"] == "retention"
        assert anonymised["target"] == {"job_id": owned_job_id, "candidate_id": "kept"}
        assert "casey" not in str(anonymised).lower()

    async def test_contents(self, client, mock_db, owned_job_id, resumes_dir):
        org_id = await org_of(client, mock_db)
        await add(mock_db, owned_job_id, "c1", org_id, files_dir=resumes_dir)
        await mock_db.interviews.insert_one({"job_id": owned_job_id, "candidate_id": "c1", "status": "cancelled",
                                             "token_hash": "secret-hash"})
        foreign = await create_owned_job(mock_db, owner_uid="stranger", org_id="other-org")
        await mock_db.applications.insert_one({"job_id": foreign, "candidate_id": "c1", "status": "Hired",
                                               "recruiter_notes": "other workspace"})
        r = await client.get(export_url(owned_job_id, "c1"))
        assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
        assert r.headers["cache-control"] == "no-store"
        z = zipfile.ZipFile(io.BytesIO(r.content))
        assert sorted(z.namelist()) == ["candidate.json", "files/c1_cv.pdf"]
        data = json.loads(z.read("candidate.json"))
        assert data["candidate"]["parsed"]["personal_info"]["email"] == "casey@example.com"
        assert "skills_embedding" not in data["candidate"]
        assert [a["job_id"] for a in data["applications"]] == [owned_job_id]  # not the other workspace's
        assert data["applications"][0]["job_title"] == "Software Engineer"
        assert len(data["verification"]) == 1 and len(data["evaluations"]) == 1 and len(data["scorecards"]) == 1
        assert "token_hash" not in data["interviews"][0]

    @pytest.mark.parametrize("uid,code", [("hm", 403), ("iv", 403), ("rec", 200)])
    async def test_roles(self, client, mock_db, uid, code):
        _, assigned, _ = await _workspace(client, mock_db)
        _sign_in_as(_user(uid))
        assert (await client.get(export_url(assigned, "cand-a"))).status_code == code

    async def test_isolation_and_api_keys(self, client, mock_db, owned_job_id):
        from app.auth import AuthUser
        org_id = await org_of(client, mock_db)
        await add(mock_db, owned_job_id, "c1", org_id)
        foreign = await create_owned_job(mock_db, owner_uid="stranger", org_id="other-org")
        await add(mock_db, foreign, "foreign", "other-org")
        assert (await client.get(export_url(foreign, "foreign"))).status_code == 404
        assert (await client.get(export_url(owned_job_id, "foreign"))).status_code == 404  # not in this job
        _sign_in_as(AuthUser(uid="test-user", provider="api_key", org_id=org_id))
        assert (await client.get(export_url(owned_job_id, "c1"))).status_code == 403


class TestRemovalGuard:
    """Retention goes through the application's removal lease (app.services.erasure), like a manual removal."""

    @pytest.mark.parametrize("action", ["delete", "anonymise"])
    @pytest.mark.parametrize("holder", ["booking", "removal"])
    async def test_skipped_while_the_application_is_busy(self, client, mock_db, owned_job_id, action, holder):
        from app.services import erasure, retention
        org_id = await org_of(client, mock_db)
        await set_policy(mock_db, org_id, action=action)
        await add(mock_db, owned_job_id, "c1", org_id)
        await (erasure.start_booking(owned_job_id, "c1") if holder == "booking"
               else erasure.start_removal(owned_job_id, "c1", "someone"))
        assert (await retention.run_once(NOW, 3600))[org_id]["skipped"] == 1
        app = await mock_db.applications.find_one({"candidate_id": "c1"})
        assert app and app["cover_letter"] and "anonymize_pending" not in app
        assert await mock_db.evaluations.count_documents({"questions": {"$exists": True}}) == 1

    async def test_manual_removal_refused_while_anonymising(self, client, mock_db, owned_job_id, monkeypatch):
        from app.services import retention
        from tests.test_candidate_removal_races import _during
        org_id = await org_of(client, mock_db)
        await set_policy(mock_db, org_id, action="anonymise")
        await add(mock_db, owned_job_id, "c1", org_id)
        seen = _during(monkeypatch, retention, "scrub_records",
                       lambda: client.delete(f"/api/v1/jobs/{owned_job_id}/candidates/c1"))
        assert (await retention.run_once(NOW, 3600))[org_id]["anonymised"] == 1
        assert seen[0].status_code == 409 and "already being removed" in seen[0].json()["detail"]
        app = await mock_db.applications.find_one({"candidate_id": "c1"})
        assert app["anonymized_at"] and "removing" not in app  # done, lease released
        assert (await client.delete(f"/api/v1/jobs/{owned_job_id}/candidates/c1")).status_code == 200

    async def test_evaluation_landing_during_anonymisation_is_stripped(self, client, mock_db, owned_job_id, monkeypatch):
        """An evaluation that passed its check before anonymisation and writes after it keeps no answers."""
        from app.services import erasure, retention
        from tests.test_candidate_removal_races import _during
        org_id = await org_of(client, mock_db)
        await set_policy(mock_db, org_id, action="anonymise")
        await add(mock_db, owned_job_id, "c1", org_id)
        seen = _during(monkeypatch, erasure, "require_active", lambda: retention.run_once(NOW, 3600))
        body = {"candidate_name": "Casey Example", "total_score": 50, "total_selected": 1, "total_possible": 2,
                "questions": [{"question_id": 1, "question": "Q", "total_tags": 2, "selected_tags": ["a"], "score": 0.5}]}
        resp = await client.post(f"/api/jobs/{owned_job_id}/candidates/c1/evaluation", json=body)
        assert seen[0][org_id]["anonymised"] == 1
        assert resp.status_code == 409 and "retention" in resp.json()["detail"]
        ev = await mock_db.evaluations.find_one({"candidate_id": "c1"})
        assert "questions" not in ev and "candidate_name" not in ev and ev["anonymized_at"]
        # Later writes are refused up front
        assert (await client.post(f"/api/jobs/{owned_job_id}/candidates/c1/evaluation", json=body)).status_code == 404

    async def test_removal_with_a_stuck_file_counts_and_queues_it(self, client, mock_db, owned_job_id, resumes_dir, monkeypatch):
        """Same as a manual removal: the records go, the file waits in file_cleanup."""
        from app.services import erasure, retention
        org_id = await org_of(client, mock_db)
        await set_policy(mock_db, org_id)
        await add(mock_db, owned_job_id, "c1", org_id, files_dir=resumes_dir)
        stuck = os.path.abspath(os.path.join(resumes_dir, "c1_cv.pdf"))
        real = erasure._unlink
        monkeypatch.setattr(erasure, "_unlink", lambda p: False if p == stuck else real(p))
        assert (await retention.run_once(NOW, 3600))[org_id]["removed"] == 1
        assert await mock_db.candidates.count_documents({}) == 0 and await mock_db.applications.count_documents({}) == 0
        assert [d["path"] for d in await mock_db.file_cleanup.find().to_list(None)] == [stuck]
        monkeypatch.setattr(erasure, "_unlink", real)
        assert await erasure.retry_file_cleanup() == 0 and not os.path.exists(stuck)

    async def test_anonymising_keeps_calendar_tombstone_and_blocks_later_bookings(self, client, mock_db, owned_job_id):
        from fastapi import HTTPException

        from app.services import erasure, retention

        org_id = await org_of(client, mock_db)
        await set_policy(mock_db, org_id, action="anonymise")
        await add(mock_db, owned_job_id, "c1", org_id)
        pair = {"job_id": owned_job_id, "candidate_id": "c1"}
        await mock_db.interviews.insert_one({
            **pair, "org_id": org_id, "status": "cancelled", "provider_event_id": "event-1",
            "candidate_name": "Casey Example", "history": [{"action": "cancelled", "calendar_event_deleted": False}],
        })

        assert (await retention.run_once(NOW, 3600))[org_id]["anonymised"] == 1
        assert await mock_db.interviews.count_documents(pair) == 0
        tombstone = await mock_db.calendar_tombstones.find_one({"org_id": org_id, "provider_event_id": "event-1"})
        assert tombstone and "candidate_name" not in tombstone and "candidate_id" not in tombstone
        with pytest.raises(HTTPException) as exc:
            await erasure.start_booking(owned_job_id, "c1")
        assert exc.value.status_code == 404
