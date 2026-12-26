# Verification Roadmap

**Baseline Commit:** `main @ fa0ef63`  
**Audit Date:** 2026-12-19

Follows Section 12.A of `Production Readiness & Software Verification Plan.md`: execute **one phase at a time**, report exact results, and wait for approval before starting the next phase.

---

## Phase-by-Phase Execution Plan

| Phase | Priority | Objective | Key Tools / Outputs | Status |
|---|---|---|---|---|
| **Phase 0** | Critical | Repository audit, baseline run, risk register | `docs/qa/{ARCHITECTURE_AUDIT,EXISTING_TESTS,PRODUCTION_RISK_REGISTER,VERIFICATION_ROADMAP}.md` | **DONE** |
| **Phase 1** | Critical | Testing infrastructure & baseline coverage | `pytest-cov` (`85.7%` backend baseline), Vitest + RTL + v8 (`5` suites / `12` tests, `4.04%` stmts baseline), local Playwright Chromium (`37/37` passed), `docs/qa/TESTING_INFRASTRUCTURE.md` | **DONE** |
| **Phase 2** | Critical | Property-based & API contract testing | `docs/qa/BUSINESS_INVARIANTS.md`, Hypothesis (`18` tests), Schemathesis v4 OpenAPI suite (`94` ops, 0 unhandled `500`s, all private routes `401`), R-18 fixed in `tests/conftest.py`. | **DONE** |
| **Phase 3** | High | Expanded End-to-End journey tests | Added `frontend/e2e/journeys.spec.js` (6 journeys: restricted RBAC UI, upload validation/task failure, external verification failure honesty incl. LinkedIn, JD gen `503`/draft review, deletion persistence & URL revocation, `401` handling). `43/43` Playwright tests green locally. | **DONE** |
| **Phase 4** | Critical | Security verification | Bandit (`1.9.4`), `pip-audit` (`2.10.1`), `yarn audit`, SSRF audit + `tests/test_security_ssrf.py` (`70/70` security tests green), `docs/qa/SECURITY_CHECKLIST.md`. Semgrep marked **BLOCKED** locally (Windows; queued for Phase 7 Linux CI). | **DONE** |
| **Phase 5** | Critical | Background jobs, real MongoDB & reliability | Added `tests/test_mongo_reliability.py` (`8/8` passed on real local MongoDB; auto-skips without `REAL_MONGO_URL`) + `docs/qa/RELIABILITY_REPORT.md` covering distributed-state risks. | **DONE** |
| **Phase 6** | Medium | Selective formal verification | Optional Dafny modeling skipped by choice; candidate algorithms (`_evidence`, knockout rule, `use_quota`) documented in `VERIFICATION_REPORT.md`. | **SKIPPED** (optional) |
| **Phase 7** | Critical | GitHub Actions CI/CD quality gate | Added non-deploying `.github/workflows/verification.yml` (Vitest coverage, Hypothesis/Schemathesis/SSRF, `mongo:7` reliability, Bandit/`pip-audit`/Semgrep/`yarn audit`) + `docs/qa/RELEASE_CHECKLIST.md`; `ci-cd.yml` untouched. | **DONE** |
| **Phase 8** | High | Verification reporting | Consolidated `docs/qa/VERIFICATION_REPORT.md` with honest `PASS` / `FAIL` / `BLOCKED` / `REVIEW REQUIRED` status across all phases. | **DONE** |
| **Phase 9** | Ongoing | Maintenance & continuous verification | Regression test rule for every confirmed bug, scheduled dependency audits, periodic false-positive review, and updating invariants when requirements change. | Ongoing |

---

## Sequencing Notes & Open PR Dependencies

Several currently open PRs overlap directly with risks identified in Phase 0:
- **PR `#209`** (`fix/security-review-lows`): fixes nested-tag `as_data()` bypass (**R-07**), control-char log injection, model pins, non-root nginx, and bumps `filelock` / `websocket-driver`. **Recommended to merge before Phase 4 baseline scans.**
- **PR `#205`** (`perf/upload-and-list-roundtrips`): hardens parallel upload save cleanup (**R-05** partial).
- **PR `#204`** (`feature/external-embeddings`) & **PR `#195`** (`refactor/shared-llm-client`): affect external AI/embedding failure semantics (**R-13**).
- **PR `#207`** (`test/stagehand-e2e`): optional AI-driven E2E suite (guardrails pushed at `f958b77`, kept separate from deterministic CI).

## Constraints Preserved Throughout
- Do not rewrite application architecture or replace the existing stack.
- Do not weaken, remove, or overwrite existing tests or `tests/conftest.py`.
- Keep all testing isolated from production credentials, Atlas clusters, and real candidate data.
- Passing automated checks never triggers automatic production deployment.
