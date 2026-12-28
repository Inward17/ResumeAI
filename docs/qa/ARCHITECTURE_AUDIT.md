# Architecture Audit

**Baseline Commit:** `main @ fa0ef63` (`Make form fields easier to see and use (#206)`)  
**Audit Date:** 2026-12-19  
**Scope:** Read-only audit of the existing ResumeAI / HireCert repository prior to verification implementation (Phase 0).

---

## 1. High-Level System Architecture

```mermaid
flowchart TB
    Browser["React 19 + Vite 6 SPA\n(frontend/src/)"]
    API["FastAPI Backend\n(backend/app/main.py)\n20 routers + /mcp + 3 public routes"]
    Auth["Auth & Org Layer\n(auth.py, org.py)\nFirebase/Google JWT + rai_ API keys"]
    Queue["MongoDB Task Queue\n(services/task_queue.py)\natomic claim + heartbeat + claim_id"]
    Worker["Worker Process(es)\n(in-process or python -m app.worker)"]
    Mongo[("MongoDB\n(Motor AsyncIOMotorClient)\nAll durable state + uploads + quotas")]
    ExtAI["AI Providers\nGemini (parse, reviews, verdicts)\nGroq (Q&A, fact-check, JD, cover letter)"]
    ExtVer["Verification & Integrations\nGitHub API, Firecrawl, Apify,\nDuckDuckGo, Composio, Google/MS OAuth, Slack"]

    Browser -->|"Authorization: Bearer JWT / rai_..."| API
    API --> Auth
    Auth --> Mongo
    API --> Queue
    API --> Mongo
    Queue --> Worker
    Worker --> Mongo
    Worker --> ExtAI
    Worker --> ExtVer
    API --> ExtAI
    API --> ExtVer
```

---

## 2. Frontend Architecture & Routing

- **Stack:** React 19.2, Vite 6.4 (built as SPA with `scripts/prerender.mjs` prerendering `/`, `/privacy`, `/terms`, plus `dist/404.html` shell).
- **Entry & Services:**
  - `frontend/src/services/api.js` attaches Firebase ID tokens; handles `401` sign-out.
  - Service modules: `jobService.js`, `orgService.js`, `reportService.js`, `schedulingService.js`, `scorecardService.js`.
  - Shared state/helpers in `frontend/src/lib/`: `permissions.js`, `preferences.js`, `statuses.js` (must mirror `backend/app/services/candidate_status.py`), `theme.js`, `errorReporting.js`.
- **Pages & Components (`frontend/src/components/`):**
  - Core hiring flow: `Home.jsx`, `Dashboard.jsx`, `JobPostings.jsx`, `JobModal.jsx`, `CandidatePipeline.jsx`, `CandidateDossier.jsx`, `CandidateModal.jsx`.
  - Screening/AI features: `BlindScreening.jsx`, `CoverLetterSection.jsx`, `FactCheckerBot.jsx`, `ProjectReviews.jsx`, `QAPage.jsx`, `Scorecards.jsx`, `Interviews.jsx`, `Scheduling.jsx`, `PublicSchedule.jsx`.
  - Workspace/Admin: `Settings.jsx` + modular `components/settings/` (`AiSettings.jsx`, `ApiKeysSettings.jsx`, `IntegrationsSettings.jsx`, `RetentionSettings.jsx`, `TeamSettings.jsx`, `UsageSettings.jsx`, `shared.jsx`), `ActivitySettings.jsx`, `CalendarSettings.jsx`, `ObservabilitySettings.jsx`, `Reports.jsx`, `Profile.jsx`, `JoinOrg.jsx`.
  - Shell/UX: `Sidebar.jsx`, `TopNavbar.jsx`, `ProductTour.jsx`, `OnboardingChecklist.jsx`, `ErrorBoundary.jsx`, `ConfigMissing.jsx`, `Legal.jsx`, `NotFound.jsx`.
- **Build check:** `npm run build` (`vite build && node scripts/prerender.mjs`) succeeds; **no** linter (`eslint`) or TypeScript compiler (`tsc`) is configured.

---

## 3. Backend Architecture & API Layer

- **Entrypoint:** `backend/app/main.py`
  - Mounts 20 authenticated routers (94 route decorators total across `backend/app/routes/`):
    - `/api`: `auth_routes`, `jd_routes`, `job_routes`, `interview_questions_routes`, `evaluation_routes`, `scorecard_routes`, `fact_checker_routes`, `org_routes`, `activity_routes`, `reports`, `retention_routes`, `onboarding_routes`, `integration_routes`, `scheduling_routes`, `observability_routes`.
    - `/api/v1`: `resume`, `unified_verification_routes`, `cover_letter_routes`, `project_review_routes`.
  - **Special routes:**
    - `/mcp`: `app.mcp_server.endpoint` (API-key auth only, checked inside endpoint).
    - Public routes (no bearer token): `GET /api/oauth/callback/{provider}`, `GET /api/{token}`, `POST /api/{token}` (scheduling links), plus `client_error_routes` (sign-in optional, rate-limited per IP).
    - Health/liveness: `GET /` (no DB call), `GET /health` (3s MongoDB ping, returns `200`/`503`).
  - **Docs exposure:** `/docs`, `/redoc`, and `/openapi.json` are disabled unless `ENABLE_API_DOCS=true`.
  - **Middleware:** Security headers (`X-Request-ID`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`) and configurable `CORSMiddleware`.
  - **Import layering:** `tests/test_import_layers.py` enforces that only `app.main` and `app.mcp_server` import from `app.routes`.
- **Startup Guard:** `check_auth_disabled_allowed()` refuses to start with `AUTH_DISABLED=true` when deployment env vars (`SPACE_ID`, `RENDER`, `RAILWAY_ENVIRONMENT`, `FLY_APP_NAME`, `K_SERVICE`, `DYNO`), `PORT=7860`, or `ENVIRONMENT`/`APP_ENV=production` are set.
- **Note on recent refactor:** `backend/app/services/github_services/` source files were deleted in the refactor to `github_services_v2/`; only stale `__pycache__/` remains locally.

---

## 4. Authentication, Workspaces & RBAC

- **Authentication (`backend/app/auth.py`):**
  - Verifies Firebase ID tokens and (optionally) Google OAuth 2.0 ID tokens against cached Google X.509/JWK certificates (`_CertCache`, respecting `Cache-Control`).
  - Supports workspace API keys (`rai_<urlsafe-token>`), stored as SHA-256 hashes in `db.api_keys`.
  - Optional allow-lists (`ALLOWED_EMAIL_DOMAINS`, `ALLOWED_EMAILS`) require verified email unless the user is already a member or has a pending invite.
- **Workspaces & RBAC (`backend/app/org.py`):**
  - Every user has one active workspace (`users.org_id`); personal org auto-created on first use.
  - Roles: `owner`, `admin`, `member` (Recruiter), `hiring_manager`, `interviewer`.
  - Restricted roles (`hiring_manager`, `interviewer`) see only jobs where `team_uids` contains their `uid`.
  - Job/candidate access checks (`visible_job`, `require_job_action`, `require_candidate_access`) return **`404`** (not `403`) for resources outside the caller's workspace to avoid revealing IDs.
  - API keys always act with `member` rights inside their creator's workspace and stop working if their creator leaves or drops below `admin`.
  - Sample jobs (`is_sample: true`) refuse `candidate.upload`, `candidate.verify`, and `ai.run` (`409 Conflict`).
  - Workspace deletion sets `orgs.deleting` atomically and rejects workspace operations with `409`.
- **Email verification gate (`services/quota.py`):** `require_verified_email()` returns `403` before charging quota for unverified email/password sign-ins.

---

## 5. Data Model & MongoDB Indexes (`backend/app/database.py`)

Key collections and indexes enforced at startup via `ensure_indexes()` (**note:** index creation failures are logged as warnings, not fatal):

| Collection | Purpose | Key Unique / TTL / Hot Indexes |
|---|---|---|
| `tasks` | Durable queue for uploads, `verify`, and `project_review` | Unique `task_id`; `(status, org_id, created_at)` fair claim; `(job_id, status, type)` covering poll |
| `upload_files` | Raw uploaded bytes (≤ 10 MB, under 16 MB doc cap) | TTL on `expires_at` (`TASK_MAX_QUEUE_AGE_HOURS + 24h`) |
| `candidates` | Deduplicated person per workspace (`full_name` + `phone_number`) | Unique `candidate_id` |
| `applications` | Candidate × job + immutable `resume` snapshot + `status_history` | Unique `(job_id, candidate_id)`; paged `(job_id, application_date, _id)` |
| `verification_data` | Verification results per candidate × `resumeVersion` | Partial unique `one_verification_per_candidate_version` |
| `jobs` | Job postings + `jd_embedding` + `scorecard` template | `(org_id, posted_at)`; partial unique `one_sample_job_per_org` |
| `users` | Signed-in users & active `org_id` | Unique `uid` |
| `orgs` / `org_members` | Workspaces & role membership | Partial unique `one_personal_org_per_user`; unique `(org_id, uid)` |
| `invites` | Single-use 14-day invites | Unique `token` |
| `api_keys` | SHA-256 hashed `rai_` keys | Unique `key_hash` |
| `provider_keys` | Fernet-encrypted BYOK secrets (envelope bound to `org_id`) | Unique `(org_id, provider)` |
| `user_connections` | Encrypted Google/Microsoft OAuth tokens | Unique `(uid, org_id, provider)` |
| `slack_connections` | Encrypted workspace Slack bot token/webhook | Unique `org_id` |
| `oauth_states` | PKCE single-use OAuth states | TTL `expires_at` |
| `usage_quotas` | Daily per-workspace quotas (`resume_upload`, `ai_call`, `verification`, `email`) | TTL `expires_at` (35 days history) |
| `rate_limits` | Per-user/IP/key 1-minute request counters | TTL `expires_at` (2 minutes) |
| `invite_email_locks` | Invite email throttling locks | TTL `expires_at` |
| `interviews` | Scheduled/proposed interviews & public tokens | Sparse unique `token_hash` |
| `scorecards` | Interviewer rubric submissions | Unique `(job_id, candidate_id, author_uid)` |
| `job_cleanups` | Resumable job-deletion tombstones | Unique `job_id` |
| `calendar_tombstones` | Deferred calendar event cleanup | `next_try_at` |
| `audit_events` | Append-only activity log | `(org_id, at)`; TTL managed by `audit.ensure_retention` |

---

## 6. Processing, AI, Embeddings & BYOK

- **Resume Pipeline (`services/resume_pipeline.py`):**
  1. `upload_resumes` validates file type/size/magic bytes, consumes quota, stores bytes in `upload_files`, inserts `tasks` (`status: "queued"`).
  2. `task_queue` claims fairly across workspaces (fewest running first, then oldest queued), runs `RESUME_WORKERS` (default `8`) concurrently, sends heartbeats every `TASK_HEARTBEAT_SECONDS` (`30s`), re-queues stale tasks after `TASK_STALE_SECONDS` (`300s`), up to `TASK_MAX_ATTEMPTS` (`3`).
  3. Worker uses `upload_store.local_copy()` (temp dir removed in `finally`), parses via Gemini (`services/parser.py`), computes FastEmbed `all-MiniLM-L6-v2` (384-dim) section embeddings (`services/embedding_service.py`), runs `unified_verification` in parallel (GitHub v2 15-step pipeline, LinkedIn Firecrawl → Apify fallback, DuckDuckGo → Firecrawl search, coding profiles, portfolios), and writes `applications` with unified skill scores (0–10 in DB, displayed 0–100 on UI; `null` = not available).
- **BYOK (`services/provider_keys.py`):**
  - Fernet-encrypted JSON envelope `{"v": 1, "org_id": ..., "value": ...}` refuses decryption for any other `org_id`.
  - Loaded **fresh from MongoDB** per request/task into a `ContextVar` (no stale cross-instance key cache).
- **Project Reviews (`services/project_reviews/runner.py`):** Runs via `task_queue` (`type: "project_review"`) on `main` (fixed in `#167`).
- **Retention & Erasure (`services/retention.py`, `services/candidate_removal.py`, `services/job_deletion.py`, `services/workspace_deletion.py`, `services/erasure.py`):**
  - Coordinated `removing` / `booking` leases prevent deletion racing with calendar booking.
  - Retention sweep uses a MongoDB lease (`locks._id = "retention"`).
  - Resumable job/workspace deletion via `job_cleanups` and `orgs.deleting`.

---

## 7. CI/CD & Deployment Configuration

- **`.github/workflows/ci-cd.yml`:**
  - Runs on `pull_request`, `push` to `main`, `release` (`published`), and `workflow_dispatch`.
  - Jobs:
    - `backend-tests`: Python 3.13, CPU PyTorch, `MONGO_URL=mongodb://127.0.0.1:1`, `AUTH_DISABLED=false`, `pytest -q`.
    - `frontend-build`: Node 24, `yarn install --frozen-lockfile`, `yarn build` (GitHub Pages artifact).
    - `frontend-e2e`: Node 24, Playwright Chromium against `mock-api.js`, `yarn test:e2e`.
    - `docker-build`: `docker compose build` + `docker compose -f docker-compose.yml -f docker-compose.worker.yml config -q`.
    - `deploy-frontend` (GitHub Pages) & `deploy-backend` (Hugging Face Docker Space): only on GitHub Release or manual `workflow_dispatch` on `main`.
- **Other workflows:** `cla.yml`, `keep-warm.yml`.
- **Gaps in CI:** No real MongoDB integration test job, no frontend unit tests, no lint/typecheck, no SAST (`semgrep`/`bandit`), no dependency audit (`pip-audit`/`yarn audit`), no Hypothesis/Schemathesis jobs, no coverage reporting.
