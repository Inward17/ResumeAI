"""
Workspaces, invitations and API keys (app/org.py, app/routes/org_routes.py).
"""
from unittest.mock import AsyncMock, patch

from tests.conftest import create_owned_job


def _sign_in_as(user):
    from app.main import app
    from app.auth import get_current_user
    app.dependency_overrides[get_current_user] = lambda: user


class TestInvites:
    async def test_invited_person_joins_and_sees_shared_jobs(self, client, mock_db, test_user):
        from app.auth import AuthUser
        job_id = await create_owned_job(mock_db, job_title="Shared role")

        with patch("app.routes.org_routes.send_invite_email", AsyncMock(return_value="not configured")):
            resp = await client.post("/api/org/invites", json={"email": "Friend@Example.com", "role": "member"})
        assert resp.status_code == 200
        invite = resp.json()
        assert invite["email"] == "friend@example.com" and invite["email_sent"] is False
        token = invite["join_url"].rsplit("/", 1)[1]

        # Someone else holding the link can't use it
        _sign_in_as(AuthUser(uid="stranger", email="stranger@example.com"))
        assert (await client.post(f"/api/invites/{token}/accept")).status_code == 403

        _sign_in_as(AuthUser(uid="friend", email="friend@example.com", email_verified=True, name="Friend"))
        assert (await client.post(f"/api/invites/{token}/accept")).status_code == 200
        assert [j["id"] for j in (await client.get("/api/jobs")).json()] == [job_id]
        assert (await client.post(f"/api/invites/{token}/accept")).status_code == 404  # single use

        # Members can't invite; the owner sees both people
        assert (await client.post("/api/org/invites", json={"email": "x@example.com"})).status_code == 403
        _sign_in_as(test_user)
        roles = {m["uid"]: m["role"] for m in (await client.get("/api/org")).json()["members"]}
        assert roles == {"test-user": "owner", "friend": "member"}

    async def test_removed_member_loses_access(self, client, mock_db, test_user):
        from app.auth import AuthUser
        job_id = await create_owned_job(mock_db)
        await client.get("/api/org")  # creates the owner's workspace
        org_id = (await mock_db.users.find_one({"uid": "test-user"}))["org_id"]
        await mock_db.org_members.insert_one({"org_id": org_id, "uid": "m2", "email": "m2@example.com", "role": "member"})
        await mock_db.users.insert_one({"uid": "m2", "org_id": org_id})

        assert (await client.delete("/api/org/members/m2")).status_code == 200
        _sign_in_as(AuthUser(uid="m2", email="m2@example.com"))
        assert (await client.get(f"/api/jobs/{job_id}")).status_code == 404


class TestApiKeys:
    async def test_key_authenticates_until_revoked(self, client, anon_client, mock_db, test_user):
        from app.main import app
        from app.auth import get_current_user
        job_id = await create_owned_job(mock_db)
        created = (await client.post("/api/org/api-keys", json={"name": "ATS sync"})).json()
        assert created["key"].startswith("rai_")
        stored = await mock_db.api_keys.find_one({})
        assert created["key"] not in str(stored)  # only the hash is kept

        headers = {"Authorization": f"Bearer {created['key']}"}
        with patch("app.auth.AUTH_DISABLED", False):
            # Both clients share the app, so drop the signed-in override for key-only requests
            app.dependency_overrides.pop(get_current_user)
            resp = await anon_client.get("/api/jobs", headers=headers)
            assert resp.status_code == 200 and [j["id"] for j in resp.json()] == [job_id]
            assert (await anon_client.get("/api/jobs", headers={"Authorization": "Bearer rai_wrong"})).status_code == 401

            _sign_in_as(test_user)
            assert (await client.delete(f"/api/org/api-keys/{created['id']}")).status_code == 200
            app.dependency_overrides.pop(get_current_user)
            assert (await anon_client.get("/api/jobs", headers=headers)).status_code == 401

    async def test_key_cannot_read_workspace_usage(self, client, anon_client, mock_db):
        from app.main import app
        from app.auth import get_current_user
        created = (await client.post("/api/org/api-keys", json={"name": "ATS sync"})).json()
        headers = {"Authorization": f"Bearer {created['key']}"}
        with patch("app.auth.AUTH_DISABLED", False):
            app.dependency_overrides.pop(get_current_user)
            for path in ("/api/org/usage", "/api/org/ai-usage"):
                assert (await anon_client.get(path, headers=headers)).status_code == 403, path


class TestPersonalWorkspace:
    async def _indexed(self, mock_db):
        from app.database import _INDEXES
        for collection, keys, options in _INDEXES:
            if collection in ("orgs", "org_members"):
                await mock_db[collection].create_index(keys, **options)

    async def test_concurrent_first_requests_create_one_workspace(self, mock_db, monkeypatch):
        import asyncio
        from app.auth import AuthUser
        from app.org import ensure_org
        await self._indexed(mock_db)
        user = AuthUser(uid="new-user", email="new@example.com", name="New Person")
        # Let every request pass the "no workspace yet" checks before any of them inserts
        collection_type = type(mock_db.org_members)
        real_find = collection_type.find_one
        arrived = asyncio.Event()
        waiting = 0

        async def find_then_wait(self, *args, **kwargs):
            nonlocal waiting
            result = await real_find(self, *args, **kwargs)
            if self.name == "org_members" and args and args[0] == {"uid": "new-user"}:
                waiting += 1
                if waiting == 4:
                    arrived.set()
                await arrived.wait()
            return result
        monkeypatch.setattr(collection_type, "find_one", find_then_wait)
        ids = await asyncio.gather(*(ensure_org(user) for _ in range(4)))
        assert len(set(ids)) == 1
        assert await mock_db.orgs.count_documents({}) == 1
        assert await mock_db.org_members.count_documents({"uid": "new-user", "role": "owner"}) == 1

    async def test_joins_workspace_another_request_is_creating(self, mock_db):
        from datetime import datetime
        from app.auth import AuthUser
        from app.org import ensure_org
        await self._indexed(mock_db)
        winner = (await mock_db.orgs.insert_one({"name": "x", "created_by": "u3", "created_at": datetime.utcnow(),
                                                 "personal_owner_uid": "u3"})).inserted_id
        assert await ensure_org(AuthUser(uid="u3", email="u3@example.com", name="U")) == str(winner)
        assert await mock_db.orgs.count_documents({}) == 1
        assert await mock_db.org_members.find_one({"org_id": str(winner), "uid": "u3", "role": "owner"})

    async def test_removed_from_own_workspace_gets_a_new_one(self, mock_db):
        from app.auth import AuthUser
        from app.org import ensure_org
        await self._indexed(mock_db)
        user = AuthUser(uid="u1", email="u1@example.com", name="Una")
        first = await ensure_org(user)
        await mock_db.org_members.insert_one({"org_id": first, "uid": "u2", "role": "owner"})
        await mock_db.org_members.delete_one({"org_id": first, "uid": "u1"})
        await mock_db.users.update_one({"uid": "u1"}, {"$unset": {"org_id": ""}})
        second = await ensure_org(user)
        assert second != first
        assert not await mock_db.org_members.find_one({"org_id": first, "uid": "u1"})
        assert await mock_db.org_members.find_one({"org_id": second, "uid": "u1", "role": "owner"})


async def _admin_with_key(client, mock_db, test_user, uid="m2"):
    """An admin of the test user's workspace with one API key. Returns (org_id, key headers)."""
    from app.auth import AuthUser
    await client.get("/api/org")
    org_id = (await mock_db.users.find_one({"uid": test_user.uid}))["org_id"]
    await mock_db.org_members.insert_one({"org_id": org_id, "uid": uid, "email": f"{uid}@example.com", "role": "admin"})
    await mock_db.users.insert_one({"uid": uid, "org_id": org_id})
    _sign_in_as(AuthUser(uid=uid, email=f"{uid}@example.com", email_verified=True))
    key = (await client.post("/api/org/api-keys", json={"name": "sync"})).json()
    _sign_in_as(test_user)
    return org_id, {"Authorization": f"Bearer {key['key']}"}


async def _key_status(anon_client, headers):
    from app.main import app
    from app.auth import get_current_user
    saved = app.dependency_overrides.pop(get_current_user, None)
    try:
        with patch("app.auth.AUTH_DISABLED", False):
            return (await anon_client.get("/api/jobs", headers=headers)).status_code
    finally:
        if saved:
            app.dependency_overrides[get_current_user] = saved


class TestRoleChangeRevokesKeys:
    async def test_demotion_revokes_keys_and_is_audited(self, client, anon_client, mock_db, test_user):
        org_id, headers = await _admin_with_key(client, mock_db, test_user)
        assert await _key_status(anon_client, headers) == 200
        resp = await client.patch("/api/org/members/m2", json={"role": "hiring_manager"})
        assert resp.status_code == 200 and resp.json()["api_keys_revoked"] == 1
        assert await mock_db.api_keys.count_documents({"created_by": "m2", "revoked_at": None}) == 0
        assert await _key_status(anon_client, headers) == 401
        ev = await mock_db.audit_events.find_one({"action": "member.role_changed"})
        assert ev["details"] == {"from": "admin", "to": "hiring_manager", "api_keys_revoked": 1}

    async def test_admin_to_admin_keeps_keys(self, client, mock_db, test_user):
        await _admin_with_key(client, mock_db, test_user)
        resp = await client.patch("/api/org/members/m2", json={"role": "admin"})
        assert resp.json()["api_keys_revoked"] == 0
        assert await mock_db.api_keys.count_documents({"created_by": "m2", "revoked_at": None}) == 1

    async def test_key_stops_when_creator_role_changed_outside_the_route(self, client, anon_client, mock_db, test_user):
        _, headers = await _admin_with_key(client, mock_db, test_user)
        await mock_db.org_members.update_one({"uid": "m2"}, {"$set": {"role": "interviewer"}})
        assert await _key_status(anon_client, headers) == 401


async def _invite(client, email, role):
    with patch("app.routes.org_routes.send_invite_email", AsyncMock(return_value="not configured")):
        return (await client.post("/api/org/invites", json={"email": email, "role": role})).json()["join_url"].rsplit("/", 1)[1]


class TestInviteForExistingMember:
    async def _setup(self, client, mock_db, test_user):
        """m2 is an admin with a key; an owner-sent invite for m2's address as interviewer is pending."""
        org_id, headers = await _admin_with_key(client, mock_db, test_user)
        # create_invite refuses addresses already in the workspace, so the member joined under another address
        await mock_db.org_members.update_one({"uid": "m2"}, {"$set": {"email": "old@example.com"}})
        token = await _invite(client, "m2@example.com", "interviewer")
        return org_id, headers, token

    async def test_invite_from_manager_applies_role_and_revokes_keys(self, client, anon_client, mock_db, test_user):
        from app.auth import AuthUser
        _, headers, token = await self._setup(client, mock_db, test_user)
        _sign_in_as(AuthUser(uid="m2", email="m2@example.com", email_verified=True))
        resp = await client.post(f"/api/invites/{token}/accept")
        assert resp.status_code == 200 and resp.json()["api_keys_revoked"] == 1
        assert (await mock_db.org_members.find_one({"uid": "m2"}))["role"] == "interviewer"
        assert await _key_status(anon_client, headers) == 401
        ev = await mock_db.audit_events.find_one({"action": "member.role_changed"})
        assert ev["details"]["to"] == "interviewer" and ev["details"]["invited_by"] == test_user.uid

    async def test_invite_from_demoted_sender_is_refused(self, client, mock_db, test_user):
        from app.auth import AuthUser
        org_id, _ = await _admin_with_key(client, mock_db, test_user)
        await mock_db.org_members.update_one({"uid": "m2"}, {"$set": {"email": "old@example.com"}})
        # A second admin sends the invite, then loses admin
        await mock_db.org_members.insert_one({"org_id": org_id, "uid": "a3", "email": "a3@example.com", "role": "admin"})
        await mock_db.users.insert_one({"uid": "a3", "org_id": org_id})
        _sign_in_as(AuthUser(uid="a3", email="a3@example.com", email_verified=True))
        token = await _invite(client, "m2@example.com", "member")
        await mock_db.org_members.update_one({"uid": "a3"}, {"$set": {"role": "member"}})

        _sign_in_as(AuthUser(uid="m2", email="m2@example.com", email_verified=True))
        assert (await client.post(f"/api/invites/{token}/accept")).status_code == 409
        assert (await mock_db.org_members.find_one({"uid": "m2"}))["role"] == "admin"
        assert (await mock_db.invites.find_one({"token": token}))["status"] == "pending"

    async def test_owner_role_is_never_changed_by_invite(self, client, mock_db, test_user):
        from app.auth import AuthUser
        await client.get("/api/org")
        org_id = (await mock_db.users.find_one({"uid": test_user.uid}))["org_id"]
        await mock_db.org_members.update_one({"uid": test_user.uid}, {"$set": {"email": "old@example.com"}})
        token = await _invite(client, "owner2@example.com", "member")
        _sign_in_as(AuthUser(uid=test_user.uid, email="owner2@example.com", email_verified=True))
        assert (await client.post(f"/api/invites/{token}/accept")).status_code == 409
        assert (await mock_db.org_members.find_one({"org_id": org_id, "uid": test_user.uid}))["role"] == "owner"
