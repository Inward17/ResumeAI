"""
Simple search service - ONLY handles web searching
No verification logic - that belongs in verifier.py

DuckDuckGo first. It throttles or returns nothing for datacenter IPs, so an empty
answer can mean "blocked"; verifier.py then asks Firecrawl search (when a key is set).
"""
import os
import re
import asyncio
import logging
from typing import List, Dict, Optional

import httpx
from ddgs import DDGS
from ddgs.exceptions import RatelimitException, TimeoutException

from app.services.http_retry import with_retry
from app.services.provider_keys import key_for

logger = logging.getLogger(__name__)

FIRECRAWL_API_URL = os.getenv("FIRECRAWL_API_URL", "https://api.firecrawl.dev")
FIRECRAWL_SEARCH_TIMEOUT = float(os.getenv("FIRECRAWL_SEARCH_TIMEOUT_SECONDS", "30"))


async def search_web(query: str, field_type: str = None) -> List[Dict]:
    """
    DuckDuckGo search - returns raw results ([] when nothing came back or DuckDuckGo refused)

    Args:
        query: Search query
        field_type: 'education' or 'experience' (for query optimization)

    Returns:
        List of search results with href, title, body
    """
    try:
        return await with_retry(lambda: asyncio.to_thread(_search_sync, query, field_type), attempts=2,
                                retry_on=lambda e: isinstance(e, (RatelimitException, TimeoutException)))
    except Exception as e:
        logger.info("DuckDuckGo search failed (%s)", type(e).__name__)
        return []


def _search_sync(query: str, field_type: str = None) -> List[Dict]:
    """Synchronous search implementation (raises on errors)"""
    search_query = _optimize_query(query, field_type)
    with DDGS() as ddgs:
        return list(ddgs.text(search_query, max_results=5)) or []


async def firecrawl_search(query: str, field_type: str = None) -> Optional[List[Dict]]:
    """Firecrawl web search in DuckDuckGo's result shape; None when not configured or it failed."""
    key = key_for("firecrawl")
    if not key:
        return None
    body = {"query": _optimize_query(query, field_type), "limit": 5}
    try:
        async with httpx.AsyncClient(timeout=FIRECRAWL_SEARCH_TIMEOUT) as http:
            resp = await with_retry(lambda: http.post(f"{FIRECRAWL_API_URL}/v2/search", json=body,
                                                      headers={"Authorization": f"Bearer {key}"}))
        resp.raise_for_status()
        data = resp.json().get("data")
        # v2 answers {"web": [...]}, v1 a plain list
        items = (data.get("web") or []) if isinstance(data, dict) else (data or [])
    except Exception as e:
        logger.warning("Firecrawl search failed (%s)", type(e).__name__)
        return None
    return [{"href": i.get("url"), "title": i.get("title") or "", "body": i.get("description") or ""}
            for i in items if isinstance(i, dict) and i.get("url")]


def _optimize_query(query: str, field_type: str = None) -> str:
    """Optimize search query based on field type"""
    if field_type in ("education", "university"):
        return f'"{query}" official website university'
    elif field_type in ("experience", "company"):
        company = re.sub(r'\s*·.*$', '', query)
        return f'"{company}" official website'
    return query
