"""GitHub search cache lives in MongoDB (shared by replicas, survives restarts); issue #214."""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx

from app.services.github_services_v2 import github_client


def _client():
    return github_client.GitHubClient(token="fake-token")


async def test_cache_hit_skips_the_api(mock_db):
    client = _client()
    try:
        await client._save_search_cache("fastapi todo", [{"full_name": "a/b"}])
        with patch.object(client, "_request", AsyncMock()) as request:
            assert await client.search_similar_repos("fastapi todo") == [{"full_name": "a/b"}]
        request.assert_not_called()
        doc = await mock_db.github_search_cache.find_one({})
        expires = doc["expires_at"].replace(tzinfo=timezone.utc)  # stored as UTC, read back naive
        assert expires > datetime.now(timezone.utc) + timedelta(hours=47)
    finally:
        await client.close()


async def test_expired_entry_is_a_miss_and_gets_refreshed(mock_db):
    client = _client()
    key = client._search_cache_key("fastapi todo")
    await mock_db.github_search_cache.insert_one(
        {"_id": key, "results": [{"full_name": "old/x"}],
         "expires_at": datetime.now(timezone.utc) - timedelta(minutes=1)})
    item = {"name": "b", "owner": {"login": "a"}, "full_name": "a/b"}
    resp = httpx.Response(200, json={"items": [item]})
    try:
        with patch.object(client, "_request", AsyncMock(return_value=resp)):
            result = await client.search_similar_repos("fastapi todo")
        assert [r["full_name"] for r in result] == ["a/b"]
        assert (await mock_db.github_search_cache.find_one({"_id": key}))["results"][0]["full_name"] == "a/b"
    finally:
        await client.close()


async def test_database_errors_are_only_cache_misses():
    broken = AsyncMock(side_effect=RuntimeError("db down"))
    client = _client()
    resp = httpx.Response(200, json={"items": []})
    try:
        with patch.object(github_client.db.github_search_cache.__class__, "find_one", broken), \
             patch.object(github_client.db.github_search_cache.__class__, "replace_one", broken), \
             patch.object(client, "_request", AsyncMock(return_value=resp)):
            assert await client.search_similar_repos("q") == []
    finally:
        await client.close()
