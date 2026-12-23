"""Workspace audit log (app/services/audit.py), decision sources in status history, and the Activity page API."""
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from tests.conftest import TEST_USER_UID, create_owned_job
from app.services import resume_pipeline


def _sign_in_as(user):
    from app.main import app
    from app.auth import get_current_user
    app.dependency_overrides[get_current_user] = lambda: user


def _user(uid, **kw):
    from app.auth import AuthUser
    return AuthUser(uid=uid, email=f"{uid}@example.com", name=uid, **kw)


async def _workspace(client, mock_db):
    """The test user's workspace (owner), one job with one candidate, plus members of every other role."""
    job_id = await create_owned_job(mock_db, job_title="Data Analyst")
    await client.get("/api/org")
    org_id = (await mock_db.users.find_one({"uid": TEST_USER_UID}))["org_id"]
    for uid, role in (("adm", "admin"), ("rec", "member"), ("hm", "hiring_manager"), ("iv", "interviewer")):
        await mock_db.org_members.insert_one({"org_id": org_id, "uid": uid, "email": f"{uid}@example.com", "name": uid, "role": role})
        await mock_db.users.insert_one({"uid": uid, "org_id": org_id})
    await mock_db.applications.insert_one({"job_id": job_id, "candidate_id": "c1", "status": "Under Review"})
    await mock_db.candidates.insert_one({"candidate_id": "c1", "parsed": {"personal_info": {"full_name": "Asha Example"}}})
    return org_id, job_id


async def _events(mock_db, action=None):
    q = {"action": action} if action else {}
    return await mock_db.audit_events.find(q).sort("at", 1).to_list(None)


class TestRecord:
    async def test_human_status_change_is_recorded_with_source(self, client, mock_db):
        org_id, job_id = await _workspace(client, mock_db)
        resp = await client.put(f"/api/v1/jobs/{job_id}/candidates/c1/status", json={"status": "Shortlisted"},
                                headers={"X-Request-ID": "req-12345678"})
        assert resp.status_code == 200 and resp.headers["x-request-id"] == "req-12345678"
        [ev] = await _events(mock_db, "candidate.status_changed")
        assert ev["org_id"] == org_id and ev["request_id"] == "req-12345678"
        assert ev["actor"]["uid"] == TEST_USER_UID and ev["actor"]["role"] == "owner" and ev["actor"]["type"] == "user"
        assert ev["target"] == {"job_id": job_id, "candidate_id": "c1"}
        assert ev["details"] == {"from": "Under Review", "to": "Shortlisted", "source": "human"}
        app = await mock_db.applications.find_one({"candidate_id": "c1"})
        assert app["status_history"][-1]["source"] == "human"

    async def test_request_id_is_generated_when_missing_or_unsafe(self, client):
        resp = await client.get("/", headers={"X-Request-ID": "<script>"})
        assert len(resp.headers["x-request-id"]) == 32 and "<" not in resp.headers["x-request-id"]

    def test_source_for(self):
        from app.services.audit import source_for
        assert source_for(_user("u")) == "human"
        assert source_for(_user("u", provider="api_key")) == "system"
        assert source_for(_user("u", provider="api_key", via="mcp")) == "ai"

    async def test_api_key_actor(self, client, mock_db):
        org_id, job_id = await _workspace(client, mock_db)
        _sign_in_as(_user(TEST_USER_UID, provider="api_key", org_id=org_id, api_key_prefix="rai_abcdefgh", via="mcp"))
        assert (await client.put(f"/api/v1/jobs/{job_id}/candidates/c1/status", json={"status": "Rejected"})).status_code == 200
        [ev] = await _events(mock_db, "candidate.status_changed")
        assert ev["actor"]["label"] == "api_key:rai_abcdefgh" and ev["actor"]["role"] == "member"
        assert ev["details"]["source"] == "ai"

    async def test_evaluation_is_recorded_and_its_move_is_automatic(self, client, mock_db):
        _, job_id = await _workspace(client, mock_db)
        body = {"questions": [{"question_id": 1, "question": "Q1", "total_tags": 10, "selected_tags": list("abcdefg")}]}
        assert (await client.post(f"/api/jobs/{job_id}/candidates/c1/evaluation", json=body)).status_code == 200
        [ev] = await _events(mock_db, "evaluation.submitted")
        assert ev["details"] == {"total_score": 70}
        [moved] = await _events(mock_db, "candidate.status_changed")
        assert moved["details"]["source"] == "system" and moved["actor"]["uid"] == TEST_USER_UID

    async def test_scorecard_submission_goes_through_status_history(self, client, mock_db):
        from tests.test_scorecards import TEMPLATE, submission
        _, job_id = await _workspace(client, mock_db)
        assert (await client.put(f"/api/jobs/{job_id}/scorecard", json=TEMPLATE)).status_code == 200
        assert (await client.put(f"/api/jobs/{job_id}/candidates/c1/scorecards/mine", json=submission())).status_code == 200
        assert [e["action"] for e in await _events(mock_db)] == [
            "job.scorecard_updated", "scorecard.submitted", "candidate.status_changed"]
        app = await mock_db.applications.find_one({"candidate_id": "c1"})
        assert app["status"] == "Interview" and app["status_history"][-1]["source"] == "system"

    async def test_job_and_workspace_changes(self, client, mock_db):
        with patch("app.services.embedding_service.generate_embedding", return_value=[0.0]):
            created = await client.post("/api/jobs", json={"job_title": "QA", "job_description": "Test", "required_skills": []})
            job_id = created.json()["id"]
            assert (await client.put(f"/api/jobs/{job_id}", json={"job_title": "QA Lead"})).status_code == 200
        org_id = (await mock_db.users.find_one({"uid": TEST_USER_UID}))["org_id"]
        await mock_db.org_members.insert_one({"org_id": org_id, "uid": "rec", "email": "rec@example.com", "role": "member"})
        assert (await client.patch("/api/org/members/rec", json={"role": "admin"})).status_code == 200
        key = (await client.post("/api/org/api-keys", json={"name": "CI"})).json()
        assert (await client.delete(f"/api/org/api-keys/{key['id']}")).status_code == 200
        with patch("app.routes.org_routes.send_invite_email", AsyncMock(return_value=None)):
            assert (await client.post("/api/org/invites", json={"email": "new@example.com", "role": "member"})).status_code == 200
        assert (await client.delete(f"/api/jobs/{job_id}")).status_code == 200
        events = await _events(mock_db)
        assert [e["action"] for e in events] == ["job.created", "job.updated", "member.role_changed", "api_key.created",
                                                 "api_key.revoked", "invite.created", "job.deleted"]
        assert events[1]["details"]["fields"] == ["job_title"]
        assert events[2]["target"] == {"uid": "rec"} and events[2]["details"] == {"from": "member", "to": "admin", "api_keys_revoked": 0}
        assert "@" not in str(events)  # no email address at rest, not even the actor's or the invitee's
        assert key["key"] not in str(events)  # never the key itself
        assert events[-1]["details"]["job_title"] == "QA Lead"

    async def test_member_and_invite_events_keep_ids_and_activity_resolves_emails(self, client, mock_db):
        org_id, _ = await _workspace(client, mock_db)
        assert (await client.patch("/api/org/members/rec", json={"role": "admin"})).status_code == 200
        with patch("app.routes.org_routes.send_invite_email", AsyncMock(return_value=None)):
            assert (await client.post("/api/org/invites", json={"email": "new@example.com", "role": "member"})).status_code == 200
        assert (await client.delete("/api/org/members/hm")).status_code == 200
        assert "@" not in str(await _events(mock_db))
        events = {e["action"]: e for e in (await client.get("/api/org/activity")).json()["events"]}
        assert events["member.role_changed"]["target"]["member_email"] == "rec@example.com"  # looked up when read
        assert events["invite.created"]["target"]["invite_email"] == "new@example.com"
        assert events["member.removed"]["target"]["member"] == "Former member"  # gone from the workspace, so no email
        assert events["member.removed"]["target"]["member_email"] is None
        csv = (await client.get("/api/org/activity/export.csv")).text
        assert "rec@example.com" in csv and "hm@example.com" not in csv

    async def test_sample_pipeline_add_and_remove_are_recorded(self, client, mock_db):
        job_id = (await client.post("/api/onboarding/sample")).json()["job_id"]
        assert (await client.post("/api/onboarding/sample")).json()["created"] is False  # existing: not recorded again
        assert (await client.delete("/api/onboarding/sample")).status_code == 200
        events = await _events(mock_db)
        assert [(e["action"], e["target"]["job_id"]) for e in events if e["action"].startswith("job.")]             == [("job.created", job_id), ("job.deleted", job_id)]
        assert events[0]["details"]["sample"] is True and events[-1]["actor"]["uid"] == TEST_USER_UID

    async def test_candidate_removal_is_recorded(self, client, mock_db):
        _, job_id = await _workspace(client, mock_db)
        assert (await client.delete(f"/api/v1/jobs/{job_id}/candidates/c1")).status_code == 200
        [ev] = await _events(mock_db, "candidate.deleted")
        assert ev["target"] == {"job_id": job_id, "candidate_id": "c1"} and ev["details"]["candidate_purged"] is True

    async def test_scoring_is_recorded_as_ai(self, mock_db):
        from app.routes import resume
        from app.services import resume_pipeline
        job_id = await create_owned_job(mock_db, org_id="org-1")
        await mock_db.candidates.insert_one({"candidate_id": "c9", "parsed": {}})
        scoring = {"skill_scores": [], "jd_match_score": 5.0}
        with patch.object(resume_pipeline, "run_unified_skill_scoring", AsyncMock(return_value=scoring)):
            await resume_pipeline._create_application("c9", job_id, verification_data={})
        [ev] = await _events(mock_db, "candidate.scored")
        assert ev["actor"] == {"type": "ai", "label": "ai"} and ev["org_id"] == "org-1"
        assert ev["details"]["new_application"] is True

    async def test_scoring_event_holds_statuses_not_resume_text(self, mock_db):
        """Codex on #143: the whole verificationStatus was stored, and discrepancies quote the resume."""
        from app.routes import resume
        job_id = await create_owned_job(mock_db, org_id="org-1")
        await mock_db.candidates.insert_one({"candidate_id": "c9", "parsed": {}})
        verification = {"verificationStatus": {
            "github": "verified", "linkedin": "unverified", "sources": {"github": "ok", "linkedin": "failed"},
            "discrepancies": [{"field": "company", "resumeValue": "Lead at Secret Corp", "foundValue": "Intern",
                               "description": "Resume claims Lead at Secret Corp"}]}}
        scoring = {"skill_scores": [], "jd_match_score": 5.0}
        with patch.object(resume_pipeline, "run_unified_skill_scoring", AsyncMock(return_value=scoring)):
            await resume_pipeline._create_application("c9", job_id, verification_data=verification)
        [ev] = await _events(mock_db, "candidate.scored")
        assert ev["details"]["verification"] == {"github": "verified", "linkedin": "unverified",
                                                 "sources": {"github": "ok", "linkedin": "failed"}, "discrepancies": 1}
        assert "Secret Corp" not in str(ev)

    async def test_failure_never_breaks_the_request(self, client, mock_db):
        _, job_id = await _workspace(client, mock_db)
        with patch.object(mock_db.audit_events, "insert_one", AsyncMock(side_effect=RuntimeError("down"))):
            resp = await client.put(f"/api/v1/jobs/{job_id}/candidates/c1/status", json={"status": "Offer"})
        assert resp.status_code == 200
        assert (await mock_db.applications.find_one({"candidate_id": "c1"}))["status"] == "Offer"

    async def test_event_without_workspace_is_skipped(self, mock_db):
        from app.services import audit
        await audit.record("system", "x.y")  # no org, no job: logged, not raised
        assert await _events(mock_db) == []


class TestDecisionHistory:
    async def test_history_shows_who_and_how_and_records_the_view(self, client, mock_db):
        _, job_id = await _workspace(client, mock_db)
        await client.put(f"/api/v1/jobs/{job_id}/candidates/c1/status", json={"status": "Shortlisted"})
        await mock_db.applications.update_one({"candidate_id": "c1"}, {"$push": {"status_history": {
            "status": "Interview", "at": datetime.utcnow(), "by": None, "source": "ai"}}})
        resp = await client.get(f"/api/v1/jobs/{job_id}/candidates/c1/history")
        assert resp.status_code == 200
        history = resp.json()["history"]
        assert [(h["status"], h["source"]) for h in history] == [("Interview", "ai"), ("Shortlisted", "human"), ("Under Review", None)]
        assert history[1]["by"] == "Test User" and history[2]["legacy"] is True  # name resolved when read
        [view] = await _events(mock_db, "candidate.viewed")
        assert view["target"] == {"job_id": job_id, "candidate_id": "c1"}

    async def test_entries_from_before_source_tracking_have_unknown_source(self, client, mock_db):
        # Old automatic evaluation moves stored the user's id in `by`: that isn't proof a person decided
        _, job_id = await _workspace(client, mock_db)
        await mock_db.applications.update_one({"candidate_id": "c1"}, {"$set": {"status_history": [
            {"status": "Under Review", "at": datetime(2026, 1, 1), "by": None},
            {"status": "Interview", "at": datetime(2026, 1, 2), "by": TEST_USER_UID}]}})
        history = (await client.get(f"/api/v1/jobs/{job_id}/candidates/c1/history")).json()["history"]
        assert [(h["status"], h["source"]) for h in history] == [("Interview", "unknown"), ("Under Review", "unknown")]

    async def test_history_of_unseen_job_is_404(self, client, mock_db):
        other = await create_owned_job(mock_db, owner_uid="someone-else", org_id="other-org")
        await mock_db.applications.insert_one({"job_id": other, "candidate_id": "x", "status": "Under Review"})
        assert (await client.get(f"/api/v1/jobs/{other}/candidates/x/history")).status_code == 404
        assert await _events(mock_db, "candidate.viewed") == []


class TestActivityApi:
    @pytest.mark.parametrize("uid,allowed", [("adm", True), ("rec", False), ("hm", False), ("iv", False)])
    async def test_only_owners_and_admins(self, client, mock_db, uid, allowed):
        await _workspace(client, mock_db)
        assert (await client.get("/api/org/activity")).status_code == 200  # owner
        _sign_in_as(_user(uid))
        assert (await client.get("/api/org/activity")).status_code == (200 if allowed else 403)
        assert (await client.get("/api/org/activity/export.csv")).status_code == (200 if allowed else 403)

    async def test_api_keys_cannot_read_the_log(self, client, mock_db):
        org_id, _ = await _workspace(client, mock_db)
        _sign_in_as(_user(TEST_USER_UID, provider="api_key", org_id=org_id))
        assert (await client.get("/api/org/activity")).status_code == 403

    async def test_workspace_isolation_filters_and_names(self, client, mock_db):
        org_id, job_id = await _workspace(client, mock_db)
        await client.put(f"/api/v1/jobs/{job_id}/candidates/c1/status", json={"status": "Shortlisted"})
        await client.patch("/api/org/members/rec", json={"role": "interviewer"})
        await mock_db.audit_events.insert_one({"org_id": "other-org", "at": datetime.utcnow(),
                                               "actor": {"type": "system"}, "action": "job.deleted", "target": {}, "details": {}})
        events = (await client.get("/api/org/activity")).json()["events"]
        assert [e["action"] for e in events] == ["member.role_changed", "candidate.status_changed"]
        assert events[1]["target"]["candidate_name"] == "Asha Example" and events[1]["target"]["job_title"] == "Data Analyst"
        assert [e["action"] for e in (await client.get("/api/org/activity", params={"candidate_id": "c1"})).json()["events"]] \
            == ["candidate.status_changed"]
        assert [e["action"] for e in (await client.get("/api/org/activity", params={"action": "member."})).json()["events"]] \
            == ["member.role_changed"]
        assert (await client.get("/api/org/activity", params={"actor": "ai"})).json()["events"] == []
        assert len((await client.get("/api/org/activity", params={"actor": TEST_USER_UID})).json()["events"]) == 2
        assert (await client.get("/api/org/activity", params={"from": "2000-01-01", "to": "2000-01-02"})).json()["events"] == []
        page = (await client.get("/api/org/activity", params={"limit": 1})).json()
        assert len(page["events"]) == 1 and page["has_more"] is True

    async def test_operator_injection_is_a_plain_string(self, client, mock_db):
        await _workspace(client, mock_db)
        resp = await client.get("/api/org/activity", params={"actor": '{"$ne": null}'})
        assert resp.status_code == 200 and resp.json()["events"] == []

    async def test_csv_export_is_recorded(self, client, mock_db):
        _, job_id = await _workspace(client, mock_db)
        await client.put(f"/api/v1/jobs/{job_id}/candidates/c1/status", json={"status": "Shortlisted"})
        resp = await client.get("/api/org/activity/export.csv")
        assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/csv")
        lines = resp.text.strip().splitlines()
        assert lines[0].startswith("Time (UTC),Actor") and "candidate.status_changed" in lines[1]
        assert "Asha Example" in lines[1]
        assert [e["details"] for e in await _events(mock_db, "audit.exported")] == [{"rows": 1}]

    async def test_upload_is_found_by_candidate_including_deduplicated(self, client, mock_db):
        _, job_id = await _workspace(client, mock_db)
        resp = await client.post(f"/api/v1/jobs/{job_id}/upload", files=[("files", ("cv.txt", b"Asha Example", "text/plain"))])
        task_id = resp.json()["saved"][0]["candidate_id"]
        [ev] = await _events(mock_db, "candidate.uploaded")
        assert ev["details"] == {"task_ids": [task_id]}

        async def uploads_for(cid):
            return [e for e in (await client.get("/api/org/activity", params={"candidate_id": cid})).json()["events"]
                    if e["action"] == "candidate.uploaded"]
        assert len(await uploads_for(task_id)) == 1
        assert await uploads_for("c1") == []
        # Processing matched the resume to the existing candidate c1: its history now includes the upload
        await mock_db.tasks.update_one({"task_id": task_id}, {"$set": {"resolved_candidate_id": "c1"}})
        assert len(await uploads_for("c1")) == 1

    async def test_removed_candidate_shows_as_removed(self, client, mock_db):
        _, job_id = await _workspace(client, mock_db)
        await client.delete(f"/api/v1/jobs/{job_id}/candidates/c1")
        [ev] = (await client.get("/api/org/activity", params={"action": "candidate.deleted"})).json()["events"]
        assert ev["target"]["candidate_name"] == "Removed candidate"


class TestRetention:
    async def test_ttl_index_follows_the_setting(self, mock_db):
        from app.services import audit
        with patch.object(audit, "RETENTION_DAYS", 730):
            await audit.ensure_retention()
        info = await mock_db.audit_events.index_information()
        assert info[audit.TTL_INDEX]["expireAfterSeconds"] == 730 * 86400
        with patch.object(audit, "RETENTION_DAYS", 0):
            await audit.ensure_retention()
        assert audit.TTL_INDEX not in await mock_db.audit_events.index_information()
