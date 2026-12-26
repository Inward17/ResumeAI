# Existing Tests & Baseline Results

**Baseline Commit:** `main @ fa0ef63`  
**Audit Date:** 2026-12-19

---

## 1. Baseline Execution Summary

| Check | Command | Result | Details |
|---|---|---|---|
| Backend test suite | `backend\venv\Scripts\python.exe -m pytest -q --tb=short` | **PASS** | `1279 passed, 0 failed, 0 skipped, 7309 warnings in 105.67s` |
| Frontend production build | `cd frontend && npm run build` | **PASS** | `vite build` (1802 modules, `34.09s`) + prerendered `/`, `/privacy`, `/terms` |
| Frontend Playwright E2E | `cd frontend && npm run test:e2e` | **FAIL (env)** | `'playwright' is not recognized` — `frontend/node_modules/@playwright/test` is not installed locally yet (runs in CI via `yarn install --frozen-lockfile`). |
| Backend coverage | *(not installed)* | **NOT RUN** | `pytest-cov` is not in `backend/requirements-dev.txt`. |
| Frontend unit/component tests | *(none configured)* | **NOT PRESENT** | No Vitest / Jest / React Testing Library in `frontend/package.json`. |
| Linting / type checking | *(none configured)* | **NOT PRESENT** | No ESLint / TypeScript check scripts in `frontend/package.json`; no Ruff/Flake8/Mypy in `backend/requirements-dev.txt`. |
| Security & dependency scans | *(none configured)* | **NOT PRESENT** | No Semgrep, Bandit, `pip-audit`, or frontend audit step in CI. |

> **Warnings note:** The `7,309` pytest warnings are dominated by Python's repo-wide `datetime.utcnow()` `DeprecationWarning`. Frontend build printed non-blocking staleness notices for `baseline-browser-mapping` and `caniuse-lite`.

---

## 2. Backend Test Harness (`tests/conftest.py`)

- **Isolation:** Forces `MONGO_URL=mongodb://127.0.0.1:1`, `DB_NAME=resumeai_test_unreachable`, and 500 ms timeouts before importing any app module, so any unmocked DB access fails fast.
- **Database mock:** Uses `mongomock-motor` (`AsyncMongoMockClient`) with a fresh DB per test.
- **Auto-patching (`_patch_db`):** Scans `backend/app/**/*.py` for top-level `from app.database import ... db` and patches every matching module (verified by `tests/test_db_patch_targets.py`).
- **Storage & extraction:** Isolates `RESUMES_DIR` to `tmp_path` and patches `ISOLATE_EXTRACTION=False` in-process (subprocess extraction tested separately in `tests/test_extraction_limits.py`).
- **Cache reset (`_fresh_caches`):** Clears `usage_service._cache` and `reports._cache` between tests.
- **HTTP fixtures:** `client` (authenticated as `test_user`), `anon_client` (unauthenticated, real auth dependency), `owned_job_id`, plus sample GitHub/resume/LinkedIn/verification/search/job fixtures.
- **Key limitation:** `mongomock-motor` **does not** execute real MongoDB server-side behaviors: wire-level lock contention across processes, partial-filter unique indexes (`one_verification_per_candidate_version`, `one_sample_job_per_org`, `one_personal_org_per_user`), TTL deletion timing, or real Atlas/TLS connection handling.

### Backend Dev Dependencies (`backend/requirements-dev.txt`)
- Present: `pytest==9.2.0`, `pytest-asyncio==1.5.0`, `mongomock==4.3.0`, `mongomock-motor==0.0.36`, `py-spy==0.4.1`.
- Missing for planned phases: `pytest-cov`, `hypothesis`, `schemathesis`, `bandit`, `semgrep`, `pip-audit`.

---

## 3. Backend Test Inventory (`tests/`, 62 files, ~1,279 tests)

| Category | Test Files (`def test_` count) |
|---|---|
| **Auth, RBAC & Multi-Tenancy** | `test_auth.py` (17), `test_org.py` (13), `test_rbac.py` (11), `test_verified_email.py` (9), `test_security_access.py` (14), `test_security_hardening.py` (13), `test_invite_email_limits.py` (10), `test_no_secrets_in_urls.py` (1), `test_mcp.py` (11) |
| **Queue, Workers & Multi-Instance** | `test_task_queue.py` (24), `test_multi_instance.py` (16), `test_compose_workers.py` (2), `test_blocking_io.py` (3) |
| **Uploads, Parsing & Extraction Safety** | `test_routes_resume.py` (27), `test_quotas_uploads.py` (18), `test_quota_refund_on_503.py` (8), `test_extraction_limits.py` (11), `test_extraction_safety.py` (23), `test_reupload_per_application.py` (11), `test_workspace_candidate_dedup.py` (8) |
| **Verification & External Sources** | `test_unified_verification.py` (21), `test_verification_persist.py` (2), `test_verification_reliability.py` (39), `test_verifier.py` (43), `test_github_v2_units.py` (15), `test_coding_profiles.py` (42), `test_portfolios.py` (45), `test_scraper_parser.py` (14) |
| **Jobs, Scoring, Reports & AI Features** | `test_routes_job.py` (15), `test_routes_api.py` (7), `test_jd_generation.py` (8), `test_cover_letters.py` (31), `test_project_reviews.py` (58), `test_scorecards.py` (28), `test_reports.py` (35), `test_null_role_match.py` (6), `test_backfill_null_role_match.py` (6), `test_unscored_candidates.py` (6), `test_models.py` (12), `test_utils.py` (19) |
| **Privacy, Deletion, Retention & Audit** | `test_candidate_deletion.py` (15), `test_candidate_removal_races.py` (22), `test_job_delete_orphans.py` (9), `test_orphan_applications.py` (4), `test_privacy_rights.py` (19), `test_retention.py` (25), `test_blind_screening.py` (22), `test_audit.py` (25) |
| **Integrations, Scheduling & BYOK** | `test_provider_keys.py` (19), `test_user_connections.py` (24), `test_scheduling.py` (52), `test_onboarding.py` (17), `test_candidate_list_paging.py` (7) |
| **Architecture, Deploy & Telemetry** | `test_db_isolation.py` (2), `test_db_patch_targets.py` (2), `test_import_layers.py` (1), `test_deploy.py` (9), `test_telemetry.py` (25), `test_observability_config.py` (6) |
| **Regressions & Persistence** | `test_application_persistence.py` (18), `test_bug_fixes_2026_10_28.py` (15), `test_bug_fixes_2026_10_30.py` (15), `test_full_system_regression.py` (60) |

---

## 4. Frontend E2E Inventory (`frontend/e2e/`, 37 executed tests)

Configured in `frontend/playwright.config.js` (Desktop Chrome, port `3100`, `VITE_AUTH_DISABLED=true`, all API calls mocked in-browser via `e2e/mock-api.js`):

| Spec File | Note |
|---|---|
| `app.spec.js` | Core navigation, public/noindex SEO, settings tabs, 375px phone horizontal-scroll & viewport-scroll loops |
| `auth-tabs.spec.js` | Multi-tab sign-out sync (same vs different account) |
| `jobs.spec.js` | Create job validation, salary check, Escape focus return |
| `mobile-fields.spec.js` | iOS 16px input font size, keyboard-accessible cards at phone width |
| `pipeline.spec.js` | Sorting, missing-score `"—"` display, filters, status updates, modal, removal, pagination |
| `scores.spec.js` | Score scale, non-numeric / missing `"—"` display across interviews, dashboard, and reports |
| `tour.spec.js` | Product tour focus trap, Escape, focus restoration |
| `journeys.spec.js` | Phase 3 journeys: restricted `interviewer` RBAC UI, upload reject/accept/task failure, external verification failure honesty (incl. LinkedIn), JD generation `503`/draft review, deletion persistence & direct-URL revocation, `401` handling |

> **Phase 3 update:** Verified locally with Playwright Chromium (`43/43` passed: `37` baseline + `6` new journeys).

> **Gap:** No frontend unit/component tests, and `frontend/e2e/` uses mocked APIs only (no real backend + MongoDB E2E in CI). An optional AI-driven Stagehand suite exists on open PR `#207` (`test/stagehand-e2e`), not yet on `main`.

---

## 5. Load Testing Suite (`tests/load/`)

Merged in `#202` and documented in `docs/LOAD_TESTING.md`:
- `tests/load/k6_loadtest.js` (`http_req_failed < 1%`, `p(95) < 500ms`)
- `tests/load/locustfile.py`
- Targets `/health`, `/api/jobs`, `/api/v1/jobs/{id}/candidates`, `/api/v1/jobs/{id}/tasks`, `/api/reports/overview`, and `POST /api/v1/jobs/{id}/upload` (enqueue latency when `RESUME_WORKERS=0`).
