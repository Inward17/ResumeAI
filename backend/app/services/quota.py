"""
Per-workspace daily quotas (MongoDB) and a per-user request rate limit (memory)
for the routes that spend money on external APIs: resume uploads (Gemini) and
AI calls (Groq interview questions and fact checks).

Every route that spends a quota goes through ``use_quota``, so it is also where
unverified email/password accounts are stopped (``require_verified_email``).
"""
import os
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from pymongo import ReturnDocument

from app.database import db

# kind: (env var, default per day, what the limit counts)
QUOTAS = {
    "resume_upload": ("QUOTA_RESUME_UPLOADS_PER_DAY", 500, "resume uploads"),
    "ai_call": ("QUOTA_AI_CALLS_PER_DAY", 300, "AI calls"),
    # Verify / Retry on one candidate (verification at upload is covered by the upload quota)
    "verification": ("QUOTA_VERIFICATIONS_PER_DAY", 300, "verification runs"),
}


# Retention of the daily counters (TTL index in app.database), for the 30-day history in Settings
HISTORY_DAYS = 35


def quota_limit(kind: str) -> int:
    env, default, _ = QUOTAS[kind]
    return int(os.getenv(env, str(default)))


VERIFY_EMAIL_DETAIL = "Verify your email address before using AI screening features."


def require_verified_email(user) -> None:
    """403 for a person signed in with an unverified email address.

    Workspace API keys (``user.org_id`` set) pass: only verified owners/admins can create them.
    AUTH_DISABLED's dev user and Google sign-ins carry email_verified=True.
    """
    if user.org_id is None and not user.email_verified:
        raise HTTPException(403, VERIFY_EMAIL_DETAIL)


async def use_quota(org_id: str, kind: str, amount: int = 1, feature: str = None, *, user):
    """Count ``amount`` against the workspace's limit for today (UTC); 429 if it would go over.

    ``user`` is the caller; an unverified email gets 403 before anything is counted.
    ``feature`` (e.g. "fact_checker") is also counted in the same daily doc, for usage by feature.
    """
    require_verified_email(user)
    label = QUOTAS[kind][2]
    limit = quota_limit(kind)
    now = datetime.now(timezone.utc)
    resets_at = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    key = {"_id": f"{org_id}:{kind}:{now.date().isoformat()}"}
    inc = {"count": amount}
    if feature:
        inc[f"features.{feature}"] = amount
    # Atomic $inc, then give the units back if that took us over the limit
    doc = await db.usage_quotas.find_one_and_update(
        key,
        {"$inc": inc,
         "$setOnInsert": {"org_id": org_id, "kind": kind,
                          # TTL index (app.database) removes old days
                          "expires_at": (resets_at + timedelta(days=HISTORY_DAYS)).replace(tzinfo=None)}},
        upsert=True, return_document=ReturnDocument.AFTER,
    )
    if doc["count"] > limit:
        await refund_quota(org_id, kind, amount, feature)
        used = doc["count"] - amount
        raise HTTPException(429, (
            f"Daily limit reached: your workspace can make {limit} {label} per day "
            f"and has used {used}" + (f" ({amount} requested)" if amount > 1 else "") +
            f". The limit resets at 00:00 UTC ({resets_at.strftime('%Y-%m-%d %H:%M')} UTC)."
        ))


async def usage_today(org_id: str) -> dict:
    """{kind: {used, limit, label}} for today (UTC)."""
    today = datetime.now(timezone.utc).date().isoformat()
    out = {}
    for kind, (_, _, label) in QUOTAS.items():
        doc = await db.usage_quotas.find_one({"_id": f"{org_id}:{kind}:{today}"}, {"count": 1}) or {}
        out[kind] = {"used": doc.get("count", 0), "limit": quota_limit(kind), "label": label}
    return out


async def refund_quota(org_id: str, kind: str, amount: int = 1, feature: str = None):
    """Give back units charged by ``use_quota`` today (UTC) for work that did not run."""
    inc = {"count": -amount}
    if feature:
        inc[f"features.{feature}"] = -amount
    await db.usage_quotas.update_one({"_id": f"{org_id}:{kind}:{datetime.now(timezone.utc).date().isoformat()}"}, {"$inc": inc})


# ponytail: in-memory sliding window, so each process (API server, worker
# replicas) keeps its own count and restarts reset it; move to Redis or a
# Mongo counter if the backend runs more than one API process.
_hits = defaultdict(deque)


def rate_limit(uid: str, bucket: str):
    """At most RATE_LIMIT_PER_MINUTE requests per user per bucket in any 60 seconds; 429 otherwise."""
    limit = int(os.getenv("RATE_LIMIT_PER_MINUTE", "30"))
    now = time.monotonic()
    hits = _hits[(uid, bucket)]
    while hits and now - hits[0] >= 60:
        hits.popleft()
    if len(hits) >= limit:
        wait = int(60 - (now - hits[0])) + 1
        raise HTTPException(429, f"Too many requests: at most {limit} per minute. Try again in {wait} seconds.",
                            headers={"Retry-After": str(wait)})
    hits.append(now)
