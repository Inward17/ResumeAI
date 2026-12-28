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
        assert (await mock_db.invites.find_one({"email": "m2@example.com"}))["status"] == "pending"

    async def test_owner_role_is_never_changed_by_invite(self, client, mock_db, test_user):
        from app.auth import AuthUser
        await client.get("/api/org")
        org_id = (await mock_db.users.find_one({"uid": test_user.uid}))["org_id"]
        await mock_db.org_members.update_one({"uid": test_user.uid}, {"$set": {"email": "old@example.com"}})
        token = await _invite(client, "owner2@example.com", "member")
        _sign_in_as(AuthUser(uid=test_user.uid, email="owner2@example.com", email_verified=True))
        assert (await client.post(f"/api/invites/{token}/accept")).status_code == 409
        assert (await mock_db.org_members.find_one({"org_id": org_id, "uid": test_user.uid}))["role"] == "owner"


class TestSeveralWorkspaces:
    async def _friend_joins(self, client, role="admin"):
        from app.auth import AuthUser
        friend = AuthUser(uid="friend", email="friend@example.com", email_verified=True, name="Friend")
        _sign_in_as(friend)
        await client.post("/api/jobs", json={"job_title": "Own job", "job_description": "d", "required_skills": ["Python"]})
        return friend

    async def test_switch_back_after_joining(self, client, mock_db, test_user):
        token = await _invite(client, "friend@example.com", "member")
        friend = await self._friend_joins(client)
        own = (await client.get("/api/org")).json()
        assert (await client.post(f"/api/invites/{token}/accept")).status_code == 200
        assert (await client.get("/api/jobs")).json() == []
        spaces = (await client.get("/api/org")).json()["workspaces"]
        assert {w["role"] for w in spaces} == {"owner", "member"}
        assert (await client.post("/api/org/switch", json={"org_id": own["id"]})).status_code == 200
        assert [j["job_title"] for j in (await client.get("/api/jobs")).json()] == ["Own job"]
        _sign_in_as(test_user)
        assert (await client.post("/api/org/switch", json={"org_id": own["id"]})).status_code == 404  # not theirs

    async def test_owner_hands_over_and_leaves(self, client, mock_db, test_user):
        token = await _invite(client, "friend@example.com", "admin")
        friend = await self._friend_joins(client)
        await client.post(f"/api/invites/{token}/accept")
        assert (await client.post("/api/org/transfer", json={"uid": "friend"})).status_code == 403  # not the owner
        _sign_in_as(test_user)
        assert (await client.post("/api/org/transfer", json={"uid": "nobody"})).status_code == 404
        assert (await client.post("/api/org/transfer", json={"uid": "friend"})).status_code == 200
        org = (await client.get("/api/org")).json()
        assert {m["uid"]: m["role"] for m in org["members"]} == {"test-user": "admin", "friend": "owner"}
        assert (await client.delete("/api/org/members/test-user")).status_code == 200
        assert (await client.get("/api/org")).json()["id"] != org["id"]


async def test_removed_admin_cannot_return_through_their_own_invite(client, mock_db, test_user):
    from app.auth import AuthUser
    org_id, _ = await _admin_with_key(client, mock_db, test_user)
    _sign_in_as(AuthUser(uid="m2", email="m2@example.com", email_verified=True))
    token = await _invite(client, "second@example.com", "admin")
    _sign_in_as(test_user)
    await client.delete("/api/org/members/m2")
    _sign_in_as(AuthUser(uid="again", email="second@example.com", email_verified=True))
    assert (await client.post(f"/api/invites/{token}/accept")).status_code == 404
    assert not await mock_db.org_members.find_one({"org_id": org_id, "uid": "again"})


async def test_invite_tokens_are_stored_hashed_and_old_ones_still_work(client, mock_db, test_user):
    from datetime import datetime, timedelta
    token = await _invite(client, "friend@example.com", "member")
    stored = (await mock_db.invites.find_one({}))["token"]
    assert token != stored and "join_url" not in (await client.get("/api/org")).json()["invites"][0]
    assert (await client.get(f"/api/invites/{stored}")).status_code == 404
    assert (await client.get(f"/api/invites/{token}")).status_code == 200
    await mock_db.invites.insert_one({"org_id": (await mock_db.invites.find_one({}))["org_id"], "token": "old-plain", "status": "pending",
                                      "email": "b@example.com", "role": "member", "expires_at": datetime.utcnow() + timedelta(days=1)})
    assert (await client.get("/api/invites/old-plain")).status_code == 200


async def test_blank_names_refused(client, mock_db):
    assert (await client.patch("/api/org", json={"name": "   "})).status_code == 422
    assert (await client.post("/api/org/api-keys", json={"name": " "})).status_code == 422
    assert (await client.patch("/api/org", json={"name": " Acme "})).json() == {"name": "Acme"}


async def test_new_workspace_starts_with_what_the_deleted_one_used(client, mock_db, test_user):
    from app.services.quota import usage_today, use_quota
    org = (await client.get("/api/org")).json()
    await use_quota(org["id"], "ai_call", 7, user=test_user)
    assert (await client.request("DELETE", "/api/org", json={"confirm": org["name"]})).status_code == 200
    new = (await client.get("/api/org")).json()["id"]
    assert new != org["id"] and (await usage_today(new))["ai_call"]["used"] == 7


async def test_wrong_api_keys_are_limited(anon_client, mock_db, monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "3")
    seen = [(await anon_client.get("/api/jobs", headers={"Authorization": "Bearer rai_wrong"})).status_code for _ in range(8)]
    assert seen[0] == 401 and seen[-1] == 429


async def test_settings_that_change_what_people_see_are_logged(client, mock_db):
    await client.put("/api/org/blind-screening", json={"enabled": True})
    await client.put("/api/org/verification", json={"mode": "shortlist", "threshold": 70})
    job_id = await create_owned_job(mock_db, org_id=(await client.get("/api/org")).json()["id"])
    await client.put(f"/api/jobs/{job_id}/blind-screening", json={"blind_screening": False})
    actions = {e["action"]: e["details"] async for e in mock_db.audit_events.find({})}
    assert actions["workspace.blind_changed"] == {"enabled": True}
    assert actions["workspace.verification_changed"] == {"mode": "shortlist", "threshold": 70}
    assert actions["job.blind_changed"] == {"enabled": False}


async def _member(mock_db, org_id, uid, role="admin"):
    await mock_db.org_members.insert_one({"org_id": org_id, "uid": uid, "email": f"{uid}@example.com", "role": role})
    await mock_db.users.insert_one({"uid": uid, "org_id": org_id})


async def test_one_ownership_transfer_at_a_time(client, mock_db, test_user):
    """Crossing transfers (A to B while B hands it straight back) could leave no owner."""
    from datetime import datetime, timedelta
    org_id = (await client.get("/api/org")).json()["id"]
    await _member(mock_db, org_id, "b")
    running = {"id": "x", "until": datetime.utcnow() + timedelta(minutes=1)}
    await mock_db.orgs.update_one({}, {"$set": {"transfer": running}})
    assert (await client.post("/api/org/transfer", json={"uid": "b"})).status_code == 409
    assert (await mock_db.org_members.find_one({"uid": test_user.uid}))["role"] == "owner"
    await mock_db.orgs.update_one({}, {"$set": {"transfer.until": datetime.utcnow() - timedelta(seconds=1)}})  # left by a crash
    assert (await client.post("/api/org/transfer", json={"uid": "b"})).status_code == 200
    assert {m["uid"]: m["role"] async for m in mock_db.org_members.find({"org_id": org_id})} == {test_user.uid: "admin", "b": "owner"}
    assert "transfer" not in await mock_db.orgs.find_one({})


async def test_new_owner_is_not_demoted_or_removed_by_a_change_already_under_way(client, mock_db, test_user):
    import pytest
    from fastapi import HTTPException
    from app.org import set_member_role
    from app.services.workspace_deletion import drop_membership
    org_id = (await client.get("/api/org")).json()["id"]
    await _member(mock_db, org_id, "b")
    seen = await mock_db.org_members.find_one({"uid": "b"})  # read before the workspace was handed over
    await mock_db.org_members.update_one({"uid": "b"}, {"$set": {"role": "owner"}})
    for change in (set_member_role(test_user, org_id, seen, "member"), drop_membership(org_id, "b")):
        with pytest.raises(HTTPException) as err:
            await change
        assert err.value.status_code == 409
    assert (await mock_db.org_members.find_one({"uid": "b"}))["role"] == "owner"


async def test_former_owner_takes_along_what_was_used_until_they_leave(client, mock_db, test_user):
    from app.services.quota import _day_key
    org_id = (await client.get("/api/org")).json()["id"]
    await _member(mock_db, org_id, "b")
    used = {"_id": _day_key(org_id, "ai_call"), "org_id": org_id, "kind": "ai_call", "count": 10}
    await mock_db.usage_quotas.insert_one(used)
    await client.post("/api/org/transfer", json={"uid": "b"})
    await mock_db.usage_quotas.update_one({"_id": used["_id"]}, {"$set": {"count": 250}})  # more, before leaving
    assert (await client.delete(f"/api/org/members/{test_user.uid}")).status_code == 200
    new_org = (await client.get("/api/org")).json()["id"]
    assert new_org != org_id
    assert (await mock_db.usage_quotas.find_one({"_id": _day_key(new_org, "ai_call")}))["count"] == 250


async def test_former_owner_takes_along_what_was_used_when_the_new_owner_deletes_the_workspace(client, mock_db, test_user):
    from app.services.quota import _day_key
    from app.services.workspace_deletion import erase_workspace
    org_id = (await client.get("/api/org")).json()["id"]
    await _member(mock_db, org_id, "b")
    await _member(mock_db, org_id, "c")
    await client.post("/api/org/transfer", json={"uid": "b"})  # before anything was used
    await mock_db.usage_quotas.insert_one({"_id": _day_key(org_id, "ai_call"), "org_id": org_id, "kind": "ai_call", "count": 250})
    await mock_db.orgs.update_one({}, {"$set": {"deleting": {"by": "b"}}})
    await erase_workspace(org_id)
    carried = {u: await mock_db.usage_quotas.find_one({"_id": _day_key(f"user:{u}", "ai_call")}) for u in (test_user.uid, "b", "c")}
    assert carried[test_user.uid]["count"] == carried["b"]["count"] == 250
    assert carried["c"] is None  # never owned it
