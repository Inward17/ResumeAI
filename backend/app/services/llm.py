"""
The one place that calls the AI providers over HTTP: Groq (chat) and Gemini (generateContent).

Keys come from provider_keys (workspace key, else the server's), are sent in headers only
(never in a URL, SECURITY.md), and every call is traced and counted by telemetry.
Both functions return the model's text or raise AIServiceUnavailable; callers decide what
"AI is down" means for them (never a made-up result).

Resume parsing uses langextract's own Gemini client (app.services.parser) with GEMINI_MODEL.
"""
import logging
import os
from datetime import date
from typing import Optional

import httpx

from app import telemetry
from app.services.http_retry import with_retry
from app.services.provider_keys import key_for
from app.utils.text_utils import UNTRUSTED_NOTE

logger = logging.getLogger(__name__)

# Providers retire models; override with these when one goes
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent"

# Loaded once: httpx otherwise reads the CA bundle again for every new client, which blocks
# the event loop (every other request waits) for ~150 ms per AI call
_SSL_CONTEXT = httpx.create_ssl_context()


class AIServiceUnavailable(Exception):
    """The provider is unreachable, not configured, or gave no usable answer."""


async def groq_chat(system: str, user: str, temperature: float = 0.3, *, json_mode: bool = False,
                    max_tokens: int = 2000, timeout: float = 30, fallback: bool = True) -> str:
    """One Groq chat completion, answered by Gemini when Groq is down or at its limit (``fallback``).

    The system prompt always starts with today's date, which the models don't know ("Jan 2022 to
    present" is otherwise counted wrong), and ends with the untrusted-data note.
    """
    system = f"Today is {date.today():%d %B %Y}.\n{system}\n{UNTRUSTED_NOTE}"
    fallback = fallback and bool(key_for("gemini"))
    try:
        return await _groq(system, user, temperature, json_mode, max_tokens, timeout, attempts=1 if fallback else 2)
    except AIServiceUnavailable:
        if not fallback:
            raise
        return await gemini_generate([{"text": f"{system}\n\n{user}"}], temperature, json_mode=json_mode, timeout=timeout)


@telemetry.ai_call("groq", GROQ_MODEL)
async def _groq(system: str, user: str, temperature: float, json_mode: bool, max_tokens: int, timeout: float,
                attempts: int) -> str:
    api_key = key_for("groq")
    if not api_key:
        raise AIServiceUnavailable("GROQ_API_KEY is not configured")
    payload = {
        "model": GROQ_MODEL,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "temperature": temperature,
        "max_tokens": max_tokens,
        **({"response_format": {"type": "json_object"}} if json_mode else {}),
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=timeout, verify=_SSL_CONTEXT) as client:
            resp = await with_retry(lambda: client.post(GROQ_URL, json=payload, headers=headers), attempts=attempts)
    except Exception as e:
        logger.error("Groq call failed: %s", type(e).__name__)
        raise AIServiceUnavailable(type(e).__name__) from e
    if resp.status_code != 200:
        logger.error("Groq HTTP %d: %s", resp.status_code, resp.text[:300])
        raise AIServiceUnavailable(f"Groq returned HTTP {resp.status_code}")
    try:
        data = resp.json()
        telemetry.ai_usage("groq", data.get("usage"))
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, AttributeError, ValueError) as e:
        logger.error("Groq returned an unreadable answer: %s", type(e).__name__)
        raise AIServiceUnavailable(f"invalid answer ({type(e).__name__})") from e
    if not isinstance(content, str) or not content.strip():
        logger.error("Groq returned an empty answer")
        raise AIServiceUnavailable("empty answer")
    return content


@telemetry.ai_call("gemini", GEMINI_MODEL)
async def gemini_generate(parts: list, temperature: float = 0.2, *, json_mode: bool = True,
                          timeout: float = 60, client: Optional[httpx.AsyncClient] = None) -> str:
    """One Gemini generateContent call (``parts`` may include inline images); tried twice, with
    backoff, on a network error, 429 or 5xx."""
    key = key_for("gemini")
    if not key:
        raise AIServiceUnavailable("GEMINI_API_KEY is not configured")
    payload = {"contents": [{"role": "user", "parts": parts}],
               "generationConfig": {"temperature": temperature,
                                    **({"responseMimeType": "application/json"} if json_mode else {})}}
    own = client is None
    client = client or httpx.AsyncClient(verify=_SSL_CONTEXT)
    try:
        try:
            resp = await with_retry(lambda: client.post(GEMINI_URL.format(GEMINI_MODEL), json=payload,
                                                        headers={"x-goog-api-key": key},
                                                        timeout=httpx.Timeout(timeout, connect=10.0)), attempts=2)
        except httpx.HTTPError as e:
            last = type(e).__name__
        else:
            if resp.status_code != 200:
                last = f"HTTP {resp.status_code}"
            else:
                try:
                    data = resp.json()
                    telemetry.ai_usage("gemini", data.get("usageMetadata"))
                    text = data["candidates"][0]["content"]["parts"][0]["text"]
                except (KeyError, IndexError, TypeError, ValueError, AttributeError) as e:
                    last = f"invalid answer ({type(e).__name__})"
                else:
                    if isinstance(text, str) and text.strip():
                        return text
                    last = "empty answer"
    finally:
        if own:
            await client.aclose()
    logger.warning("Gemini call failed: %s", last)
    raise AIServiceUnavailable(last)
