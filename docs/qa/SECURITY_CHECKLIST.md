# Security Verification Checklist & Vulnerability Register (Phase 4)

**Baseline Commit:** `main @ fa0ef63`  
**Audit Date:** 2026-12-19

---

## 1. Automated Scan Summary

| Tool | Scope | Status | Raw Results | Triaged Actionable Findings |
|---|---|---|---|---|
| **Bandit `1.9.4`** | `backend/app/` | **PASS w/ findings** | `43` total (`2` High, `4` Medium, `37` Low) | `4` real Medium (`B615` unpinned HF models — fixed in PR `#209`); `2` High `B324` non-crypto SHA-1 fingerprints; `4` Low `B105` false positives |
| **pip-audit `2.10.1`** | `backend/requirements.txt` | **FAIL (CVEs on `main`)** | `30` CVEs in `1` package (`filelock==4.2.10`) | All `30` fixed in `>=4.3.0` (`PR #209` bumps to `4.6.2`) |
| **yarn audit `1.22.22`** | `frontend/yarn.lock` (`359` pkgs) | **FAIL (CVEs on `main`)** | `16` advisories (`2` Critical, `14` High) in `websocket-driver` | All via `firebase > @firebase/database-compat > faye-websocket > websocket-driver`; fixed in `>=0.8.3` (`PR #209` pins `^0.8.3`) |
| **Semgrep** | Python + JS/TS | **BLOCKED (local OS)** | Not installed locally (Windows; WSL present) | Run in Linux GitHub Actions CI in Phase 7; **never** reported as passed here |
| **Targeted security pytest** | SSRF, access, hardening, URL secrets | **PASS** | `70 passed in 4.31s` | Includes new `tests/test_security_ssrf.py` |

---

## 2. Vulnerability & Finding Register

| ID | Severity | Tool / Source | Location / Package | Finding | Remediation |
|---|---|---|---|---|---|
| **SEC-01** | **Critical / High** | `yarn audit` | `websocket-driver` (via `firebase`) | `2` Critical + `14` High DoS / memory-exhaustion / message-corruption advisories (patched `>=0.8.0` to `>=0.8.3`) | **Merge PR `#209`** (adds `"websocket-driver": "^0.8.3"` to `frontend/package.json` resolutions) |
| **SEC-02** | **High** | `pip-audit` | `filelock==4.2.10` | `30` known CVEs (`CVE-2026-144333..144405`; fixed in `>=4.3.0`, one in `4.2.12`) | **Merge PR `#209`** (upgrades `filelock` to `4.6.2`) |
| **SEC-03** | **Medium** | Bandit `B615` | `code_similarity.py:92-93`, `project_matcher.py:74-75` | `4` unpinned Hugging Face `from_pretrained()` calls | **Merge PR `#209`** (pins `CODEBERT_REVISION` and `BGE_REVISION`) |
| **SEC-04** | **Medium** | Hypothesis (`R-07`) | `backend/app/utils/text_utils.py:111` | Single-pass `re.sub` in `as_data()` allows nested tag bypass (`</candidate_</candidate_data>data>`) | **Merge PR `#209`** (loops `re.subn` until none remain) |
| **SEC-05** | **Low (noise)** | Bandit `B324` | `project_review_routes.py:145`, `project_reviews/discovery.py:47` | Weak SHA-1 used for **non-cryptographic** polling version fingerprint and URL dedupe ID | Pass `usedforsecurity=False` (or switch to `hashlib.sha256`) so Bandit stays clean |
| **SEC-06** | **Info (FP)** | Bandit `B105` | `scheduling_routes.py:603`, `candidate_removal.py:75`, `job_deletion.py:80`, `retention.py:230` | False positives on status string literals (no hardcoded secrets) | Suppress cleanly or ignore in Bandit config with documented reason |
| **SEC-07** | **Low (CI gap)** | Semgrep | Full repo | Semgrep unavailable on Windows natively | Add Semgrep job to Linux GitHub Actions workflow in Phase 7 |

---

## 3. Manual / Automated Security Control Checklist

| Control | Status | Evidence |
|---|---|---|
| Firebase / Google OAuth JWT verification & fail-closed startup | **PASS** | `app/auth.py`, `test_auth.py`, `check_auth_disabled_allowed()`, `test_inv_api_01` (`401` on all private routes) |
| Workspace-level isolation & RBAC (`404` anti-enumeration) | **PASS** | `visible_job`, `require_job_action`, `require_candidate_access`, `test_security_access.py`, `test_rbac.py`, `journeys.spec.js` |
| BYOK Fernet encryption bound to `org_id` | **PASS** | `provider_keys.py`, `test_provider_keys.py`, `test_inv_sec_01_02_provider_keys_org_binding` |
| Secrets never sent in URLs | **PASS** | `test_no_secrets_in_urls.py`, `x-goog-api-key` / `Authorization` headers |
| File upload restrictions (extension, size, magic bytes, bounded extraction) | **PASS** | `file_utils.py`, `test_quotas_uploads.py`, `test_extraction_limits.py`, `test_property_resume.py` |
| SSRF protection (outbound URL validators & redirect disabling) | **PASS** | `portfolios/links.py` (`public_url`), `project_reviews/visit.py` (`screenshot_url_ok`, `follow_redirects=False`, 8 MB cap, `MAX_IMAGE_PIXELS=40M`), `integrations.py` (`valid_slack_webhook`), `test_security_ssrf.py` |
| Prompt injection wrapping (`as_data()` + `UNTRUSTED_NOTE`) | **PARTIAL (`SEC-04`)** | Single-pass bypass on `main`; fixed in open PR `#209` |
| Rate limiting & quota enforcement | **PASS** | MongoDB-backed `rate_limits` & `usage_quotas`, `test_property_security_quota.py` (`403` unverified, `429` overage) |
| CORS & HTTP security headers (`nosniff`, `no-referrer`, `DENY`) | **PASS** | `app/main.py`, `test_security_hardening.py` |
| OpenAPI docs disabled in production by default | **PASS** | `ENABLE_API_DOCS` defaults to `"false"` (`app/main.py:80`) |
| Candidate deletion & data retention | **PASS (mocked DB)** | Real-DB verification queued for **Phase 5** |
| Dependency vulnerabilities (`pip-audit`, `yarn audit`) | **FAIL (`SEC-01`, `SEC-02`)** | Both fixed by merging open PR `#209` |
| SAST (`Semgrep` Linux scan) | **BLOCKED locally** | Queued for Phase 7 GitHub Actions |
