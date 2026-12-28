# Testing Infrastructure & Baseline Coverage (Phase 1)

**Baseline Commit:** `main @ fa0ef63`  
**Date:** 2026-12-19

---

## 1. Test Commands

### Backend (from repository root)
```powershell
# Full unit/route test suite (existing conftest.py preserved unchanged)
backend\venv\Scripts\python.exe -m pytest -q

# With baseline coverage (no threshold enforced yet)
$env:FIREBASE_PROJECT_ID='ci-test'
backend\venv\Scripts\python.exe -m pytest -q --cov=backend/app --cov-report=term-missing --cov-report=json:coverage/backend-coverage.json
```

> **Linux/macOS / CI equivalent:** `FIREBASE_PROJECT_ID=ci-test pytest -q --cov=backend/app --cov-report=term-missing`

### Frontend (from `frontend/`)
```bash
yarn test              # Vitest unit/component/service tests (single run)
yarn test:watch        # Vitest watch mode
yarn test:coverage     # Vitest with v8 coverage (text + coverage/coverage-summary.json)
yarn test:e2e          # Playwright E2E tests against mock-api.js
yarn build             # Production Vite 8 build + prerender (unchanged)
```

> **Node version note:** `@firebase/ai@3.2.0` declares `node >= 24.12.0` (matching CI's Node 24). On Node `22.x`, pass `--ignore-engines` when running `yarn install` / `yarn add`.

---

## 2. Infrastructure Added in Phase 1

- **Backend:**
  - Pinned `pytest-cov==7.1.0` and `coverage==7.18.0` in `backend/requirements-dev.txt`.
  - Added `[tool.coverage.run]` / `[tool.coverage.report]` to `pyproject.toml` (`source = ["backend/app"]`, `show_missing = true`, **no** `fail_under` threshold yet).
  - `tests/conftest.py` preserved **unchanged** (`mongomock-motor`, unreachable `MONGO_URL`, `_patch_db`, temp storage, cache reset).
- **Frontend:**
  - Added dev dependencies (`vitest`, `@vitest/coverage-v8`, `@testing-library/react`, `@testing-library/user-event`, `@testing-library/jest-dom`, `@testing-library/dom`, `jsdom`).
  - Added standalone `frontend/vitest.config.mjs` (kept `vite.config.js` **unchanged** so production builds cannot be affected).
  - Added `frontend/src/test/setup.js` (`@testing-library/jest-dom/vitest` + `cleanup()`).
  - Added `test`, `test:watch`, and `test:coverage` scripts to `frontend/package.json`.
  - Initial 5 test suites (`12` tests): `statuses.test.js`, `api.test.js`, `permissions.test.jsx`, `common.test.jsx`, `jobService.test.js`.
- **Ignore rules:** Added `/frontend/coverage`, `.coverage`, and `.coverage.*` to `.gitignore`.

---

## 3. Baseline Coverage (No Threshold Enforced)

### Backend (`backend/app`, 11,106 statements)
- **Overall:** **85.7%** (`9,514 / 11,106` statements covered)
- **High-priority modules:**
  - `quota.py`: **100%**
  - `status_history.py`: **100%**
  - `text_utils.py`: **98%**
  - `upload_store.py`: **98%**
  - `task_queue.py`: **95%**
  - `verifier.py`: **95%**
  - `unified_verification.py`: **94%**
  - `workspace_deletion.py`: **94%**
  - `provider_keys.py`: **93%**
  - `retention.py`: **92%**
  - `resume_pipeline.py`: **84.3%**
- **Lowest-coverage modules (targets for Phases 2–5):**
  1. `services/github_services_v2/analysis/code_similarity.py`: **29.8%** (`84/282`)
  2. `services/github_services_v2/analysis/behavioral_analysis.py`: **32.3%** (`43/133`)
  3. `services/interview_questions_service.py`: **36.9%** (`41/111`)
  4. `services/github_services_v2/llm/llm_provider.py`: **37.4%** (`34/91`)
  5. `services/embedding_service.py`: **39.2%** (`29/74`)
  6. `services/fact_checker_service.py`: **47.8%** (`161/337`)
  7. `worker.py`: **48.6%** (`18/37`)
  8. `services/github_services_v2/github_client.py`: **52.3%** (`102/195`)
  9. `services/github_services_v2/github_service.py`: **58.4%** (`115/197`)
  10. `services/github_services_v2/matching/project_matcher.py`: **66.9%** (`87/130`)
  11. `database.py`: **72.1%** (`31/43`)
  12. `services/linkedinScraper.py`: **76.1%** (`67/88`)

### Frontend (`frontend/src`, v8 coverage)
- **Overall:** **4.04% statements / 2.36% branches / 1.64% functions / 4.61% lines** (initial foundation only; 5 suites / 12 tests).
- **Covered modules so far:**
  - `lib/statuses.js`: **100%**
  - `lib/utils.js`: **100%**
  - `services/api.js`: **100% stmts / 100% lines** (`88%` branches)
  - `lib/permissions.js`: **92.85% stmts / 100% lines**
  - `components/common.jsx`: **32.82% stmts**
  - `services/jobService.js`: **23.1% stmts**

---

## 4. Test-Hygiene Finding Discovered During Phase 1

- **R-18:** Running `pytest --cov=backend/app` locally *without* `FIREBASE_PROJECT_ID` set fails 4 tests (`test_jd_generation.py::test_requires_sign_in`, `test_observability_config.py::test_requires_sign_in`, `test_reports.py::TestRoutes::test_requires_sign_in`, `test_scorecards.py::TestCountsAndApiKeys::test_api_key_works_in_its_own_workspace_only`) with `500` instead of `401` (`Auth is enabled but neither FIREBASE_PROJECT_ID nor GOOGLE_OAUTH_CLIENT_IDS is set`).
  - **Root cause:** `backend/app/auth.py:40` reads `FIREBASE_PROJECT_ID` at module import time. When `app.auth` is imported before `app.main` calls `load_dotenv()`, it evaluates to `""`.
  - **Verification:** Re-running the same failing tests together with `test_auth.py` and `FIREBASE_PROJECT_ID=ci-test` (matching `.github/workflows/ci-cd.yml:48`) passed **`21/21`**.
  - **Deferred fix:** `os.environ.setdefault("FIREBASE_PROJECT_ID", "ci-test")` in `tests/conftest.py` (awaiting approval since Phase 1 preserves `conftest.py` unchanged).
