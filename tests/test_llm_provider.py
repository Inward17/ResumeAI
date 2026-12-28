"""Unit tests for github_services_v2.llm.llm_provider (Issue #216)."""
import asyncio
import json
from unittest.mock import AsyncMock, patch

from app.services.github_services_v2.llm import llm_provider
from app.services.llm import AIServiceUnavailable


def test_parse_json_valid_fenced_and_invalid():
    raw = '```json\n{"verdict": "SUSPICIOUS", "reasoning": "Overlap", "confidence": 0.8}\n```'
    assert llm_provider._parse_json(raw) == {
        "verdict": "SUSPICIOUS",
        "reasoning": "Overlap",
        "confidence": 0.8,
    }
    assert llm_provider._parse_json("not-json") is None
    assert llm_provider._parse_json(json.dumps({"other": 1})) is None
    assert llm_provider._parse_json(json.dumps({"verdict": "COPIED", "confidence": None})) is None


async def test_escalate_to_llm_skips_outside_similarity_band():
    with patch.object(llm_provider, "_call_llm", new=AsyncMock()) as call_mock:
        assert await llm_provider.escalate_to_llm("a", "s", "b", "r", 0.50, "fn") is None
        assert await llm_provider.escalate_to_llm("a", "s", "b", "r", 0.95, "fn") is None
        call_mock.assert_not_called()


async def test_escalate_to_llm_truncates_and_returns_parsed_verdict():
    huge = "x" * 10000
    expected = {"verdict": "ORIGINAL", "reasoning": "Distinct", "confidence": 0.9}
    with patch.object(llm_provider, "gemini_generate", new=AsyncMock(return_value=json.dumps(expected))) as gem:
        result = await llm_provider.escalate_to_llm("repo-a", huge, "repo-b", huge, 0.82, "foo, bar")
    assert result == expected
    prompt_text = gem.call_args[0][0][0]["text"]
    assert "<candidate_data>" in prompt_text
    assert len(prompt_text) < 10000


async def test_call_llm_falls_back_to_groq_on_unavailable_or_bad_verdict():
    groq_ok = json.dumps({"verdict": "COPIED", "reasoning": "Exact clone", "confidence": 0.92})
    with (
        patch.object(llm_provider, "gemini_generate", new=AsyncMock(side_effect=AIServiceUnavailable("down"))),
        patch.object(llm_provider, "groq_chat", new=AsyncMock(return_value=groq_ok)),
    ):
        assert await llm_provider._call_llm("msg") == {
            "verdict": "COPIED",
            "reasoning": "Exact clone",
            "confidence": 0.92,
        }

    with (
        patch.object(llm_provider, "gemini_generate", new=AsyncMock(return_value='{"wrong": 1}')),
        patch.object(llm_provider, "groq_chat", new=AsyncMock(return_value=groq_ok)),
    ):
        assert (await llm_provider._call_llm("msg"))["verdict"] == "COPIED"


async def test_call_llm_and_timeout_return_none_when_all_providers_fail():
    with (
        patch.object(llm_provider, "gemini_generate", new=AsyncMock(side_effect=AIServiceUnavailable("g down"))),
        patch.object(llm_provider, "groq_chat", new=AsyncMock(side_effect=AIServiceUnavailable("q down"))),
    ):
        assert await llm_provider._call_llm("msg") is None

    with patch.object(llm_provider, "_call_llm", new=AsyncMock(side_effect=asyncio.TimeoutError())):
        assert await llm_provider.escalate_to_llm("a", "s", "b", "r", 0.80, "fn") is None

    with patch.object(llm_provider, "_call_llm", new=AsyncMock(side_effect=RuntimeError("boom"))):
        assert await llm_provider.escalate_to_llm("a", "s", "b", "r", 0.80, "fn") is None
