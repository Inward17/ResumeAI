"""
OAuth 2.0 bearer-token authentication.

The frontend signs users in with Firebase Authentication (Google OAuth 2.0 /
OpenID Connect, or email + password) and sends the resulting ID token as
``Authorization: Bearer <token>``. Every API route verifies that token here:
signature against Google's published keys, issuer, audience and expiry.

Plain Google OAuth 2.0 ID tokens (e.g. from Google Identity Services or a
mobile app) are accepted too when GOOGLE_OAUTH_CLIENT_IDS is set.

Configuration (backend .env):
  FIREBASE_PROJECT_ID     Firebase project id (same as REACT_APP_FIREBASE_PROJECT_ID)
  GOOGLE_OAUTH_CLIENT_IDS optional, comma-separated OAuth client ids
  AUTH_DISABLED=true      local development only: skip verification
  ALLOWED_EMAIL_DOMAINS   optional, comma-separated; with ALLOWED_EMAILS, limits who may sign in
  ALLOWED_EMAILS          optional, comma-separated exact addresses
"""
import os
import re
import time
import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, Optional, Tuple

import httpx
from bson import ObjectId
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google.auth import exceptions as google_auth_exceptions
from google.auth import jwt as google_jwt

from app.database import db
from app.org import API_KEY_PREFIX, access, job_filter, require_action, user_for_api_key
from app.services.quota import rate_limit

logger = logging.getLogger(__name__)

FIREBASE_PROJECT_ID = os.getenv("FIREBASE_PROJECT_ID", "").strip()
GOOGLE_OAUTH_CLIENT_IDS = [c.strip() for c in os.getenv("GOOGLE_OAUTH_CLIENT_IDS", "").split(",") if c.strip()]
AUTH_DISABLED = os.getenv("AUTH_DISABLED", "false").lower() == "true"


def _env_set(name: str) -> set:
    return {v.strip().lower().lstrip("@") for v in os.getenv(name, "").split(",") if v.strip()}


# Unset = anyone with a valid token may sign in (and gets a personal workspace)
ALLOWED_EMAIL_DOMAINS = _env_set("ALLOWED_EMAIL_DOMAINS")
ALLOWED_EMAILS = _env_set("ALLOWED_EMAILS")

FIREBASE_CERTS_URL = "https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com"
GOOGLE_CERTS_URL = "https://www.googleapis.com/oauth2/v1/certs"
GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")

bearer_scheme = HTTPBearer(auto_error=False, description="Firebase / Google OAuth 2.0 ID token")


@dataclass
class AuthUser:
    uid: str
    email: Optional[str] = None
    # True only when the identity provider says the address was verified
    email_verified: bool = False
    name: Optional[str] = None
    picture: Optional[str] = None
    provider: Optional[str] = None
    # Set for workspace API keys, which always act inside their own organization
    org_id: Optional[str] = None
    # For workspace API keys: the key's visible prefix, and "mcp" when it calls through /mcp (audit log)
    api_key_prefix: Optional[str] = None
    via: Optional[str] = None


class _CertCache:
    """Caches Google's public signing certificates for as long as Cache-Control allows."""

    def __init__(self):
        self._certs: Dict[str, Tuple[dict, float]] = {}
        self._lock = asyncio.Lock()

    async def get(self, url: str) -> dict:
        certs, expires_at = self._certs.get(url, ({}, 0.0))
        if certs and time.time() < expires_at:
            return certs
        async with self._lock:
            certs, expires_at = self._certs.get(url, ({}, 0.0))
            if certs and time.time() < expires_at:
                return certs
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(url)
                response.raise_for_status()
            match = re.search(r"max-age=(\d+)", response.headers.get("cache-control", ""))
            max_age = int(match.group(1)) if match else 3600
            certs = response.json()
            self._certs[url] = (certs, time.time() + max_age)
            return certs


_cert_cache = _CertCache()


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


async def verify_id_token(token: str) -> AuthUser:
    """Verify a Firebase or Google OAuth 2.0 ID token and return the user it identifies."""
    try:
        # Signature is NOT checked here — only used to pick the issuer's keys below
        unverified = google_jwt.decode(token, verify=False)
    except (ValueError, google_auth_exceptions.GoogleAuthError):
        raise _unauthorized("Malformed token")

    issuer = unverified.get("iss", "")
    if FIREBASE_PROJECT_ID and issuer == f"https://securetoken.google.com/{FIREBASE_PROJECT_ID}":
        certs_url, audience = FIREBASE_CERTS_URL, FIREBASE_PROJECT_ID
    elif GOOGLE_OAUTH_CLIENT_IDS and issuer in GOOGLE_ISSUERS:
        certs_url, audience = GOOGLE_CERTS_URL, GOOGLE_OAUTH_CLIENT_IDS
    else:
        raise _unauthorized("Token issuer is not accepted")

    try:
        certs = await _cert_cache.get(certs_url)
    except httpx.HTTPError as exc:
        logger.error("Could not fetch Google signing certificates: %s", exc)
        raise HTTPException(status_code=503, detail="Authentication service unavailable")

    try:
        # Checks signature, exp/iat (with small clock skew) and audience
        claims = google_jwt.decode(token, certs=certs, audience=audience, clock_skew_in_seconds=10)
    except (ValueError, google_auth_exceptions.GoogleAuthError) as exc:
        logger.info("Rejected ID token: %s", exc)
        raise _unauthorized("Invalid or expired token")
    if claims.get("iss") != issuer:
        raise _unauthorized("Token issuer is not accepted")

    uid =claims.get("user_id") or claims.get("sub")
    if not uid:
        raise _unauthorized("Token has no subject")

    firebase_info = claims.get("firebase") or {}
    return AuthUser(
        uid=uid,
        email=claims.get("email"),
        email_verified=claims.get("email_verified") in (True, "true"),
        name=claims.get("name"),
        picture=claims.get("picture"),
        provider=firebase_info.get("sign_in_provider") or "google",
    )


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
    request: Request = None,
) -> AuthUser:
    """FastAPI dependency: the authenticated user, or 401."""
    if AUTH_DISABLED:
        return AuthUser(uid="dev-user", email="dev@localhost", email_verified=True, name="Local Developer", provider="disabled")
    # Workspace API keys don't depend on the identity provider being configured
    if credentials is not None and credentials.credentials.startswith(API_KEY_PREFIX):
        user = await user_for_api_key(credentials.credentials)
        if not user:
            # Only wrong keys are counted, so an integration's normal traffic is never slowed
            await rate_limit(f"ip:{request.client.host if request and request.client else '?'}", "bad_api_key")
            raise _unauthorized("Invalid or revoked API key")
        return user
    if not FIREBASE_PROJECT_ID and not GOOGLE_OAUTH_CLIENT_IDS:
        logger.error("Auth is enabled but neither FIREBASE_PROJECT_ID nor GOOGLE_OAUTH_CLIENT_IDS is set")
        raise HTTPException(status_code=500, detail="Authentication is not configured on the server")
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _unauthorized("Missing bearer token")
    user = await verify_id_token(credentials.credentials)
    await require_allowed_email(user)
    return user


async def require_allowed_email(user: AuthUser) -> None:
    """403 unless sign-in is open, the verified email is allow-listed, or the user was already let in."""
    if not ALLOWED_EMAIL_DOMAINS and not ALLOWED_EMAILS:
        return
    email = (user.email or "").lower() if user.email_verified else ""
    if email and (email in ALLOWED_EMAILS or email.rsplit("@", 1)[-1] in ALLOWED_EMAIL_DOMAINS):
        return
    if await db.org_members.find_one({"uid": user.uid}, {"_id": 1}):
        return
    if email and await db.invites.find_one(
        {"email": email, "status": "pending", "expires_at": {"$gt": datetime.utcnow()}}, {"_id": 1}
    ):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="This account isn't allowed to use this HireCert workspace. Sign in with a verified, approved "
               "email address, or ask a workspace admin to invite you.",
    )


async def visible_job(job_id: str, user: AuthUser) -> tuple:
    """(job, access) for a job the caller may see; 404 otherwise (other workspaces, or not assigned to a restricted role)."""
    try:
        obj_id = ObjectId(job_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid job ID format")
    acc = await access(user)
    job = await db.jobs.find_one({"_id": obj_id, **job_filter(acc)})
    if not job:
        # 404 rather than 403 so job ids of other organizations aren't revealed
        raise HTTPException(status_code=404, detail="Job not found")
    return job, acc


async def require_job_owner(job_id: str, user: AuthUser = Depends(get_current_user)) -> dict:
    """Dependency for /jobs/{job_id}/... routes: the caller may see the job (candidate.view)."""
    return (await visible_job(job_id, user))[0]


# Actions that upload, look people up or call the AI: never on the sample job (app/routes/onboarding_routes.py),
# whose candidates are fictional and which must hold no real data.
SAMPLE_REFUSED_ACTIONS = {"candidate.upload", "candidate.verify", "ai.run"}
SAMPLE_REFUSED = ("This is the sample job: its candidates are fictional, so it takes no uploads, verification or AI "
                  "requests. Create a job of your own for real resumes.")


def refuse_sample(sample: bool) -> None:
    if sample:
        raise HTTPException(status_code=409, detail=SAMPLE_REFUSED)


def require_job_action(action: str):
    """Dependency factory: the caller may see the job and their role allows ``action`` (app.org.PERMISSIONS)."""
    async def dependency(job_id: str, user: AuthUser = Depends(get_current_user)) -> dict:
        job, acc = await visible_job(job_id, user)
        require_action(acc, action)
        if action in SAMPLE_REFUSED_ACTIONS:
            refuse_sample(job.get("is_sample"))
        return job
    return dependency


async def require_candidate_access(candidate_id: str, user: AuthUser = Depends(get_current_user)) -> None:
    """Dependency for candidate routes: the candidate applied to a job the caller may see."""
    job_ids = await db.applications.distinct("job_id", {"candidate_id": candidate_id})
    owned = []
    for job_id in job_ids:
        try:
            owned.append(ObjectId(job_id))
        except Exception:
            continue
    if not owned or not await db.jobs.find_one({"_id": {"$in": owned}, **job_filter(await access(user))}):
        raise HTTPException(status_code=404, detail="Candidate not found")


async def upsert_user(user: AuthUser) -> dict:
    """Record the user on login so the app has a users collection to build on."""
    now = datetime.utcnow()
    await db.users.update_one(
        {"uid": user.uid},
        {
            "$set": {"email": user.email, "name": user.name, "picture": user.picture,
                     "provider": user.provider, "last_login_at": now},
            "$setOnInsert": {"uid": user.uid, "created_at": now},
        },
        upsert=True,
    )
    return await db.users.find_one({"uid": user.uid}, {"_id": 0})
