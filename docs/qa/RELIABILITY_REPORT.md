# Background Jobs, Database & Reliability Report (Phase 5)

**Baseline Commit:** `main @ fa0ef63`  
**Date:** 2026-12-19

---

## 1. Real-MongoDB Reliability Suite (`tests/test_mongo_reliability.py`)

Opt-in integration suite executed against a **real local MongoDB server** (`mongodb://127.0.0.1:27017`) using isolated throwaway databases (`resumeai_qa_phase5_<pid>_<loop>`) dropped in fixture teardown. Strictly refuses non-loopback hosts and auto-skips in default `pytest` runs when `REAL_MONGO_URL` is unset.

```powershell
$env:REAL_MONGO_URL='mongodb://127.0.0.1:27017'
backend\venv\Scripts\python.exe -m pytest tests/test_mongo_reliability.py -v
```

| Test | Invariant Verified on Real MongoDB | Result |
|---|---|---|
| `test_ensure_indexes_creates_all_unique_partial_and_ttl_indexes` | Every index in `database._INDEXES` exists; TTL indexes enforce `expireAfterSeconds: 0` | **PASS** |
| `test_unique_and_partial_indexes_reject_duplicates` | `applications(job_id, candidate_id)`, `one_verification_per_candidate_version`, `one_sample_job_per_org`, `one_personal_org_per_user` enforce `DuplicateKeyError` | **PASS** |
| `test_concurrent_workers_claim_each_task_exactly_once` | 4 concurrent `TaskQueue` workers draining 20 tasks claim each task exactly once (`attempts == 1`) | **PASS** |
| `test_fair_claiming_serves_idle_workspace_before_busy_workspace` | Idle workspace task is claimed before busy workspace's older queued task | **PASS** |
| `test_claim_id_fencing_blocks_stale_worker_overwrite` | `claim_taken()` detects replaced claim; `claimed()` writes modify `0` documents | **PASS** |
| `test_stale_recovery_requeues_or_fails_and_clears_snapshot` | Expired heartbeats re-queue `< TASK_MAX_ATTEMPTS` and fail `>= TASK_MAX_ATTEMPTS` while clearing `resume_snapshot` | **PASS** |
| `test_concurrent_quota_enforcement_on_real_mongodb` | 30 concurrent `use_quota()` calls with `limit=7` → exactly `7` succeed, `23` get `429`, stored count `== 7` | **PASS** |
| `test_upload_store_lifecycle_and_temp_cleanup` | `upload_files` save/read round-trip, temp file deleted even on exception, Mongo document removed on `delete()` | **PASS** |

---

## 2. Distributed-State Audit (Multi-Process / Multi-Replica)

| Component | Storage | Multi-Replica Safe? | Risk & Recommendation |
|---|---|---|---|
| Task queue (`tasks`) | MongoDB | **Yes** | Atomic `find_one_and_update`, `claim_id` fencing, heartbeats, fair org scheduling. |
| Uploaded files (`upload_files`) | MongoDB (TTL) | **Yes** | Ephemeral temp copy cleaned up in `finally`. Legacy `RESUMES_DIR` fallback remains only for pre-migration files. |
| Rate limits (`rate_limits`) | MongoDB (TTL) | **Yes** | Shared across instances (`fail_open=True` for signed-in routes, `fail_open=False` for public routes). Fixed 1-min window allows up to 2× burst across minute boundary. |
| Quotas (`usage_quotas`) | MongoDB (TTL) | **Yes** | Atomic `$inc` + refund on overage. Residual edge case (**R-10**): failed `refund_quota()` leaves counter inflated. |
| BYOK keys (`provider_keys`) | MongoDB | **Yes** | Loaded fresh per request/task into `ContextVar`; no stale cross-instance key cache. |
| Retention lease (`locks`) | MongoDB | **Yes** | One instance runs sweep per interval. |
| Google signing certs (`auth._cert_cache`) | Process memory | **Yes (bounded TTL)** | Honors `Cache-Control` `max-age`; safe per process. |
| `VerificationCache` (`unified_verification.py`) | Per-run object | **Yes** | `run_unified_verification()` creates a fresh `run_cache` per call (**R-06** mitigated). Residual nit: `self.cache` fallback remains if internal methods called directly with `cache=None`. |
| **Reports cache** (`routes/reports.py:_cache`) | Process memory | **No (eventual staleness)** | Each worker caches report futures separately; mutations on worker A stay stale on worker B until `REPORTS_CACHE_SECONDS` expires. |
| **Usage cache** (`services/usage_service.py:_cache`) | Process memory | **No (60s staleness)** | Per-process 60s cache for provider limit checks. Low impact; acceptable unless strict real-time refresh needed. |
| **CodeBERT cache** (`code_similarity.py:_embedding_cache`) | Process memory | **Acceptable (compute cache)** | Duplicate computation across workers only; no correctness impact. |
| **GitHub search cache** (`github_client.py`) | **Local disk JSON (`SEARCH_CACHE_DIR`)** | **No (ephemeral / unshared)** | Lost on container restart/redeploy and not shared between replicas. Low impact (GitHub search results only), but increases API usage across replicas; consider moving to MongoDB TTL collection if scaling workers. |

---

## 3. Open Reliability Risks Carried Forward

1. **R-03 (`ensure_indexes()` non-fatal warning):** Still logs warnings instead of failing startup/readiness if a unique index cannot be created due to legacy duplicates.
2. **R-05 (`upload_store.save()` before `db.tasks.insert_many()`):** If `insert_many` fails after blobs save, blobs remain until TTL (`48h`) and quota isn't refunded.
3. **CI gap (Phase 7):** Wire `tests/test_mongo_reliability.py` to a GitHub Actions `mongo:7` service container so real-DB checks run automatically on PRs.
4. **Optional TLA+ model (Section 5.4):** Deferred / optional; current queue invariants (`no duplicate claim`, `claim_id fencing`, `max attempts bound`) are empirically verified on real MongoDB above.
