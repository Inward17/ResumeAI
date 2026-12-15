"""
Account export and deletion (GET/DELETE /api/auth/me...) and workspace deletion (DELETE /api/org).
"""
import os
from datetime import datetime, timedelta

import pytest

from tests.conftest import create_owned_job
from tests.test_candidate_deletion import add_candidate
from app.services import job_deletion


def _sign_in_as(user):
    from app.main import app
    from app.auth import get_current_user
    app.dependency_overrides[get_current_user] = lambda: user


def _person(uid):
    from app.auth import AuthUser
    return AuthUser(uid=uid, email=f"{uid}@example.com", email_verified=True, name=uid.title())


async def _org(client, db):
    await client.get("/api/org")  # creates the signed-in user's workspace
    return (await db.users.find_one({"uid": "test-user"}))["org_id"]


async def _add_member(db, org_id, uid, role="member"):
    await db.org_members.insert_one({"org_id": org_id, "uid": uid, "email": f"{uid}@example.com", "role": role})
    await db.users.insert_one({"uid": uid, "org_id": org_id, "email": f"{uid}@example.com"})


@pytest.fixture()
def resumes_dir():
    from app.routes import resume
    from app.services import resume_pipeline
    return resume_pipeline.RESUMES_DIR


class TestExport:
    async def test_export_has_own_data_and_no_secrets(self, client, mock_db):
        org_id = await _org(client, mock_db)
        key = (await client.post("/api/org/api-keys", json={"name": "ATS"})).json()
        await mock_db.user_connections.insert_one({"uid": "test-user", "org_id": org_id, "provider": "google",
                                                   "email": "tester@example.com", "access_token": "enc-access",
                                                   "refresh_token": "enc-refresh", "status": "active"})
        await mock_db.slack_connections.insert_one({"org_id": org_id, "connected_by": "test-user", "team": "Team",
                                                    "bot_token": "enc-bot", "webhook": "enc-hook"})
        await mock_db.invites.insert_one({"org_id": org_id, "email": "friend@example.com", "role": "member",
                                          "token": "secret-invite-token", "status": "pending", "invited_by": "test-user"})
        await mock_db.audit_events.insert_one({"org_id": org_id, "at": datetime.utcnow(), "action": "job.created",
                                               "actor": {"uid": "test-user"}, "target": {}, "details": {}})
        await mock_db.audit_events.insert_one({"org_id": org_id, "at": datetime.utcnow(), "action": "job.created",
                                               "actor": {"uid": "someone-else"}, "target": {}, "details": {}})

        r = await client.get("/api/auth/me/export")
        assert r.status_code == 200
        data = r.json()
        assert data["account"]["uid"] == "test-user"
        assert data["memberships"][0]["role"] == "owner" and data["memberships"][0]["workspace_name"]
        assert data["api_keys"][0]["prefix"] == key["prefix"]
        assert data["calendar_connections"][0]["provider"] == "google"
        assert data["slack_connections"][0]["team"] == "Team"
        assert data["invites_sent"][0]["email"] == "friend@example.com"
        assert [e["action"] for e in data["activity"] if e["action"] == "job.created"] == ["job.created"]
        text = r.text
        for secret in (key["key"], "key_hash", "enc-access", "enc-refresh", "enc-bot", "enc-hook", "secret-invite-token"):
            assert secret not in text

    async def test_api_keys_are_refused(self, client, mock_db):
        from app.auth import AuthUser
        org_id = await _org(client, mock_db)
        _sign_in_as(AuthUser(uid="test-user", provider="api_key", org_id=org_id))
        assert (await client.get("/api/auth/me/export")).status_code == 403
        assert (await client.request("DELETE", "/api/auth/me", json={"confirm": "DELETE"})).status_code == 403
        assert (await client.request("DELETE", "/api/org", json={"confirm": "x"})).status_code == 403
        assert await mock_db.users.count_documents({"uid": "test-user"}) == 1


class TestAccountDeletion:
    async def test_needs_confirmation(self, client, mock_db):
        await _org(client, mock_db)
        assert (await client.request("DELETE", "/api/auth/me", json={"confirm": "delete"})).status_code == 400
        assert (await client.request("DELETE", "/api/auth/me", json={})).status_code == 422
        assert await mock_db.users.count_documents({"uid": "test-user"}) == 1

    async def test_owner_with_other_members_gets_409(self, client, mock_db):
        org_id = await _org(client, mock_db)
        await _add_member(mock_db, org_id, "friend")
        r = await client.request("DELETE", "/api/auth/me", json={"confirm": "DELETE"})
        assert r.status_code == 409
        assert await mock_db.orgs.count_documents({}) == 1 and await mock_db.users.count_documents({"uid": "test-user"}) == 1

    async def test_member_deletion_revokes_keys_and_connections(self, client, mock_db, test_user):
        org_id = await _org(client, mock_db)
        await _add_member(mock_db, org_id, "friend", role="admin")
        job_id = await create_owned_job(mock_db, org_id=org_id, team_uids=["friend"])
        await mock_db.api_keys.insert_one({"org_id": org_id, "created_by": "friend", "key_hash": "h", "prefix": "rai_x",
                                           "name": "k", "revoked_at": None})
        await mock_db.user_connections.insert_one({"uid": "friend", "org_id": org_id, "provider": "microsoft"})
        await mock_db.invites.insert_one({"org_id": org_id, "email": "x@example.com", "status": "pending",
                                          "invited_by": "friend", "token": "t"})
        _sign_in_as(_person("friend"))
        r = await client.request("DELETE", "/api/auth/me", json={"confirm": "DELETE"})
        assert r.status_code == 200 and r.json() == {"deleted": True}

        assert not await mock_db.org_members.find_one({"uid": "friend"})
        assert not await mock_db.users.find_one({"uid": "friend"})
        assert (await mock_db.api_keys.find_one({"created_by": "friend"}))["revoked_at"] is not None
        assert not await mock_db.user_connections.find_one({"uid": "friend"})
        assert not await mock_db.invites.find_one({"invited_by": "friend"})
        assert "friend" not in (await mock_db.jobs.find_one({}))["team_uids"]
        # The workspace stays, with an event that holds no email
        assert await mock_db.orgs.count_documents({}) == 1 and await mock_db.jobs.count_documents({}) == 1
        event = await mock_db.audit_events.find_one({"action": "account.deleted"})
        assert event and event["target"] == {"uid": "friend"} and "@" not in str(event)
        assert job_id

    async def test_sole_owner_deletion_removes_the_workspace(self, client, mock_db, resumes_dir):
        org_id = await _org(client, mock_db)
        job_id = await create_owned_job(mock_db, org_id=org_id)
        await add_candidate(mock_db, job_id, "c1", org_id=org_id, files_dir=resumes_dir)
        r = await client.request("DELETE", "/api/auth/me", json={"confirm": "DELETE"})
        assert r.status_code == 200
        assert await mock_db.orgs.count_documents({}) == 0
        assert await mock_db.jobs.count_documents({}) == 0
        assert await mock_db.candidates.count_documents({}) == 0
        assert not await mock_db.users.find_one({"uid": "test-user"})
        assert os.listdir(resumes_dir) == []


class TestWorkspaceDeletion:
    async def test_owner_only_and_typed_name(self, client, mock_db):
        org_id = await _org(client, mock_db)
        name = (await client.get("/api/org")).json()["name"]
        await _add_member(mock_db, org_id, "boss", role="admin")
        _sign_in_as(_person("boss"))
        assert (await client.request("DELETE", "/api/org", json={"confirm": name})).status_code == 403
        from app.auth import AuthUser
        _sign_in_as(AuthUser(uid="test-user", email="tester@example.com", email_verified=True, name="Test User"))
        assert (await client.request("DELETE", "/api/org", json={"confirm": "wrong"})).status_code == 400
        assert await mock_db.orgs.count_documents({}) == 1

    async def test_removes_everything(self, client, mock_db, resumes_dir):
        org_id = await _org(client, mock_db)
        name = (await client.get("/api/org")).json()["name"]
        await _add_member(mock_db, org_id, "rec")
        jobs = [await create_owned_job(mock_db, org_id=org_id, job_title=t) for t in ("A", "B")]
        await add_candidate(mock_db, jobs[0], "c1", org_id=org_id, files_dir=resumes_dir)
        await add_candidate(mock_db, jobs[1], "c1", org_id=org_id)
        await add_candidate(mock_db, jobs[1], "c2", org_id=org_id, files_dir=resumes_dir)
        for coll in ("invites", "api_keys", "provider_keys", "user_connections", "slack_connections", "usage_quotas",
                     "audit_events", "calendar_tombstones"):
            await mock_db[coll].insert_one({"org_id": org_id, "uid": "rec"})
        # Another workspace is untouched
        other = await create_owned_job(mock_db, owner_uid="stranger", org_id="other-org")
        await add_candidate(mock_db, other, "c9", org_id="other-org")
        await mock_db.audit_events.insert_one({"org_id": "other-org"})

        r = await client.request("DELETE", "/api/org", json={"confirm": name})
        assert r.status_code == 200, r.text
        assert r.json()["jobs"] == 2 and r.json()["candidates"] == 2
        for coll in ("orgs", "org_members", "invites", "api_keys", "provider_keys", "user_connections",
                     "slack_connections", "usage_quotas", "calendar_tombstones"):
            assert await mock_db[coll].count_documents({"org_id": org_id}) == 0, coll
        assert await mock_db.orgs.count_documents({}) == 0
        assert await mock_db.audit_events.count_documents({}) == 1  # only the other workspace's
        for coll in ("applications", "evaluations", "scorecards", "interviews", "tasks"):
            assert await mock_db[coll].count_documents({"job_id": {"$in": jobs}}) == 0, coll
        assert await mock_db.candidates.distinct("candidate_id") == ["c9"]
        assert await mock_db.verification_data.distinct("candidateId") == ["c9"]
        assert os.listdir(resumes_dir) == []
        assert not await mock_db.users.find_one({"org_id": org_id})
        assert await mock_db.jobs.count_documents({}) == 1

    async def test_slack_token_is_revoked_at_the_provider(self, client, mock_db, monkeypatch):
        from app.services import integrations, provider_keys
        from cryptography.fernet import Fernet
        monkeypatch.setenv("PROVIDER_KEYS_SECRET", Fernet.generate_key().decode())
        org_id = await _org(client, mock_db)
        name = (await client.get("/api/org")).json()["name"]
        await mock_db.slack_connections.insert_one(
            {"org_id": org_id, "bot_token": provider_keys.encrypt("xoxb-bound", org_id)})
        revoked = []

        async def fake_revoke(provider, token):
            revoked.append((provider, token))
        monkeypatch.setattr(integrations, "revoke", fake_revoke)
        assert (await client.request("DELETE", "/api/org", json={"confirm": name})).status_code == 200
        assert ("slack", "xoxb-bound") in revoked

    async def test_409_while_a_task_is_processing(self, client, mock_db):
        org_id = await _org(client, mock_db)
        name = (await client.get("/api/org")).json()["name"]
        job_id = await create_owned_job(mock_db, org_id=org_id)
        await mock_db.tasks.insert_one({"task_id": "t1", "job_id": job_id, "status": "processing"})
        assert (await client.request("DELETE", "/api/org", json={"confirm": name})).status_code == 409
        assert await mock_db.orgs.count_documents({}) == 1 and await mock_db.jobs.count_documents({}) == 1

    async def test_409_with_an_upcoming_interview(self, client, mock_db):
        org_id = await _org(client, mock_db)
        name = (await client.get("/api/org")).json()["name"]
        job_id = await create_owned_job(mock_db, org_id=org_id)
        await mock_db.interviews.insert_one({"job_id": job_id, "candidate_id": "c1", "status": "scheduled",
                                             "end": datetime.utcnow() + timedelta(days=1)})
        assert (await client.request("DELETE", "/api/org", json={"confirm": name})).status_code == 409
        assert await mock_db.orgs.count_documents({}) == 1

    async def test_409_while_a_booking_holds_the_application(self, client, mock_db):
        from app.services import erasure
        org_id = await _org(client, mock_db)
        name = (await client.get("/api/org")).json()["name"]
        job_id = await create_owned_job(mock_db, org_id=org_id)
        await add_candidate(mock_db, job_id, "c1", org_id=org_id)
        await add_candidate(mock_db, job_id, "c2", org_id=org_id)
        token = await erasure.start_booking(job_id, "c1")  # booking started; no interview written yet
        assert (await client.request("DELETE", "/api/org", json={"confirm": name})).status_code == 409
        assert await mock_db.orgs.count_documents({}) == 1 and await mock_db.applications.count_documents({}) == 2
        assert not await mock_db.applications.find_one({"removing": {"$exists": True}})  # fence given back
        await erasure.end_booking(job_id, "c1", token)
        assert (await client.request("DELETE", "/api/org", json={"confirm": name})).status_code == 200

    async def test_booking_cannot_start_once_deletion_passed_its_checks(self, client, mock_db, monkeypatch):
        from fastapi import HTTPException
        from app.routes import job_routes
        from app.services import erasure
        org_id = await _org(client, mock_db)
        name = (await client.get("/api/org")).json()["name"]
        job_id = await create_owned_job(mock_db, org_id=org_id)
        await add_candidate(mock_db, job_id, "c1", org_id=org_id)
        refused = []
        real_erase = job_deletion.erase_job_data

        async def erase_job_racing(job):
            try:
                await erasure.start_booking(job_id, "c1")
            except HTTPException as e:
                refused.append(e.status_code)
            return await real_erase(job)
        monkeypatch.setattr(job_deletion, "erase_job_data", erase_job_racing)
        assert (await client.request("DELETE", "/api/org", json={"confirm": name})).status_code == 200
        assert refused and refused[0] in (404, 409)


class TestAccountDeletionManyWorkspaces:
    async def test_every_membership_is_dropped(self, client, mock_db, monkeypatch):
        import mongomock_motor
        real = mongomock_motor.AsyncCursor.to_list

        async def capped(self, length=None, *a, **k):  # the mock ignores length; real Motor doesn't
            items = await real(self)
            return items if length is None else items[:length]
        monkeypatch.setattr(mongomock_motor.AsyncCursor, "to_list", capped)
        for i in range(105):
            org = f"org-{i}"
            await mock_db.org_members.insert_one({"org_id": org, "uid": "friend", "role": "member"})
            await mock_db.jobs.insert_one({"org_id": org, "team_uids": ["friend"]})
            await mock_db.user_connections.insert_one({"uid": "friend", "org_id": org, "provider": "google"})
        await mock_db.users.insert_one({"uid": "friend", "email": "friend@example.com"})
        _sign_in_as(_person("friend"))
        r = await client.request("DELETE", "/api/auth/me", json={"confirm": "DELETE"})
        assert r.status_code == 200
        assert await mock_db.org_members.count_documents({"uid": "friend"}) == 0
        assert await mock_db.jobs.count_documents({"team_uids": "friend"}) == 0
        assert await mock_db.user_connections.count_documents({"uid": "friend"}) == 0


class TestDeletingMarker:
    async def test_writes_refused_while_deleting(self, client, mock_db):
        from bson import ObjectId
        org_id = await _org(client, mock_db)
        await mock_db.orgs.update_one({"_id": ObjectId(org_id)}, {"$set": {"deleting": {"by": "test-user"}}})
        r = await client.post("/api/org/api-keys", json={"name": "ATS"})
        assert r.status_code == 409 and r.json()["detail"] == "This workspace is being deleted."
        assert (await client.post("/api/org/invites", json={"email": "a@example.com", "role": "member"})).status_code == 409
        assert (await client.get("/api/jobs")).status_code == 409
        assert await mock_db.api_keys.count_documents({}) == 0
        # The owner can still load the workspace and retry the deletion
        r = await client.get("/api/org")
        assert r.status_code == 200 and r.json()["deleting"] is True

    async def test_api_keys_refused_while_deleting(self, client, mock_db):
        from bson import ObjectId
        from app.auth import AuthUser
        org_id = await _org(client, mock_db)
        await mock_db.orgs.update_one({"_id": ObjectId(org_id)}, {"$set": {"deleting": {"by": "test-user"}}})
        _sign_in_as(AuthUser(uid="key-1", provider="api_key", org_id=org_id))
        assert (await client.get("/api/jobs")).status_code == 409

    async def test_refused_deletion_clears_the_marker(self, client, mock_db):
        from bson import ObjectId
        org_id = await _org(client, mock_db)
        name = (await client.get("/api/org")).json()["name"]
        job_id = await create_owned_job(mock_db, org_id=org_id)
        await mock_db.tasks.insert_one({"task_id": "t1", "job_id": job_id, "status": "processing"})
        assert (await client.request("DELETE", "/api/org", json={"confirm": name})).status_code == 409
        assert "deleting" not in await mock_db.orgs.find_one({"_id": ObjectId(org_id)})

    async def test_interrupted_deletion_resumes(self, client, mock_db, monkeypatch, resumes_dir):
        from bson import ObjectId
        from app.routes import job_routes
        org_id = await _org(client, mock_db)
        name = (await client.get("/api/org")).json()["name"]
        jobs = [await create_owned_job(mock_db, org_id=org_id, job_title=t) for t in ("A", "B")]
        await add_candidate(mock_db, jobs[0], "c1", org_id=org_id, files_dir=resumes_dir)
        await add_candidate(mock_db, jobs[1], "c2", org_id=org_id, files_dir=resumes_dir)
        real = job_deletion.erase_job_data
        calls = []

        async def crash_on_second(job):
            calls.append(job["_id"])
            if len(calls) == 2:
                raise RuntimeError("worker died")
            return await real(job)
        monkeypatch.setattr(job_deletion, "erase_job_data", crash_on_second)
        with pytest.raises(RuntimeError):
            await client.request("DELETE", "/api/org", json={"confirm": name})
        org = await mock_db.orgs.find_one({"_id": ObjectId(org_id)})
        assert org and org.get("deleting")  # not reported as deleted; writes stay blocked
        assert (await client.post("/api/org/api-keys", json={"name": "ATS"})).status_code == 409

        monkeypatch.setattr(job_deletion, "erase_job_data", real)
        r = await client.request("DELETE", "/api/org", json={"confirm": name})
        assert r.status_code == 200, r.text
        assert await mock_db.orgs.count_documents({}) == 0 and await mock_db.jobs.count_documents({}) == 0
        for coll in ("applications", "evaluations", "scorecards", "interviews", "tasks", "candidates", "verification_data"):
            assert await mock_db[coll].count_documents({}) == 0, coll
        assert os.listdir(resumes_dir) == []

    @pytest.mark.parametrize("route", ["org", "account"])
    async def test_resumes_after_memberships_are_gone(self, client, mock_db, monkeypatch, route):
        import mongomock_motor
        org_id = await _org(client, mock_db)
        name = (await client.get("/api/org")).json()["name"]
        await create_owned_job(mock_db, org_id=org_id)
        real = mongomock_motor.AsyncMongoMockCollection.delete_one
        crashed = []

        async def crash_once_on_org_record(self, *a, **k):
            if self.name == "orgs" and not crashed:
                crashed.append(True)
                raise RuntimeError("worker died")
            return await real(self, *a, **k)
        monkeypatch.setattr(mongomock_motor.AsyncMongoMockCollection, "delete_one", crash_once_on_org_record)
        with pytest.raises(RuntimeError):
            await client.request("DELETE", "/api/org", json={"confirm": name})
        # Interrupted between the last membership and the workspace record
        assert await mock_db.org_members.count_documents({"org_id": org_id}) == 0
        assert await mock_db.orgs.count_documents({}) == 1

        if route == "org":
            r = await client.request("DELETE", "/api/org", json={"confirm": name})
        else:
            r = await client.request("DELETE", "/api/auth/me", json={"confirm": "DELETE"})
        assert r.status_code == 200, r.text
        assert await mock_db.orgs.count_documents({"_id": __import__("bson").ObjectId(org_id)}) == 0
