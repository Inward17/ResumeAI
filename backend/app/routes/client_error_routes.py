"""
POST /api/client-errors: the frontend reports uncaught browser errors here
(frontend/src/lib/errorReporting.js). Each report becomes a warning log line,
an event on the request's span and a ``resumeai.client_errors`` metric.

No sign-in needed (the public scheduling page can fail too), so it is
rate-limited per IP, the body is capped, and everything is scrubbed again on
the server: query strings, emails, long numbers and link tokens never get stored.
"""
import logging
import re
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from opentelemetry import trace
from pydantic import BaseModel, Field, ValidationError

from app import telemetry
from app.services.quota import rate_limit

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_BODY_BYTES = 16 * 1024

_QUERY = re.compile(r"[?#][^\s)'\"]*")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
_NUMBER = re.compile(r"\d{6,}")
_TOKEN_PATH = re.compile(r"/(schedule|join)/[^/\s]+")
_ERROR_TYPE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,59}$")
# Line breaks and other control characters: the logged message and path stay on one log line
_CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]+")


def scrub(text: Optional[str]) -> Optional[str]:
    """Remove the parts of a browser message that could identify someone or open a link."""
    if not text:
        return text
    text = _QUERY.sub("", text)
    text = _TOKEN_PATH.sub(r"/\1/:token", text)
    text = _EMAIL.sub("[email]", text)
    return _NUMBER.sub("[number]", text)


class ClientError(BaseModel):
    kind: Literal["error", "unhandledrejection", "react"]
    message: str = Field(max_length=1000)
    error_type: Optional[str] = Field(None, max_length=100)
    stack: Optional[str] = Field(None, max_length=8000)
    component_stack: Optional[str] = Field(None, max_length=4000)
    path: Optional[str] = Field(None, max_length=500)


async def _read_capped(request: Request) -> bytes:
    if int(request.headers.get("content-length") or 0) > MAX_BODY_BYTES:
        raise HTTPException(413, "Error report too large")
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(413, "Error report too large")
    return body


@router.post("/client-errors", status_code=204)
async def report_client_error(request: Request):
    ip = request.client.host if request.client else "unknown"
    await rate_limit(f"ip:{ip}", "client_errors", fail_open=False)
    try:
        report = ClientError.model_validate_json(await _read_capped(request))
    except ValidationError:
        raise HTTPException(422, "Invalid error report")

    error_type = report.error_type if report.error_type and _ERROR_TYPE.match(report.error_type) else "Error"
    message = _CONTROL.sub(" ", scrub(report.message))[:500]
    path = _CONTROL.sub(" ", scrub(report.path or ""))[:300]
    stack = scrub(report.stack or report.component_stack or "")[:2000]
    telemetry.m.client_errors.add(1, {"kind": report.kind, "error.type": error_type})
    trace.get_current_span().add_event("client_error", {
        "resumeai.client_error.kind": report.kind, "error.type": error_type,
        "resumeai.client_error.path": path, "exception.message": message, "exception.stacktrace": stack,
    })
    logger.warning("Browser error kind=%s type=%s path=%s message=%s", report.kind, error_type, path, message)
