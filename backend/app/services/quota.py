"""
Per-workspace daily quotas and a per-user request rate limit, both in MongoDB so
every backend instance shares them, for the routes that spend money on external APIs: resume uploads (Gemini) and
AI calls (Groq interview questions and fact checks).

Every route that spends a quota goes through ``use_quota``, so it is also where
unverified email/password accounts are stopped (``require_verified_email``).
"""
import logging
import os
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from pymongo import ReturnDocument
from pymongo.errors import PyMongoError

from app import telemetry
from app.database import db

logger = logging.getLogger(__name__)

# kind: (env var, default per day, what the limit counts)
QUOTAS = {
    "resume_upload": ("QUOTA_RESUME_UPLOADS_PER_DAY", 500, "resume uploads"),
    "ai_call": ("QUOTA_AI_CALLS_PER_DAY", 300, "AI calls"),
    # Verify / Retry on one candidate (verification at upload is covered by the upload quota)
    "verification": ("QUOTA_VERIFICATIONS_PER_DAY", 300, "verification runs"),
    # Emails sent with the server's (or workspace's) Composio mail account: invites, interview emails
    "email": ("QUOTA_EMAILS_PER_DAY", 30, "emails sent"),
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
    ``None`` means no signed-in person (a public page acting for the workspace).
    """
    if user is not None and user.org_id is None and not user.email_verified:
        raise HTTPException(403, VERIFY_EMAIL_DETAIL)


async def use_quota(org_id: str, kind: str, amount: int = 1, feature: str = None, *, user):
    """Count ``amount`` against the workspace's limit for today (UTC); 429 if it would go over.

    ``user`` is the caller; an unverified email gets 403 before anything is counted.
    Pass ``user=None`` only for work started from a public page (no signed-in person).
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
        telemetry.m.quota_rejections.add(1, {"kind": kind})
        await refund_quota(org_id, kind, amount, feature)
        used = doc["count"] - amount
        raise HTTPException(429, (
            f"Daily limit reached: your workspace can make {limit} {label} per day "
            f"and has used {used}" + (f" ({amount} requested)" if amount > 1 else "") +
            f". The limit resets at 00:00 UTC ({resets_at.strftime('%Y-%m-%d %H:%M')} UTC)."
        ))


def _day_key(owner: str, kind: str) -> str:
    return f"{owner}:{kind}:{datetime.now(timezone.utc).date().isoformat()}"


async def carry_usage(org_id: str, uid: str) -> None:
    """Remember what this workspace used today for a person giving it up (deleting it or handing it over),
    so their next new workspace doesn't start with a fresh allowance. Removed by the TTL index."""
    for kind in QUOTAS:
        doc = await db.usage_quotas.find_one({"_id": _day_key(org_id, kind)}, {"count": 1})
        if (doc or {}).get("count", 0) > 0:
            await db.usage_quotas.update_one(
                {"_id": _day_key(f"user:{uid}", kind)},
                {"$max": {"count": doc["count"]}, "$set": {"expires_at": datetime.utcnow() + timedelta(days=1)}}, upsert=True)


async def start_with_carried_usage(org_id: str, uid: str) -> None:
    """A new workspace starts from what its creator already used today (carry_usage)."""
    for kind in QUOTAS:
        doc = await db.usage_quotas.find_one({"_id": _day_key(f"user:{uid}", kind)}, {"count": 1})
        if doc:
            await db.usage_quotas.update_one(
                {"_id": _day_key(org_id, kind)},
                {"$inc": {"count": doc["count"]},
                 "$setOnInsert": {"org_id": org_id, "kind": kind, "expires_at": datetime.utcnow() + timedelta(days=HISTORY_DAYS)}},
                upsert=True)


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


async def rate_limit(uid: str, bucket: str, fail_open: bool = True):
    """At most RATE_LIMIT_PER_MINUTE requests per user (or IP, API key) per bucket per minute; 429 otherwise.

    Counted in MongoDB (one doc per key per minute, removed by a TTL index), so every
    backend instance shares the count. If the database can't be reached, signed-in
    routes are let through (``fail_open``, logged): they are authenticated already and
    the daily quotas still apply. Routes open to anyone pass ``fail_open=False`` and get a 503.
    """
    limit = int(os.getenv("RATE_LIMIT_PER_MINUTE", "30"))
    now = datetime.now(timezone.utc)
    window = now.replace(second=0, microsecond=0)
    # ponytail: fixed one-minute window, so a burst across a minute boundary can reach 2x the
    # limit; fine for abuse protection, use a sliding log if exact limits ever matter.
    try:
        doc = await db.rate_limits.find_one_and_update(
            {"_id": f"{bucket}:{uid}:{window.strftime('%Y%m%d%H%M')}"},
            {"$inc": {"count": 1},
             "$setOnInsert": {"expires_at": (window + timedelta(minutes=2)).replace(tzinfo=None)}},
            upsert=True, return_document=ReturnDocument.AFTER,
        )
    except PyMongoError:
        logger.warning("Rate limit check failed for bucket %s; %s", bucket,
                       "allowing the request" if fail_open else "refusing the request", exc_info=True)
        if fail_open:
            return
        raise HTTPException(503, "Service temporarily unavailable. Try again shortly.")
    if doc["count"] > limit:
        telemetry.m.rate_limited.add(1, {"bucket": bucket})
        wait = 60 - now.second
        raise HTTPException(429, f"Too many requests: at most {limit} per minute. Try again in {wait} seconds.",
                            headers={"Retry-After": str(wait)})
