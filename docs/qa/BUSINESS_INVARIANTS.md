# Business Invariants (Phase 2)

Explicit expected properties verified by Hypothesis property-based tests (`tests/test_property_*.py`) and Schemathesis API contract tests (`tests/test_api_contract.py`).

---

## 1. Resume Processing & Prompt Safety

| ID | Invariant | Target |
|---|---|---|
| **INV-RES-01** | `as_data(text)` always starts with `<candidate_data>\n`, ends with `\n</candidate_data>`, and contains **no** extra `<candidate_data>` or `</candidate_data>` opening/closing tags inside (even for nested/split payloads like `</candidate_</candidate_data>data>`). | `app.utils.text_utils.as_data` |
| **INV-RES-02** | `content_matches_type(ext, content)` is total (never raises on arbitrary bytes/extensions), returns `False` for unknown extensions, accepts valid UTF-8 for `txt`, rejects invalid UTF-8 bytes for `txt`, requires `%PDF` within the first 1024 bytes for `pdf`, and enforces magic-byte prefixes for `docx`/`doc`. | `app.utils.file_utils.content_matches_type` |
| **INV-RES-03** | `clean_text(text)` never raises on arbitrary Unicode/control characters/empty strings, leaves no leading/trailing whitespace, and contains no runs of multiple whitespace characters. | `app.utils.text_utils.clean_text` |
| **INV-RES-04** | `calculate_text_similarity(a, b)` is symmetric (`sim(a, b) == sim(b, a)`), bounded in `[0.0, 1.0]`, returns `0.0` when either input is empty/whitespace-only, and returns `1.0` for identical non-empty texts. | `app.utils.text_utils.calculate_text_similarity` |
| **INV-RES-05** | `extract_keywords_from_text(text)` is case-insensitive and never raises on arbitrary Unicode or very long inputs. | `app.utils.text_utils.extract_keywords_from_text` |

---

## 2. Assessment, Scoring & Numerical Invariants

| ID | Invariant | Target |
|---|---|---|
| **INV-SCR-01** | `cosine_similarity(u, v)` is symmetric, bounded in `[0.0, 1.0]`, finite (never `NaN`/`Inf`), returns `0.0` for empty, mismatched-length, or zero vectors, and never crashes on extreme finite floats (e.g. `1e200`). | `app.services.embedding_service.cosine_similarity` |
| **INV-SCR-02** | `_evidence(sim)` is monotonically non-decreasing in `sim` and always bounded in `[0.0, 1.0]` (`0.0` for `sim <= SIM_FLOOR`, `1.0` for `sim >= SIM_FULL`). | `app.services.skill_matching.evidence_scorer._evidence` |
| **INV-SCR-03** | `normalize_skill(skill)` is idempotent (`normalize_skill(normalize_skill(s)) == normalize_skill(s)`) and never crashes on empty or Unicode input. | `app.services.skill_matching.normalizer.normalize_skill` |
| **INV-SCR-04** | `normalize_status(value)` is idempotent for valid statuses, returns `None` for non-strings or unknown strings, and every accepted output is a member of `CANDIDATE_STATUSES` matching `frontend/src/lib/statuses.js`. | `app.services.candidate_status.normalize_status` |
| **INV-SCR-05** | `job.required_skills` / `job.preferred_skills` scores and `jd_match_score` keep `null` distinct from `0` (never coerced to `0`). | API & frontend contracts |

---

## 3. Workspace Isolation, BYOK Encryption & RBAC

| ID | Invariant | Target |
|---|---|---|
| **INV-SEC-01** | `provider_keys.decrypt(provider_keys.encrypt(secret, org_a), org_a) == secret` for arbitrary non-empty strings (including Unicode/newlines/JSON-like text). | `app.services.provider_keys` |
| **INV-SEC-02** | `provider_keys.decrypt(provider_keys.encrypt(secret, org_a), org_b)` **always** raises `InvalidToken` whenever `org_a != org_b`. | `app.services.provider_keys` |
| **INV-SEC-03** | Role permission hierarchy invariants: `interviewer ⊆ hiring_manager ⊆ member ⊆ admin == owner` (except `audit.view`/`blind.manage` restricted to managers), and restricted roles never hold destructive/management permissions (`job.delete`, `candidate.delete`, `job.assign_team`, `blind.manage`, `audit.view`). | `app.org.PERMISSIONS` |
| **INV-SEC-04** | `hash_secret(s)` is deterministic, outputs a 64-char lowercase hex SHA-256 digest, and `new_api_key()` always begins with `rai_`. | `app.org` |

---

## 4. Quota Management

| ID | Invariant | Target |
|---|---|---|
| **INV-QTA-01** | `require_verified_email(user)` always raises HTTP `403` for human callers (`user.org_id is None`) with `email_verified=False`, **before** any quota document is inserted or incremented. | `app.services.quota.require_verified_email` |
| **INV-QTA-02** | For any positive `limit` and batch of `amount` units: consuming units up to `limit` succeeds and increments `count` accurately; any request taking `count > limit` raises HTTP `429` and leaves `count <= limit` after refund. | `app.services.quota.use_quota` |
| **INV-QTA-03** | Under concurrent `use_quota` calls exceeding `limit`, **at most** `limit` total units succeed and the net stored counter never stays above `limit` (when refund succeeds). | `app.services.quota.use_quota` |
| **INV-QTA-04** | `use_quota` followed by `refund_quota` of the same amount restores the stored daily counter to its original value. | `app.services.quota` |

---

## 5. API Contract Invariants (Schemathesis)

| ID | Invariant | Target |
|---|---|---|
| **INV-API-01** | Every authenticated `/api/**` and `/api/v1/**` route returns `401` (never `500`) when called without valid credentials. | All authenticated routes |
| **INV-API-02** | Malformed/invalid payloads, wrong types, and missing required fields produce `4xx` (`400`/`401`/`403`/`404`/`422`), never unhandled `500` errors. | FastAPI OpenAPI schema |
| **INV-API-03** | Public endpoints (`/`, `/health`, `/api/oauth/callback/{provider}`, `/api/scheduling/{token}`, `/api/client-errors`) never return `500` on invalid tokens/malformed input. | Public routes |
