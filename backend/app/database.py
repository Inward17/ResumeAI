import os
import logging

import certifi
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ASCENDING, DESCENDING
from pymongo.errors import PyMongoError
from dotenv import load_dotenv

from app.telemetry import mongo_listener

load_dotenv()

logger = logging.getLogger(__name__)

# Local default for development. For a hosted database (MongoDB Atlas, etc.)
# set MONGO_URL to the provider's connection string, e.g.
#   mongodb+srv://<user>:<password>@<cluster>.mongodb.net/?retryWrites=true&w=majority
MONGO_URL = os.getenv("MONGO_URL", "mongodb://localhost:27017")
DB_NAME = os.getenv("DB_NAME", "resume_validator")


def _client_options(url: str) -> dict:
    """Connection options that work for both local and hosted MongoDB."""
    options = {
        "maxPoolSize": int(os.getenv("MONGO_MAX_POOL_SIZE", "50")),
        "minPoolSize": int(os.getenv("MONGO_MIN_POOL_SIZE", "0")),
        "serverSelectionTimeoutMS": int(os.getenv("MONGO_SERVER_SELECTION_TIMEOUT_MS", "10000")),
        "connectTimeoutMS": int(os.getenv("MONGO_CONNECT_TIMEOUT_MS", "10000")),
        "retryWrites": True,
        "appname": "resumeai-backend",
        # Command timings and spans while OpenTelemetry is on (a no-op otherwise)
        "event_listeners": [mongo_listener],
    }
    lowered = url.lower()
    # Hosted clusters use TLS; ship a CA bundle so it works on machines
    # without system certificates (Docker slim images, Windows, macOS python.org builds).
    if lowered.startswith("mongodb+srv://") or "tls=true" in lowered or "ssl=true" in lowered:
        options["tlsCAFile"] = certifi.where()
    return options


client = AsyncIOMotorClient(MONGO_URL, **_client_options(MONGO_URL))
db = client[DB_NAME]


async def get_db():
    """FastAPI dependency to get database"""
    return db


async def ping_database(log_success: bool = True) -> bool:
    """Check connectivity at startup so a bad MONGO_URL is reported immediately (also used by /health)."""
    try:
        await client.admin.command("ping")
        if log_success:
            logger.info("Connected to MongoDB database '%s'", DB_NAME)
        return True
    except PyMongoError as exc:
        logger.error("Could not connect to MongoDB (%s): %s", _redacted_url(MONGO_URL), exc)
        return False


def _redacted_url(url: str) -> str:
    """Hide credentials when logging the connection string."""
    if "@" not in url:
        return url
    scheme, rest = url.split("://", 1)
    return f"{scheme}://***@{rest.split('@', 1)[1]}"


# (collection, keys, options) — queries used on hot paths of the upload/verify pipeline.
_INDEXES = [
    ("tasks", [("task_id", ASCENDING)], {"unique": True}),
    ("tasks", [("status", ASCENDING), ("created_at", ASCENDING)], {}),
    # Fair claiming: oldest queued task per workspace (TaskQueue._claim)
    ("tasks", [("status", ASCENDING), ("org_id", ASCENDING), ("created_at", ASCENDING)], {}),
    ("tasks", [("job_id", ASCENDING), ("created_at", DESCENDING)], {}),
    ("tasks", [("job_id", ASCENDING), ("type", ASCENDING), ("created_at", DESCENDING)], {}),
    # Covers the per-status counts the progress poll runs (GET /jobs/{id}/tasks)
    ("tasks", [("job_id", ASCENDING), ("status", ASCENDING)], {}),
    ("tasks", [("job_id", ASCENDING), ("status", ASCENDING), ("type", ASCENDING)], {}),
    ("candidates", [("candidate_id", ASCENDING)], {"unique": True}),
    ("candidates", [("parsed.personal_info.full_name", ASCENDING), ("parsed.personal_info.phone_number", ASCENDING)], {}),
    ("applications", [("job_id", ASCENDING), ("candidate_id", ASCENDING)], {"unique": True}),
    ("applications", [("candidate_id", ASCENDING)], {}),
    # Candidate list: one job's applications newest first, paged
    ("applications", [("job_id", ASCENDING), ("application_date", DESCENDING), ("_id", DESCENDING)], {}),
    ("verification_data", [("candidateId", ASCENDING)], {}),
    # One result per person (and per resume version once results carry one; a missing resumeVersion
    # indexes as null): the first write is insert-only, so two runs can't both create it
    ("verification_data", [("candidateId", ASCENDING), ("resumeVersion", ASCENDING)],
     {"unique": True, "name": "one_verification_per_candidate_version",
      "partialFilterExpression": {"candidateId": {"$exists": True}}}),
    ("verification_data", [("candidate_id", ASCENDING)], {}),
    ("jobs", [("owner_uid", ASCENDING), ("posted_at", DESCENDING)], {}),
    # The same "create job" request sent twice makes one job (Idempotency-Key, app/routes/job_routes.py)
    ("jobs", [("org_id", ASCENDING), ("owner_uid", ASCENDING), ("create_key", ASCENDING)],
     {"unique": True, "name": "one_job_per_create_request", "partialFilterExpression": {"create_key": {"$exists": True}}}),
    ("users", [("uid", ASCENDING)], {"unique": True}),
    ("jobs", [("org_id", ASCENDING), ("posted_at", DESCENDING)], {}),
    # One "Try a sample pipeline" job per workspace (app/routes/onboarding_routes.py)
    ("jobs", [("org_id", ASCENDING)], {"unique": True, "partialFilterExpression": {"is_sample": True},
                                       "name": "one_sample_job_per_org"}),
    # One personal workspace per user, even when the first requests arrive together (app.org.ensure_org)
    ("orgs", [("personal_owner_uid", ASCENDING)], {"unique": True, "name": "one_personal_org_per_user",
                                                   "partialFilterExpression": {"personal_owner_uid": {"$exists": True}}}),
    ("org_members", [("org_id", ASCENDING), ("uid", ASCENDING)], {"unique": True}),
    ("org_members", [("uid", ASCENDING)], {}),
    # Booking calendar events waiting for cleanup (erasure.retry_unsaved_events)
    ("calendar_tombstones", [("next_try_at", ASCENDING)], {}),
    ("invites", [("token", ASCENDING)], {"unique": True}),
    ("invites", [("org_id", ASCENDING), ("status", ASCENDING)], {}),
    # One working invite per address, even when several are created at once
    ("invites", [("org_id", ASCENDING), ("email", ASCENDING)],
     {"unique": True, "name": "one_pending_invite_per_email", "partialFilterExpression": {"status": "pending"}}),
    ("api_keys", [("key_hash", ASCENDING)], {"unique": True}),
    ("api_keys", [("org_id", ASCENDING)], {}),
    ("usage_quotas", [("expires_at", ASCENDING)], {"expireAfterSeconds": 0}),
    ("oauth_states", [("expires_at", ASCENDING)], {"expireAfterSeconds": 0}),
    ("rate_limits", [("expires_at", ASCENDING)], {"expireAfterSeconds": 0}),
    ("github_search_cache", [("expires_at", ASCENDING)], {"expireAfterSeconds": 0}),
    ("invite_email_locks", [("expires_at", ASCENDING)], {"expireAfterSeconds": 0}),
    ("upload_files", [("expires_at", ASCENDING)], {"expireAfterSeconds": 0}),
    # Original resumes kept in R2 (app/services/upload_store.py)
    ("resume_files", [("job_id", ASCENDING), ("candidate_id", ASCENDING)], {}),
    ("resume_files", [("org_id", ASCENDING)], {}),
    ("resume_files", [("tried_at", ASCENDING)], {"partialFilterExpression": {"stored": False}}),
    ("provider_keys", [("org_id", ASCENDING), ("provider", ASCENDING)], {"unique": True}),
    ("user_connections", [("uid", ASCENDING), ("org_id", ASCENDING), ("provider", ASCENDING)], {"unique": True}),
    ("user_connections", [("org_id", ASCENDING)], {}),
    ("slack_connections", [("org_id", ASCENDING)], {"unique": True}),
    ("interviews", [("org_id", ASCENDING), ("start", ASCENDING)], {}),
    ("interviews", [("token_hash", ASCENDING)], {"unique": True, "sparse": True}),
    ("interviews", [("interviewer_uids", ASCENDING), ("status", ASCENDING), ("start", ASCENDING)], {}),
    # Unfinished job deletions (app/routes/job_routes.py finish_job_cleanup)
    ("job_cleanups", [("job_id", ASCENDING)], {"unique": True}),
    ("scorecards", [("job_id", ASCENDING), ("candidate_id", ASCENDING), ("author_uid", ASCENDING)], {"unique": True}),
    # Activity page; the TTL index on `at` is set by app.services.audit.ensure_retention
    ("audit_events", [("org_id", ASCENDING), ("at", DESCENDING)], {}),
    ("audit_events", [("org_id", ASCENDING), ("target.candidate_id", ASCENDING), ("at", DESCENDING)], {}),
]


async def _revoke_repeated_invites():
    """Keep only the newest pending invite per address: older versions could leave several,
    which would stop the one_pending_invite_per_email index from building."""
    async for row in db.invites.aggregate([
        {"$match": {"status": "pending"}},
        {"$sort": {"created_at": -1}},
        {"$group": {"_id": {"org_id": "$org_id", "email": "$email"}, "ids": {"$push": "$_id"}, "n": {"$sum": 1}}},
        {"$match": {"n": {"$gt": 1}}},
    ]):
        await db.invites.update_many({"_id": {"$in": row["ids"][1:]}, "status": "pending"}, {"$set": {"status": "revoked"}})


# STRICT_INDEXES=true: refuse to start when a unique index can't be built (set it in production)
STRICT_INDEXES = os.getenv("STRICT_INDEXES", "false").lower() == "true"


class IndexSetupError(RuntimeError):
    """A unique index could not be built, so duplicates could be stored."""


async def ensure_indexes() -> list:
    """Create indexes idempotently and return the unique ones that failed.

    A plain index failing is a warning. A unique index failing (e.g. legacy duplicates)
    means the app would run without that guarantee: logged as an error, and with
    STRICT_INDEXES=true startup stops.
    """
    try:
        await _revoke_repeated_invites()
    except PyMongoError as exc:
        logger.warning("Could not check for repeated invites: %s", exc)
    failed_unique = []
    for collection, keys, options in _INDEXES:
        try:
            await db[collection].create_index(keys, **options)
        except PyMongoError as exc:
            if options.get("unique"):
                name = options.get("name") or f"{collection}{keys}"
                failed_unique.append(name)
                logger.error("Could not create UNIQUE index %s on %s, duplicates are not prevented: %s",
                             name, collection, exc)
            else:
                logger.warning("Could not create index %s on %s: %s", keys, collection, exc)
    if failed_unique and STRICT_INDEXES:
        raise IndexSetupError(f"Unique indexes missing: {', '.join(failed_unique)}")
    return failed_unique
