import asyncio
import json
import os
import logging
import re
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv
from pymongo.errors import ConnectionFailure

# Load environment variables before app modules read them
load_dotenv()

# Windows consoles default to cp1252, and logging an emoji there raises inside
# request handlers; never let a log line break a request
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

from app.auth import AUTH_DISABLED, AuthUser, get_current_user
from app.services import embedding_service, provider_keys, resume_pipeline, retention
from app.database import STRICT_INDEXES, IndexSetupError, client, ensure_indexes, ping_database
from app.services import audit
from app.services.task_queue import RESUME_WORKERS, task_queue
from app import mcp_server, telemetry
from app.routes import resume, unified_verification_routes, job_routes, interview_questions_routes, evaluation_routes, fact_checker_routes, auth_routes, org_routes, cover_letter_routes, project_review_routes, scorecard_routes, integration_routes, scheduling_routes, jd_routes, reports, retention_routes, scoring_routes, activity_routes, onboarding_routes, client_error_routes, observability_routes

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)


# Set by hosting platforms: Hugging Face Spaces, Render, Railway, Fly.io, Cloud Run, Heroku
DEPLOYMENT_ENV_VARS = ("SPACE_ID", "RENDER", "RAILWAY_ENVIRONMENT", "FLY_APP_NAME", "K_SERVICE", "DYNO")


def check_auth_disabled_allowed():
    """Refuse to start with AUTH_DISABLED on a deployment.

    A hosting platform's own variable, the Docker image's default port 7860, or
    ENVIRONMENT/APP_ENV=production means this isn't a local development server.
    """
    deployed = (
        any(os.getenv(name) for name in DEPLOYMENT_ENV_VARS)
        or os.getenv("PORT") == "7860"
        or "production" in (os.getenv("ENVIRONMENT", "").lower(), os.getenv("APP_ENV", "").lower())
    )
    if AUTH_DISABLED and deployed:
        raise RuntimeError("AUTH_DISABLED=true is for local development only; refusing to start on a deployment")


@asynccontextmanager
async def lifespan(app: FastAPI):
    check_auth_disabled_allowed()
    # OpenTelemetry, when OTEL_EXPORTER_OTLP_ENDPOINT or OTEL_ENABLED is set (docs/OBSERVABILITY.md)
    telemetry.setup(app)
    if AUTH_DISABLED:
        logger.warning("AUTH_DISABLED=true — API is open to anyone. Never use this in production.")
    if await ping_database():
        await ensure_indexes()
        await audit.ensure_retention()
    elif STRICT_INDEXES:
        # Index creation isn't tried again later, so starting now could serve writes without those guarantees
        raise IndexSetupError("STRICT_INDEXES=true and MongoDB can't be reached, so the unique indexes can't be checked")
    embedding_service.warm_up()
    # RESUME_WORKERS=0 runs an API-only process (pair it with `python -m app.worker`)
    task_queue.start(resume_pipeline.process_resume_task, RESUME_WORKERS)
    # Workspace retention policies; every instance runs it, a Mongo lease lets one act per interval
    retention_task = retention.start()
    async with mcp_server.mcp.session_manager.run():
        yield
    if retention_task:
        retention_task.cancel()
    await task_queue.stop()
    # Close MongoDB connection on shutdown
    client.close()
    telemetry.shutdown()


async def reject_unencodable_text(request: Request):
    """422 for JSON text with half a surrogate pair: neither MongoDB nor a JSON response can hold it.

    Pydantic lets it through because the body is parsed by json.loads. Only bodies that could contain
    one (an escape, or its UTF-8 bytes) are checked, and only those FastAPI has already read for the
    route: one that reads its own body does so with its own size and rate limits, and checks the text itself.
    """
    body = getattr(request, "_body", None)  # Starlette's own cache of a body that has been read
    if body is None or "json" not in request.headers.get("content-type", ""):
        return
    if b"\\ud" not in body.lower() and b"\xed" not in body:
        return
    try:
        json.dumps(await request.json(), ensure_ascii=False).encode()
    except UnicodeEncodeError:
        raise RequestValidationError([{"type": "string_unicode", "loc": ("body",),
                                       "msg": "Text contains characters that can't be saved"}])
    except ValueError:  # not JSON at all: the route's own parsing answers that
        return


# Create app
# API docs are off unless ENABLE_API_DOCS=true, so a deployment doesn't publish its schema
_docs = os.getenv("ENABLE_API_DOCS", "false").lower() == "true"
app = FastAPI(
    title="ResumeAI Backend",
    lifespan=lifespan,
    dependencies=[Depends(reject_unencodable_text)],
    docs_url="/docs" if _docs else None,
    redoc_url="/redoc" if _docs else None,
    openapi_url="/openapi.json" if _docs else None,
    telemetry=telemetry.FASTAPI_TELEMETRY,
)


@app.exception_handler(RequestValidationError)
async def invalid_request(request, exc: RequestValidationError):
    """FastAPI's 422 without the rejected input.

    Echoing it turned some bad requests into a 500 (NaN and lone surrogates can't be sent back as
    JSON) and could return a secret the caller had just posted. json.dumps escapes non-ASCII.
    """
    detail = [{"type": e["type"], "loc": e["loc"], "msg": e["msg"]} for e in exc.errors()]
    return Response(json.dumps({"detail": detail}), status_code=422, media_type="application/json")


_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{8,64}")


@app.middleware("http")
async def security_headers(request, call_next):
    # A request id ties audit events to one request; a proxy's X-Request-ID is kept if it looks like one
    rid = request.headers.get("x-request-id", "")
    rid = rid if _REQUEST_ID.fullmatch(rid) else uuid.uuid4().hex
    audit.request_id.set(rid)
    response = await call_next(request)
    response.headers["X-Request-ID"] = rid
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    return response


# CORS
CORS_ORIGINS = os.getenv("CORS_ORIGINS", "http://localhost:3000,http://localhost:8000")
@app.exception_handler(ConnectionFailure)
async def _database_down(request, exc):
    """The database can't be reached: say so, instead of a bare 500 (public pages show the message)."""
    logging.getLogger(__name__).error("Database unreachable: %s", type(exc).__name__)
    return JSONResponse({"detail": "The service is temporarily unavailable. Try again in a minute."}, status_code=503)


app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in CORS_ORIGINS.split(",") if o.strip()],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

async def workspace_provider_keys(user: AuthUser = Depends(get_current_user)):
    """Provider calls made for this request use the caller's workspace keys (app.services.provider_keys)."""
    await provider_keys.use_user(user)


# Every API route requires a valid OAuth 2.0 bearer token
authenticated = [Depends(get_current_user), Depends(workspace_provider_keys)]

# Include routers
app.include_router(auth_routes.router, prefix="/api", dependencies=authenticated)
app.include_router(resume.router, prefix="/api/v1", dependencies=authenticated)
app.include_router(unified_verification_routes.router, prefix="/api/v1", dependencies=authenticated)
app.include_router(cover_letter_routes.router, prefix="/api/v1", dependencies=authenticated)
app.include_router(project_review_routes.router, prefix="/api/v1", dependencies=authenticated)
app.include_router(jd_routes.router, prefix="/api", dependencies=authenticated)
app.include_router(job_routes.router, prefix="/api", dependencies=authenticated)
app.include_router(interview_questions_routes.router, prefix="/api", dependencies=authenticated)
app.include_router(evaluation_routes.router, prefix="/api", dependencies=authenticated)
app.include_router(scorecard_routes.router, prefix="/api", dependencies=authenticated)
app.include_router(fact_checker_routes.router, prefix="/api", dependencies=authenticated)
app.include_router(org_routes.router, prefix="/api", dependencies=authenticated)
app.include_router(activity_routes.router, prefix="/api", dependencies=authenticated)
app.include_router(reports.router, prefix="/api", dependencies=authenticated)
app.include_router(scoring_routes.router, prefix="/api", dependencies=authenticated)
app.include_router(retention_routes.router, prefix="/api", dependencies=authenticated)
app.include_router(onboarding_routes.router, prefix="/api", dependencies=authenticated)
app.include_router(integration_routes.router, prefix="/api", dependencies=authenticated)
app.include_router(scheduling_routes.router, prefix="/api", dependencies=authenticated)
app.include_router(observability_routes.router, prefix="/api", dependencies=authenticated)
# MCP for AI assistants: workspace API keys only, checked inside the endpoint (app.mcp_server)
app.add_route("/mcp", mcp_server.endpoint, include_in_schema=False)

# The only routes without a bearer token: the OAuth provider's redirect back (authenticated by its
# signed, single-use state) and the candidate's scheduling page (by its random, hashed, expiring link)
app.include_router(integration_routes.public_router, prefix="/api")
app.include_router(scheduling_routes.public_router, prefix="/api")
# Browser error reports: sign-in optional (errors also happen on the public pages); rate-limited per IP
app.include_router(client_error_routes.router, prefix="/api")


@app.get("/")
async def root():
    """Liveness: the process is serving requests (no database call)"""
    return {
        "service": "resumeai-backend",
        "time": datetime.utcnow().isoformat()
    }


HEALTH_PING_TIMEOUT = 3  # seconds


@app.get("/health", include_in_schema=False)
async def health():
    """Readiness: 200 when MongoDB answers a ping in time, 503 otherwise. No auth, no details."""
    try:
        ready = await asyncio.wait_for(ping_database(log_success=False), timeout=HEALTH_PING_TIMEOUT)
    except Exception:  # timeout or driver error: not ready, never a 500
        ready = False
    if ready:
        return {"status": "ok"}
    return JSONResponse({"status": "unavailable"}, status_code=503)
