"""
Cloudflare R2 (private object storage) for original resume files, over its S3 API.

Off unless R2_ENDPOINT, R2_BUCKET, R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY are all set.
Only three calls are needed (put, get, delete), so requests are signed here (AWS Signature
Version 4, region "auto") instead of adding an S3 client library. The bucket stays private:
files reach people only through the API, which checks permissions and blind screening.
"""
import hashlib
import hmac
import logging
import os
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from app.services.http_retry import with_retry

logger = logging.getLogger(__name__)

SETTINGS = ("R2_ENDPOINT", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")
REGION = "auto"
_TIMEOUT = httpx.Timeout(30, connect=10)
_SSL_CONTEXT = httpx.create_ssl_context()  # loaded once: building it blocks the event loop
_warned = False


class StorageError(OSError):
    """R2 is unreachable, misconfigured or refused the request."""


def _config() -> list[str]:
    return [(os.getenv(name) or "").strip() for name in SETTINGS]


def enabled() -> bool:
    global _warned
    values = _config()
    if any(values) and not all(values) and not _warned:
        _warned = True
        logger.error("Original resumes are NOT being kept: %s not set",
                     ", ".join(n for n, v in zip(SETTINGS, values) if not v))
    return all(values)


def _sign(method: str, key: str, body: bytes, now: datetime) -> tuple[str, dict]:
    """(URL, signed headers) for one request. ``key`` needs no URL encoding (see upload_store.object_key)."""
    endpoint, bucket, access_key, secret = _config()
    url = urlsplit(endpoint)
    if url.scheme != "https" and url.hostname not in ("localhost", "127.0.0.1"):
        raise StorageError("R2_ENDPOINT must start with https://")
    path = f"/{bucket}/{key}"
    stamp, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    digest = hashlib.sha256(body).hexdigest()
    signed = "host;x-amz-content-sha256;x-amz-date"
    request = f"{method}\n{path}\n\nhost:{url.netloc}\nx-amz-content-sha256:{digest}\nx-amz-date:{stamp}\n\n{signed}\n{digest}"
    scope = f"{day}/{REGION}/s3/aws4_request"
    to_sign = f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashlib.sha256(request.encode()).hexdigest()}"
    k = f"AWS4{secret}".encode()
    for part in (day, REGION, "s3", "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"{url.scheme}://{url.netloc}{path}", {
        "x-amz-content-sha256": digest, "x-amz-date": stamp,
        "Authorization": f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={signed}, Signature={signature}"}


async def _request(method: str, key: str, body: bytes = b"", attempts: int = 2) -> httpx.Response:
    if not enabled():
        raise StorageError("R2 is not configured")

    async def send():
        url, headers = _sign(method, key, body, datetime.now(timezone.utc))  # signed again on a retry
        return await client.request(method, url, content=body, headers=headers)

    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT, verify=_SSL_CONTEXT) as client:
            resp = await with_retry(send, attempts=attempts)
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise StorageError(f"R2 {method} failed: {type(e).__name__}") from e
    if resp.status_code >= 400 and resp.status_code != 404:
        raise StorageError(f"R2 {method} failed: HTTP {resp.status_code}")
    return resp


async def put(key: str, body: bytes) -> None:
    if (await _request("PUT", key, body)).status_code == 404:
        raise StorageError("R2 PUT failed: no such bucket")


async def get(key: str) -> bytes | None:
    """The object's bytes, or None when it isn't there."""
    resp = await _request("GET", key)
    return None if resp.status_code == 404 else resp.content


async def delete(key: str) -> None:
    """Delete an object; one that isn't there is fine."""
    await _request("DELETE", key)
