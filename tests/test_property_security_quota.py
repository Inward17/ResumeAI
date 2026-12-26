"""Property-based tests for BYOK encryption isolation, RBAC invariants, and quotas.

Business invariants: docs/qa/BUSINESS_INVARIANTS.md (INV-SEC-01..04, INV-QTA-01..04).
"""
import asyncio
import os
import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from hypothesis import HealthCheck, given, settings, strategies as st

from app import org
from app.services import provider_keys, quota


@settings(max_examples=100, deadline=None)
@given(
    secret=st.text(min_size=1, max_size=200),
    org_a=st.text(min_size=1, max_size=40),
    org_b=st.text(min_size=1, max_size=40),
)
def test_inv_sec_01_02_provider_keys_org_binding(secret, org_a, org_b):
    with patch.dict(os.environ, {"PROVIDER_KEYS_SECRET": Fernet.generate_key().decode()}):
        token = provider_keys.encrypt(secret, org_a)
        assert provider_keys.decrypt(token, org_a) == secret
        if org_a != org_b:
            with pytest.raises(InvalidToken):
                provider_keys.decrypt(token, org_b)


def test_inv_sec_03_rbac_permission_hierarchy():
    p = org.PERMISSIONS
    assert set(p.keys()) == set(org.ROLES)
    assert p["interviewer"] < p["hiring_manager"]
    assert p["hiring_manager"] < p["member"]
    assert p["member"] < p["admin"]
    assert p["admin"] == p["owner"]
    for role in org.RESTRICTED_ROLES:
        assert not (p[role] & {"job.create", "job.edit", "job.delete", "job.assign_team", "candidate.delete", "blind.manage", "audit.view"})


@settings(max_examples=100, deadline=None)
@given(st.text(max_size=200))
def test_inv_sec_04_hash_secret_and_api_key_format(value):
    h1 = org.hash_secret(value)
    h2 = org.hash_secret(value)
    assert h1 == h2
    assert re.fullmatch(r"[0-9a-f]{64}", h1)
    assert org.new_api_key().startswith(org.API_KEY_PREFIX)


@settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    limit=st.integers(min_value=1, max_value=20),
    requests=st.lists(st.integers(min_value=1, max_value=6), min_size=1, max_size=10),
)
def test_inv_qta_01_02_04_quota_boundary_and_verified_email(monkeypatch, mock_db, limit, requests):
    monkeypatch.setenv("QUOTA_AI_CALLS_PER_DAY", str(limit))
    org_id = f"org-{limit}-{sum(requests)}"
    verified = SimpleNamespace(uid="u1", org_id=None, email_verified=True)
    unverified = SimpleNamespace(uid="u2", org_id=None, email_verified=False)

    async def scenario():
        # Clean state per generated example
        await mock_db.usage_quotas.delete_many({})
        # Unverified human caller must always get 403 before touching usage_quotas
        with pytest.raises(HTTPException) as exc_info:
            await quota.use_quota(org_id, "ai_call", 1, user=unverified)
        assert exc_info.value.status_code == 403
        assert await mock_db.usage_quotas.count_documents({}) == 0

        expected_used = 0
        for amt in requests:
            if expected_used + amt <= limit:
                await quota.use_quota(org_id, "ai_call", amt, user=verified)
                expected_used += amt
            else:
                with pytest.raises(HTTPException) as exc_info:
                    await quota.use_quota(org_id, "ai_call", amt, user=verified)
                assert exc_info.value.status_code == 429
            today = (await quota.usage_today(org_id))["ai_call"]["used"]
            assert today == expected_used
            assert today <= limit

        if expected_used > 0:
            await quota.refund_quota(org_id, "ai_call", expected_used)
            assert (await quota.usage_today(org_id))["ai_call"]["used"] == 0

    asyncio.run(scenario())


async def test_inv_qta_03_concurrent_quota_never_overcommits(monkeypatch, mock_db):
    limit = 5
    monkeypatch.setenv("QUOTA_AI_CALLS_PER_DAY", str(limit))
    user = SimpleNamespace(uid="u1", org_id=None, email_verified=True)

    async def attempt():
        try:
            await quota.use_quota("org-conc", "ai_call", 1, user=user)
            return True
        except HTTPException as exc:
            assert exc.status_code == 429
            return False

    results = await asyncio.gather(*[attempt() for _ in range(20)])
    assert sum(results) == limit
    assert (await quota.usage_today("org-conc"))["ai_call"]["used"] == limit
