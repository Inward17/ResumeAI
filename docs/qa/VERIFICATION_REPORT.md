# Consolidated Verification Report (Phase 8)

**Baseline Commit:** `main @ fa0ef63`  
**Report Date:** 2026-12-19  
**Overall Assessment:** **REVIEW REQUIRED** *(all implemented automated suites pass, and real-DB/E2E/contract suites are green; `main` still carries Critical/High dependency CVEs and unpinned models fixed by open PR `#209`, and Semgrep awaits Linux CI execution.)*

---

## 1. Functional & Regression Testing

| Check | Tool | Executed | Passed | Failed | Skipped | Status |
|---|---|---|---|---|---|---|
| Backend unit/route suite (baseline) | `pytest` | 1,279 | 1,279 | 0 | 0 | **PASS** *(7,309 `utcnow` deprecation warnings)* |
| Backend coverage baseline | `pytest-cov` | — | — | — | — | **85.7%** (`9,514 / 11,106` statements; `R-18` fixed in `conftest.py`) |
| Frontend unit/component/service | `vitest` | 12 | 12 | 0 | 0 | **PASS** (`4.04%` stmts baseline; 5 suites) |
| Frontend production build & prerender | `vite build` + `prerender.mjs` | — | — | — | — | **PASS** (`12.78s`, `/`, `/privacy`, `/terms`) |

## 2. Property-Based & API Contract Testing

| Check | Tool | Executed | Passed | Failed | Skipped / XFail | Status |
|---|---|---|---|---|---|---|
| Property invariants (`INV-RES`, `INV-SCR`, `INV-SEC`, `INV-QTA`) | `hypothesis` | 18 | 17 | 0 | 1 xfail (`R-07`) | **PASS** *(strict xfail pins nested `as_data()` bypass)* |
| Private route auth (`INV-API-01`), public errors (`INV-API-03`), OpenAPI fuzz (`INV-API-02`) | `schemathesis` v4 | 192 | 185 | 0 | 7 skipped | **PASS** *(0 unhandled `500`s; all private routes `401`)* |

## 3. Security Verification

| Check | Status | Findings |
|---|---|---|
| `bandit -r backend/app` | **REVIEW REQUIRED** | `4` real Medium `B615` (unpinned HF models — PR `#209`); `2` High `B324` (non-crypto SHA-1 fingerprints); `4` Low `B105` false positives |
| `pip-audit -r backend/requirements.txt` | **FAIL** | `30` CVEs in `filelock==4.2.10` (fixed in PR `#209` → `4.6.2`) |
| `yarn audit` (`359` pkgs) | **FAIL** | `16` advisories (`2` Critical, `14` High) in `websocket-driver` (fixed in PR `#209` → `^0.8.3`) |
| Semgrep (Python + JS/TS) | **BLOCKED (local Windows)** | Wired into `.github/workflows/verification.yml` for Linux CI execution |
| Security pytest suites (`ssrf`, `access`, `hardening`, `no_secrets_in_urls`) | **PASS** | `70 passed in 4.31s` |

## 4. Background Jobs, Database & Reliability

| Check | Status | Evidence |
|---|---|---|
| Real MongoDB indexes, partial uniques, TTLs | **PASS** | `tests/test_mongo_reliability.py` (`8/8` passed on `127.0.0.1:27017`) |
| 4-worker atomic claims & fair org scheduling | **PASS** | Zero duplicate claims across 20 tasks; idle workspace served first |
| `claim_id` fencing & stale recovery | **PASS** | Stale write modified `0` docs; `resume_snapshot` cleared on exhaustion |
| Concurrent quota (`limit=7`, 30 parallel callers) | **PASS** | Exactly `7` allowed, `23` rejected `429`, stored count `== 7` |
| `upload_store` temp cleanup & deletion | **PASS** | Temp copy removed even on exception; Mongo doc deleted |
| Distributed-state risks documented | **REVIEW REQUIRED** | `reports._cache`, `usage_service._cache`, `code_similarity._embedding_cache`, and `github_client.py` local disk JSON cache remain local |

## 5. Frontend End-to-End Testing

| Check | Status | Details |
|---|---|---|
| Baseline Playwright E2E (`mock-api.js`) | **PASS** | `37/37` passed locally |
| Phase 3 journeys (`e2e/journeys.spec.js`) | **PASS** | `6/6` passed (`43/43` total): restricted RBAC UI, upload validation/task failure, external/LinkedIn failure honesty, JD gen `503`/draft review, deletion persistence/URL revocation, `401` handling |

## 6. Formal Verification (Phase 6) & CI Gates (Phase 7)

- **Phase 6 (Dafny — optional):** **SKIPPED** (evaluated; candidate deterministic algorithms are `evidence_scorer._evidence()`, shortlist knockout rule, and `quota.use_quota()` arithmetic — deferred to avoid adding a Dafny toolchain unnecessarily).
- **Phase 7 (CI/CD quality gates):** Added [verification.yml](file:///e:/Projects/BE%20Project/ResumeAI/ResumeAI-refactored/.github/workflows/verification.yml) (non-deploying; `ci-cd.yml` untouched) and [RELEASE_CHECKLIST.md](file:///e:/Projects/BE%20Project/ResumeAI/ResumeAI-refactored/docs/qa/RELEASE_CHECKLIST.md).

## 7. Immediate Recommended Actions (Phase 9)

1. **Merge open PR `#209`** — resolves `SEC-01` (`websocket-driver`), `SEC-02` (`filelock`), `SEC-03` (`B615` model pins), and `SEC-04`/`R-07` (`as_data()` nested tags).
2. After `#209` merges: remove `@pytest.mark.xfail` on `test_inv_res_01_as_data_nested_tags_regression` and drop `continue-on-error: true` on `pip-audit`, `yarn audit`, and `Bandit` in `verification.yml`.
3. Add `usedforsecurity=False` (or `sha256`) to the 2 non-crypto `sha1()` calls (`SEC-05`).
4. Add a 1-line `d.job_description || ''` fallback in `frontend/src/services/jobService.js:480`.
5. Track open reliability items: `R-03` (`ensure_indexes()` startup visibility), `R-05` (`insert_many` failure cleanup), `R-04` (`github_client` disk cache), `R-20` (`cosine_similarity` overflow on `1e200`), and `R-16` (`datetime.utcnow()` migration).
