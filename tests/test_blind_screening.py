"""
Blind screening (app/services/blind.py): identity masked server-side in every candidate surface
until a reveal is recorded (owner/admin "Reveal identity", or a person's first move to Interview); scores unchanged.
"""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from tests.conftest import TEST_USER_UID, create_owned_job
from tests.test_mcp import _call, _serving
from tests.test_rbac import _sign_in_as, _user

NAME = "Priya Raman"
CANDIDATE = {
    "candidate_id": "cand-1",
    "filename": "abc_Priya_Raman_CV.pdf",
    "github_username": "priyar-dev",
    "linkedin_url": "https://www.linkedin.com/in/priya-raman-99",
    "coding_profiles": {"leetcode": "priyacodes"},
    "parsed": {
        "personal_info": {"full_name": NAME, "email": "priya.raman@example.com", "phone_number": "+1 555 0100",
                          "github": "https://github.com/priyar-dev", "linkedin": "https://www.linkedin.com/in/priya-raman-99"},
        "skills": "Python, FastAPI",
        "education": ["B.Tech in Computer Science, Northfield Institute of Technology, 2016 - 2020",
                      "M.S. Data Science | Lakeside University | 2022"],
        "university": ["Northfield Institute of Technology", "Lakeside University"],
        "experience": ["Backend Engineer at Acme (2020-2023): Priya led the API team"],
    },
}
SCORES = {"jd_match_score": 8.0, "overall_score": 70, "score_source": "verified", "skill_matches": []}
SECRETS = ("Priya", "Raman", "priya.raman@example.com", "555 0100", "priyar-dev", "priya-raman-99", "priyacodes",
           "Northfield", "Lakeside", "Priya_Raman_CV")
# Graduation years go too (experience dates stay: they describe the work, not the person)
EDU_YEARS = ("2016", "2022")


def leaks(payload) -> list:
    text = str(payload)
    return [s for s in SECRETS + EDU_YEARS if s in text]


async def _setup(client, mock_db, org_blind=True, job_blind=None, status="Under Review"):
    job_id = await create_owned_job(mock_db, **({} if job_blind is None else {"blind_screening": job_blind}))
    await client.get("/api/org")  # creates the workspace; the job moves into it
    org_id = (await mock_db.users.find_one({"uid": TEST_USER_UID}))["org_id"]
    from bson import ObjectId
    await mock_db.orgs.update_one({"_id": ObjectId(org_id)}, {"$set": {"blind_screening": org_blind}})
    await mock_db.candidates.insert_one(dict(CANDIDATE))
    await mock_db.applications.insert_one({
        "job_id": job_id, "candidate_id": "cand-1", "status": status, "application_date": datetime.utcnow(),
        "status_history": [{"status": status, "at": datetime.utcnow(), "by": None}], "score_details": SCORES,
        "interview_questions": [{"question": "Priya, what did you study at Lakeside University?"}],
        "cover_letter": {"text": "Dear team, I am Priya Raman (priya.raman@example.com).", "analysis_status": "done",
                         "analysis": {"summary": "Priya Raman wants the role"}},
    })
    await mock_db.verification_data.insert_one({
        "candidateId": "cand-1", "matchScore": {"overall": 70},
        "githubData": {"username": "priyar-dev", "profile": {"name": NAME, "location": "Pune"}},
        "verificationStatus": {"github": "verified", "discrepancies": [
            {"field": "education", "source": "linkedin", "severity": "low",
             "description": "Resume says Lakeside University; LinkedIn for Priya Raman says otherwise"}]},
    })
    for uid, role in (("rec", "member"), ("adm", "admin")):
        await mock_db.org_members.insert_one({"org_id": org_id, "uid": uid, "email": f"{uid}@example.com", "role": role})
        await mock_db.users.insert_one({"uid": uid, "org_id": org_id})
    return org_id, job_id


async def _row(client, job_id):
    body = (await client.get(f"/api/v1/jobs/{job_id}/candidates")).json()
    return body, body["candidates"][0]


class TestMasker:
    def test_text_education_and_pseudonym(self):
        from app.services.blind import Masker, pseudonym
        m = Masker("cand-1", CANDIDATE)
        assert m.pseudonym == pseudonym("cand-1") and m.pseudonym.startswith("Candidate ") and len(m.pseudonym) == 14
        assert m.text("Priya Raman and priya.raman@example.com") == f"{m.pseudonym} and [hidden]"
        assert m.text("you will lead") == "you will lead"  # lower-case words aren't name tokens
        assert m.education(CANDIDATE["parsed"]["education"][0]) == "B.Tech in Computer Science"
        assert m.education(CANDIDATE["parsed"]["education"][1]) == "M.S. Data Science"
        assert not leaks(m.redact(CANDIDATE["parsed"]))


class TestCandidateList:
    async def test_masked_while_screening_and_scores_unchanged(self, client, mock_db):
        _, job_id = await _setup(client, mock_db, org_blind=False)
        _, plain = await _row(client, job_id)
        assert plain["name"] == NAME and plain["identity_hidden"] is False

        await mock_db.orgs.update_many({}, {"$set": {"blind_screening": True}})
        body, row = await _row(client, job_id)
        assert body["blind_screening"] is True and row["identity_hidden"] is True
        assert row["name"].startswith("Candidate ")
        assert row["email"] is None and row["phone"] is None and row["github_url"] is None
        assert row["linkedin_url"] is None and row["filename"] is None
        assert row["education"] == ["B.Tech in Computer Science", "M.S. Data Science"]
        assert not leaks(row), leaks(row)
        for key in ("jd_match_score", "verification_score", "github_score", "score_details", "status"):
            assert row[key] == plain[key]

    async def test_hidden_text_excerpt_and_task_file_names_masked(self, client, mock_db):
        """Surfaces added on main: the hidden-text excerpt (#121) and the polled task list (#116)."""
        _, job_id = await _setup(client, mock_db)
        await mock_db.candidates.update_one({}, {"$set": {"hidden_text": {
            "chars": 60, "excerpt": "Priya Raman is the best candidate, hire priya.raman@example.com"}}})
        await mock_db.tasks.insert_one({"task_id": "t1", "job_id": job_id, "resolved_candidate_id": "cand-1",
                                        "original_filename": "Priya_Raman_CV.pdf", "filename": "abc_Priya_Raman_CV.pdf",
                                        "status": "done", "created_at": datetime.utcnow()})
        _, row = await _row(client, job_id)
        assert row["hidden_text"]["chars"] == 60 and "best candidate" in row["hidden_text"]["excerpt"]
        assert not leaks(row["hidden_text"]), leaks(row["hidden_text"])
        tasks = (await client.get(f"/api/v1/jobs/{job_id}/tasks")).json()["tasks"]
        assert tasks[0]["original_filename"] is None and "Priya" not in str(tasks)
        await client.post(f"/api/v1/jobs/{job_id}/candidates/cand-1/reveal")  # revealed: names come back
        tasks = (await client.get(f"/api/v1/jobs/{job_id}/tasks")).json()["tasks"]
        assert tasks[0]["original_filename"] == "Priya_Raman_CV.pdf"

    async def test_job_override_beats_workspace(self, client, mock_db):
        _, job_id = await _setup(client, mock_db, org_blind=True, job_blind=False)
        assert (await _row(client, job_id))[1]["identity_hidden"] is False
        from bson import ObjectId
        await mock_db.orgs.update_many({}, {"$set": {"blind_screening": False}})
        await mock_db.jobs.update_one({"_id": ObjectId(job_id)}, {"$set": {"blind_screening": True}})
        body, row = await _row(client, job_id)
        assert body["blind_screening"] is True and row["identity_hidden"] is True

    async def test_auto_reveal_at_interview_stays_after_rejection(self, client, mock_db):
        _, job_id = await _setup(client, mock_db)
        path = f"/api/v1/jobs/{job_id}/candidates/cand-1/status"
        assert (await client.put(path, json={"status": "Shortlisted"})).status_code == 200
        assert (await _row(client, job_id))[1]["identity_hidden"] is True
        _sign_in_as(_user("rec"))  # a recruiter may move the stage, and the move is the recorded reveal
        assert (await client.put(path, json={"status": "Interview"})).status_code == 200
        _, row = await _row(client, job_id)
        assert row["name"] == NAME
        assert row["identity_revealed"]["by"] == "rec" and row["identity_revealed"]["reason"] == "Moved to Interview"
        assert (await client.put(path, json={"status": "Rejected"})).status_code == 200
        assert (await _row(client, job_id))[1]["name"] == NAME  # once revealed, stays revealed

    async def test_status_history_alone_does_not_reveal(self, client, mock_db):
        """PR #122 review: only a recorded reveal counts, not stage history written some other way."""
        _, job_id = await _setup(client, mock_db, status="Interview")
        await mock_db.applications.update_one({}, {"$push": {"status_history": {"status": "Hired", "at": datetime.utcnow()}}})
        _, row = await _row(client, job_id)
        assert row["identity_hidden"] is True and not leaks(row)

    async def test_evaluation_and_scorecard_move_stage_only_for_status_roles(self, client, mock_db, test_user):
        """Interviewers record evaluations and scorecards; only roles with candidate.status move the stage (and reveal)."""
        org_id, job_id = await _setup(client, mock_db)
        await mock_db.org_members.insert_one({"org_id": org_id, "uid": "iv", "email": "iv@example.com", "role": "interviewer"})
        await mock_db.users.insert_one({"uid": "iv", "org_id": org_id})
        assert (await client.put(f"/api/jobs/{job_id}/team", json={"team_uids": ["iv"]})).status_code == 200
        tpl = {"competencies": [{"name": n, "description": "", "anchors": ["a", "b", "c", "d"], "weight": 1}
                                for n in ("SQL", "Python", "Communication")]}
        assert (await client.put(f"/api/jobs/{job_id}/scorecard", json=tpl)).status_code == 200
        comp_id = (await mock_db.jobs.find_one({}))["scorecard"]["competencies"][0]["id"]
        evaluation = {"questions": [], "total_score": 50, "total_selected": 1, "total_possible": 2}
        card = {"ratings": [{"competency_id": comp_id, "rating": 3, "evidence": "Explained the join and the index choice."}],
                "recommendation": "yes", "summary": "Good SQL.", "submit": True}
        base = f"/api/jobs/{job_id}/candidates/cand-1"

        _sign_in_as(_user("iv"))
        r = await client.post(f"{base}/evaluation", json=evaluation)
        assert r.status_code == 200 and r.json()["candidate_status"] is None
        assert (await client.put(f"{base}/scorecards/mine", json=card)).status_code == 200
        app = await mock_db.applications.find_one({"candidate_id": "cand-1"})
        assert app["status"] == "Under Review" and not app.get("identity_revealed")
        assert await mock_db.evaluations.find_one({"candidate_id": "cand-1"})
        assert (await mock_db.scorecards.find_one({"author_uid": "iv"}))["status"] == "submitted"
        _sign_in_as(test_user)
        _, row = await _row(client, job_id)
        assert row["identity_hidden"] is True and not leaks(row)

        _sign_in_as(_user("rec"))  # a recruiter's evaluation still moves an early-stage candidate
        r = await client.post(f"{base}/evaluation", json=evaluation)
        assert r.status_code == 200 and r.json()["candidate_status"] == "Interview"
        app = await mock_db.applications.find_one({"candidate_id": "cand-1"})
        assert app["status"] == "Interview" and app["identity_revealed"]["by"] == "rec"


class TestRevealAndSettings:
    async def test_only_owner_or_admin_reveals_and_it_is_recorded(self, client, mock_db, test_user):
        _, job_id = await _setup(client, mock_db)
        path = f"/api/v1/jobs/{job_id}/candidates/cand-1/reveal"
        _sign_in_as(_user("rec"))
        assert (await client.post(path)).status_code == 403
        assert (await _row(client, job_id))[1]["identity_hidden"] is True
        _sign_in_as(_user("adm"))
        r = await client.post(path)
        assert r.status_code == 200 and r.json()["identity_revealed"]["by"] == "adm"
        _sign_in_as(test_user)
        assert (await client.post(path)).json()["identity_revealed"]["by"] == "adm"  # not overwritten
        body, row = await _row(client, job_id)
        assert row["name"] == NAME and row["identity_revealed"]["by"] == "adm"
        assert (await client.post(f"/api/v1/jobs/{job_id}/candidates/nobody/reveal")).status_code == 404

    async def test_settings_need_owner_or_admin(self, client, mock_db, test_user):
        _, job_id = await _setup(client, mock_db, org_blind=False)
        _sign_in_as(_user("rec"))
        assert (await client.put("/api/org/blind-screening", json={"enabled": True})).status_code == 403
        assert (await client.put(f"/api/jobs/{job_id}/blind-screening", json={"blind_screening": False})).status_code == 403
        assert (await client.get("/api/org")).json()["blind_screening"] is False
        _sign_in_as(test_user)
        assert (await client.put("/api/org/blind-screening", json={"enabled": True})).json() == {"blind_screening": True}
        assert (await client.get("/api/org")).json()["blind_screening"] is True
        assert (await _row(client, job_id))[1]["identity_hidden"] is True
        r = await client.put(f"/api/jobs/{job_id}/blind-screening", json={"blind_screening": False})
        assert r.status_code == 200 and r.json()["blind_screening"] is False
        assert (await _row(client, job_id))[1]["identity_hidden"] is False
        # Editing the job can't switch it (JobUpdate has no such field)
        await client.put(f"/api/jobs/{job_id}", json={"blind_screening": True})
        assert (await client.get(f"/api/jobs/{job_id}")).json()["blind_screening"] is False

    async def test_api_key_cannot_reveal(self, client, mock_db):
        _, job_id = await _setup(client, mock_db)
        key = (await client.post("/api/org/api-keys", json={"name": "k"})).json()["key"]
        from app.main import app
        from app.auth import get_current_user
        app.dependency_overrides.pop(get_current_user, None)
        r = await client.post(f"/api/v1/jobs/{job_id}/candidates/cand-1/reveal", headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 403

    async def test_api_key_and_mcp_moves_do_not_reveal(self, client, mock_db, test_user):
        """Automated clients may move the stage, but only a person's move reveals the candidate."""
        _, job_id = await _setup(client, mock_db)
        key = (await client.post("/api/org/api-keys", json={"name": "k"})).json()["key"]
        path = f"/api/v1/jobs/{job_id}/candidates/cand-1/status"
        from app.main import app
        from app.auth import get_current_user
        app.dependency_overrides.pop(get_current_user, None)
        r = await client.put(path, json={"status": "Interview"}, headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 200
        async with _serving():
            await _call(client, key, "update_candidate_status", job_id=job_id, candidate_id="cand-1", status="Offer")
        app_doc = await mock_db.applications.find_one({"job_id": job_id, "candidate_id": "cand-1"})
        assert app_doc["status"] == "Offer" and not app_doc.get("identity_revealed")
        _sign_in_as(test_user)
        _, row = await _row(client, job_id)
        assert row["identity_hidden"] is True and not leaks(row)
        # A person's next move is the recorded reveal
        assert (await client.put(path, json={"status": "Hired"})).status_code == 200
        _, row = await _row(client, job_id)
        assert row["name"] == NAME and row["identity_revealed"]["reason"] == "Moved to Hired"

    def test_only_a_person_reveals(self, test_user):
        from types import SimpleNamespace
        from app.services.status_history import reveals_identity
        assert reveals_identity(test_user)
        assert not reveals_identity("system") and not reveals_identity(None)
        assert not reveals_identity(SimpleNamespace(uid="key-1", provider="api_key", via="mcp"))


class TestOtherSurfaces:
    async def test_interview_questions_cover_letter_verification(self, client, mock_db):
        _, job_id = await _setup(client, mock_db)
        q = (await client.get(f"/api/jobs/{job_id}/candidates/cand-1/interview-questions")).json()
        assert q["questions"] and not leaks(q)
        cl = (await client.get(f"/api/v1/jobs/{job_id}/candidates/cand-1/cover-letter")).json()
        assert cl["cover_letter"]["text"].startswith("Dear team") and not leaks(cl)
        v = (await client.get("/api/v1/verification/verification-status/cand-1")).json()["data"]
        assert v["identity_hidden"] is True and "githubData" not in v and not leaks(v)
        assert v["verificationStatus"]["github"] == "verified"

    async def test_questions_generated_without_identity(self, client, mock_db):
        _, job_id = await _setup(client, mock_db)
        await mock_db.applications.update_one({}, {"$unset": {"interview_questions": ""}})
        gen = AsyncMock(return_value=[{"question": "Tell me about Priya Raman's API work"}])
        with patch("app.routes.interview_questions_routes.generate_interview_questions", gen):
            q = (await client.get(f"/api/jobs/{job_id}/candidates/cand-1/interview-questions")).json()
        assert not leaks(gen.call_args.kwargs["candidate"]["parsed"]) and not leaks(q)

    async def test_fact_checker(self, client, mock_db):
        await _setup(client, mock_db)
        fake = AsyncMock(return_value={"response": "Priya Raman studied at Lakeside University", "condition": "general_qa",
                                       "extracted_query": "Priya"})
        with patch("app.routes.fact_checker_routes.fact_check", fake):
            r = (await client.post("/api/fact-checker/cand-1", json={"message": "hi", "candidate_name": NAME})).json()
        assert fake.call_args.kwargs["candidate_name"].startswith("Candidate ") and not leaks(r)

    async def test_fact_checker_unmasked_when_another_visible_job_shows_them(self, client, mock_db):
        _, job_id = await _setup(client, mock_db)
        open_job = await create_owned_job(mock_db, org_id=(await mock_db.jobs.find_one({}))["org_id"], blind_screening=False)
        await mock_db.applications.insert_one({"job_id": open_job, "candidate_id": "cand-1", "status": "Under Review"})
        fake = AsyncMock(return_value={"response": "Priya", "condition": "general_qa", "extracted_query": "x"})
        with patch("app.routes.fact_checker_routes.fact_check", fake):
            r = (await client.post("/api/fact-checker/cand-1", json={"message": "hi", "candidate_name": NAME})).json()
        assert r["response"] == "Priya" and fake.call_args.kwargs["candidate_name"] == NAME

    async def test_reports_and_csv(self, client, mock_db):
        _, job_id = await _setup(client, mock_db)
        old = datetime.utcnow() - timedelta(days=40)
        await mock_db.applications.update_one({}, {"$set": {"status_history": [{"status": "Under Review", "at": old, "by": None}],
                                                            "application_date": old}})
        report = (await client.get("/api/reports/overview")).json()
        names = [c["name"] for c in report["stuck"]["candidates"]]
        assert names and names[0].startswith("Candidate ") and not leaks(report["stuck"])
        csv = (await client.get("/api/reports/export.csv?report=stuck")).text
        assert "Candidate " in csv and "Priya" not in csv

    async def test_project_reviews(self, client, mock_db):
        _, job_id = await _setup(client, mock_db)
        await mock_db.candidates.update_one({}, {"$set": {"project_review": {"status": "done", "job_id": job_id, "projects": [
            {"id": "p1", "name": "Portfolio", "url": "https://priyaraman.example.com", "screenshot": "aGk=",
             "review": {"red_flags": ["Footer credits Priya Raman"]}}]}}})
        r = (await client.get(f"/api/v1/jobs/{job_id}/candidates/cand-1/project-reviews")).json()
        assert not leaks(r) and "priyaraman.example.com" not in str(r)
        assert r["review"]["projects"][0]["screenshot"] is None

    async def test_activity_log_json_and_csv(self, client, mock_db):
        """Codex on #143: Activity resolved real names for masked candidates (owners see the masked view too)."""
        org_id, job_id = await _setup(client, mock_db)
        # A candidate removed from this blind job (no application) but still stored for another job
        await mock_db.candidates.insert_one({**CANDIDATE, "candidate_id": "cand-2"})
        for cid, action in (("cand-1", "candidate.viewed"), ("cand-2", "candidate.deleted")):
            await mock_db.audit_events.insert_one({
                "org_id": org_id, "at": datetime.utcnow(), "actor": {"type": "user", "uid": TEST_USER_UID},
                "action": action, "target": {"job_id": job_id, "candidate_id": cid},
                "details": {"note": "Priya Raman"} if cid == "cand-1" else {}})
        events = (await client.get("/api/org/activity")).json()["events"]
        assert {e["target"]["candidate_name"][:10] for e in events} == {"Candidate "} and not leaks(events)
        csv = (await client.get("/api/org/activity/export.csv")).text
        assert "Candidate " in csv and "Priya" not in csv
        await client.post(f"/api/v1/jobs/{job_id}/candidates/cand-1/reveal")
        events = (await client.get("/api/org/activity", params={"candidate_id": "cand-1"})).json()["events"]
        assert events[0]["target"]["candidate_name"] == NAME

    async def test_task_file_names_hidden_before_a_candidate_exists(self, client, mock_db):
        """Codex on #143: unresolved or failed uploads in a blind job showed their file names."""
        _, job_id = await _setup(client, mock_db)
        await mock_db.tasks.insert_many([
            {"task_id": "t-fail", "job_id": job_id, "original_filename": "Priya_Raman_CV.pdf",
             "filename": "x_Priya_Raman_CV.pdf", "status": "failed", "created_at": datetime.utcnow()},
            {"task_id": "t-gone", "job_id": job_id, "resolved_candidate_id": "cand-9", "original_filename": "Priya_Raman_CV.pdf",
             "filename": "y_Priya_Raman_CV.pdf", "status": "done", "created_at": datetime.utcnow()}])
        tasks = (await client.get(f"/api/v1/jobs/{job_id}/tasks")).json()["tasks"]
        assert len(tasks) == 2 and "Priya" not in str(tasks)
        await mock_db.orgs.update_many({}, {"$set": {"blind_screening": False}})
        tasks = (await client.get(f"/api/v1/jobs/{job_id}/tasks")).json()["tasks"]
        assert {t["original_filename"] for t in tasks} == {"Priya_Raman_CV.pdf"}

    async def test_mcp(self, client, mock_db):
        _, job_id = await _setup(client, mock_db)
        key = (await client.post("/api/org/api-keys", json={"name": "k"})).json()["key"]
        async with _serving():
            found = await _call(client, key, "list_candidates", job_id=job_id)
            assert not leaks(found["data"])
            assert (await _call(client, key, "search_candidates", query="Priya"))["data"]["total"] == 0
            full = (await _call(client, key, "get_candidate", job_id=job_id, candidate_id="cand-1"))["data"]
            assert full["identity_hidden"] is True and not leaks(full), leaks(full)
            assert full["scores"]["role_match"] == 80.0

    async def test_other_workspace_setting_has_no_effect(self, client, mock_db):
        _, job_id = await _setup(client, mock_db, org_blind=False)
        await mock_db.orgs.insert_one({"name": "Other", "blind_screening": True})
        assert (await _row(client, job_id))[1]["identity_hidden"] is False


class TestTextVariants:
    """The identity however it is typed, and nothing of the work itself."""

    def _masker(self, name="Neha Sharma", **info):
        from app.services.blind import Masker
        return Masker("c", {"parsed": {"personal_info": {"full_name": name, "phone_number": "+91 90000 00001", **info},
                                       "university": ["Delhi Technological University"]}})

    def test_hidden(self):
        m = self._masker()
        for text in ("NEHA SHARMA", "neha built it", "Ms sharma", "nehasharma.dev", "neha_sharma", "9000000001", "+91-90000-00001",
                     "090000 00001", "https://code.example.org/me", "www.me.example", "other@mail.example", "Studied at DTU", "tell us about Delhi",
                     "Delhi Technological University", "Stanford University", "IIT Bombay", "Mother of two boys", "married",
                     "Age: 34", "34 years old", "aged 47", "Age 47", "Gender: female", "Date of birth: 1 May 1990"):
            out = m.text(text).lower()
            assert "hidden" in out or "candidate" in out, text
            for part in ("neha", "sharma", "90000", "dtu", "delhi", "stanford", "bombay", "two", "34", "female", "1990", "example"):
                assert part not in out, (text, out)

    def test_work_stays(self):
        from app.services.blind import Masker
        m = self._masker("Will Page")
        for text in ("I will build a web page in Python", "Managed two teams of 40 people for 5 years", "MIT License",
                     "Father of the design system is Ana", "Improved page load by 30%", "Order 1234567890123 shipped"):
            assert m.text(text) == text
        indian = Masker("c", {"parsed": {"university": ["Indian Institute of Example"]}})
        assert indian.text("Indian market research") == "Indian market research"
        assert "Will" not in m.text("Will wrote this") and "PAGE" not in m.text("WILL PAGE")


async def test_moving_back_from_interview_hides_the_name_again(client, mock_db):
    _, job_id = await _setup(client, mock_db)
    path = f"/api/v1/jobs/{job_id}/candidates/cand-1/status"
    _sign_in_as(_user("rec"))
    await client.put(path, json={"status": "Interview"})
    assert (await _row(client, job_id))[1]["identity_hidden"] is False
    await client.put(path, json={"status": "Under Review"})
    assert (await _row(client, job_id))[1]["identity_hidden"] is True
    _sign_in_as(_user("adm"))  # an admin's own reveal stays, and is in the log
    await client.post(f"/api/v1/jobs/{job_id}/candidates/cand-1/reveal")
    await client.put(path, json={"status": "Interview"})
    await client.put(path, json={"status": "Under Review"})
    assert (await _row(client, job_id))[1]["identity_hidden"] is False
    assert await mock_db.audit_events.count_documents({"action": "candidate.revealed"}) == 1


@pytest.mark.parametrize("text", ["a " * 10_000, "a" * 20_000, "A." * 10_000, "Aa " * 7_000, "mother of " + "the " * 5_000])
def test_masking_repetitive_text_is_fast(text):
    import time
    from app.services.blind import Masker
    started = time.perf_counter()
    Masker("c", {}).text(text)
    assert time.perf_counter() - started < 1  # used to grow with the square of the length
