"""All AI provider calls go through app.services.llm (one place for keys, retries, telemetry)."""
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from app.services import llm
from app.utils.text_utils import UNTRUSTED_NOTE

APP = Path(__file__).resolve().parents[1] / "backend" / "app"
# usage_service only checks keys and model availability for the Settings > AI tab
ALLOWED = {"services/llm.py", "services/usage_service.py"}


def test_only_the_llm_client_calls_the_providers():
    found = [p.relative_to(APP).as_posix() for p in APP.rglob("*.py")
             if ("api.groq.com" in (t := p.read_text(encoding="utf-8")) or "generativelanguage.googleapis.com" in t)]
    assert set(found) <= ALLOWED, set(found) - ALLOWED


async def test_groq_json_mode_and_untrusted_note(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gq-test-placeholder")
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    real = httpx.AsyncClient
    with patch.object(llm.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)):
        assert await llm.groq_chat("sys", "user", json_mode=True) == "{}"
    assert seen[0]["response_format"] == {"type": "json_object"}
    assert seen[0]["messages"][0]["content"].endswith(UNTRUSTED_NOTE)


import pytest


@pytest.mark.parametrize("answer", [b"not json", b'{"choices": [{"message": null}]}', b'{"choices": []}', b"[]"])
async def test_unreadable_groq_answer_is_unavailable(monkeypatch, answer):
    monkeypatch.setenv("GROQ_API_KEY", "gq-test-placeholder")
    real = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=answer))
    with patch.object(llm.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw)):
        with pytest.raises(llm.AIServiceUnavailable):
            await llm.groq_chat("sys", "user")


@pytest.mark.parametrize("gemini_text", [
    '{"verdict": "COPIED", "reasoning": "x", "confidence": null}',   # valid JSON, bad confidence
    '{"verdict": "COPIED", "confidence": [1]}',
    'not json',
])
async def test_code_similarity_malformed_gemini_verdict_falls_back_to_groq(gemini_text):
    from app.services.github_services_v2.llm import llm_provider
    groq = AsyncMock(return_value='{"verdict": "ORIGINAL", "reasoning": "ok", "confidence": 0.8}')
    with patch.object(llm_provider, "gemini_generate", AsyncMock(return_value=gemini_text)), \
         patch.object(llm_provider, "groq_chat", groq):
        result = await llm_provider._call_llm("compare")
    groq.assert_awaited_once()
    assert result == {"verdict": "ORIGINAL", "reasoning": "ok", "confidence": 0.8}


@pytest.mark.parametrize("content", ["", "   ", None])
async def test_empty_groq_answer_is_unavailable(monkeypatch, content):
    monkeypatch.setenv("GROQ_API_KEY", "gq-test-placeholder")
    real = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"choices": [{"message": {"content": content}}]}))
    with patch.object(llm.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw)):
        with pytest.raises(llm.AIServiceUnavailable):
            await llm.groq_chat("sys", "user")


async def test_gemini_retries_with_backoff_and_counts_usage(monkeypatch):
    from app.services import http_retry
    monkeypatch.setenv("GEMINI_API_KEY", "gm-test-placeholder")
    replies = iter([httpx.Response(503),
                    httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}],
                                              "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 3}})])
    slept, usage = [], []

    async def fake_sleep(seconds):
        slept.append(seconds)

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: next(replies))) as client:
        with patch.object(http_retry, "_sleep", fake_sleep), \
             patch.object(llm.telemetry, "ai_usage", lambda provider, u: usage.append((provider, u))):
            assert await llm.gemini_generate([{"text": "hi"}], client=client) == "{}"
    assert len(slept) == 1 and slept[0] > 0
    assert usage == [("gemini", {"promptTokenCount": 7, "candidatesTokenCount": 3})]


async def test_empty_gemini_answer_is_unavailable(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gm-test-placeholder")
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, json={"candidates": [{"content": {"parts": [{"text": ""}]}}]}))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(llm.AIServiceUnavailable):
            await llm.gemini_generate([{"text": "hi"}], client=client)


async def test_ai_calls_do_not_reload_the_certificate_store(monkeypatch):
    """Loading it blocks the event loop for ~150 ms, so it happens once at import, not per call."""
    import ssl
    monkeypatch.setenv("GROQ_API_KEY", "gq-test-placeholder")
    monkeypatch.setenv("GEMINI_API_KEY", "gm-test-placeholder")
    groq = httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})
    gemini = httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "hi"}]}}]})
    with patch.object(ssl, "create_default_context", side_effect=AssertionError("certificates loaded again")), \
         patch.object(httpx.AsyncClient, "post", AsyncMock(side_effect=[groq, gemini])):
        assert await llm.groq_chat("sys", "user") == "hi"
        assert await llm.gemini_generate([{"text": "x"}]) == "hi"


def test_shared_ssl_context_still_verifies_certificates():
    import ssl
    assert llm._SSL_CONTEXT.verify_mode == ssl.CERT_REQUIRED and llm._SSL_CONTEXT.check_hostname
