"""All AI provider calls go through app.services.llm (one place for keys, retries, telemetry)."""
import json
from pathlib import Path
from unittest.mock import patch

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
