# Pre-Release & Deployment Verification Checklist (Phase 7)

Passing CI is **not** automatic authorization to deploy to production. Complete this checklist before publishing a GitHub Release (see `docs/RELEASING.md` and `docs/DEPLOYMENT.md`).

---

## 1. Automated Gate Verification
- [ ] `.github/workflows/ci-cd.yml` green (`backend-tests`, `frontend-build`, `frontend-e2e`, `docker-build`).
- [ ] `.github/workflows/verification.yml` green (`frontend-unit-tests`, `backend-property-contract`, `backend-mongo-reliability`).
- [ ] Security scan artifacts reviewed (`bandit-report.json`, `pip-audit-report.json`, `semgrep-report.json`, `yarn audit`).
  - No unapproved **Critical** or **High** vulnerabilities.
  - Known exceptions documented with owner and expiry in `docs/qa/SECURITY_CHECKLIST.md`.
- [ ] Once **PR `#209`** merges (`filelock`, `websocket-driver`, model pins, nested `as_data()`), remove `continue-on-error: true` from `pip-audit`, `yarn audit`, and `Bandit` (`-ll -ii`) in `verification.yml`.

## 2. Staging / Isolated Environment Checks
- [ ] Verify staging/preview build loads `/`, `/privacy`, `/terms`, and deep link `/jobs/<id>`.
- [ ] Verify `AUTH_DISABLED=false` and `VITE_AUTH_DISABLED` is unset in production builds; confirm unauthenticated `/api/jobs` returns `401`.
- [ ] Verify `GET /` returns `200` and `GET /health` returns `200` (`{"status": "ok"}`) against MongoDB.
- [ ] Verify `ENABLE_API_DOCS` is `false` (default) in production (`/docs` and `/openapi.json` return `404`).
- [ ] Verify `CORS_ORIGINS`, `APP_URL`, `FIREBASE_PROJECT_ID`, and `PROVIDER_KEYS_SECRET` are set accurately.
- [ ] Verify worker process health (`RESUME_WORKERS > 0` on API or dedicated `python -m app.worker` running) and upload → queue → done succeeds with synthetic data.
- [ ] Verify startup logs contain no `Could not create index` warnings (**R-03**) and no `AUTH_DISABLED` warnings.
- [ ] Verify external provider integration status in Settings → Integrations (no retired Gemini/Groq model errors).

## 3. Rollback Checklist
1. Identify the last known-good GitHub Release tag and container/Pages deployment.
2. **Backend (Hugging Face Docker Space / VM):** Redeploy the previous release tag (via `workflow_dispatch` or image rollback). Note: tasks already queued in `db.tasks` and bytes in `db.upload_files` remain durable in MongoDB across rollback.
3. **Frontend (GitHub Pages / Cloudflare Pages):** Roll back / redeploy the previous release artifact.
4. Confirm `GET /health` returns `200`, sign-in works, and `GET /api/jobs` responds normally.
5. Check `db.tasks` for any stuck `processing` tasks (stale recovery re-queues automatically after `TASK_STALE_SECONDS`).
6. Open a post-incident issue with a regression test requirement before attempting a re-release.
