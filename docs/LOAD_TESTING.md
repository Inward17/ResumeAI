# Load Testing

Repeatable `k6` and `Locust` load-test scripts live in `tests/load/` (`k6_loadtest.js` and `locustfile.py`). Both cover:

- `GET /health`
- `GET /api/jobs`
- `GET /api/v1/jobs/{id}/candidates`
- `GET /api/v1/jobs/{id}/tasks`
- `GET /api/reports/overview`
- `POST /api/v1/jobs/{id}/upload`

## 1. Start an Isolated Local Backend

Always use a dedicated `DB_NAME` so dev data is untouched, and set `RESUME_WORKERS=0` when benchmarking API throughput without calling external AI providers:

```bash
cd backend
DB_NAME=resume_validator_loadtest \
AUTH_DISABLED=true \
RESUME_WORKERS=0 \
RATE_LIMIT_PER_MINUTE=100000 \
QUOTA_RESUME_UPLOADS_PER_DAY=100000 \
QUOTA_AI_CALLS_PER_DAY=100000 \
QUOTA_VERIFICATIONS_PER_DAY=100000 \
uvicorn app.main:app --host 127.0.0.1 --port 8011 --workers 2
```

> **Note:** Never enable `AUTH_DISABLED=true` in a deployed environment; `app.main` refuses to start with it on production/hosted platforms. Against a staging server with auth enabled, pass `LOADTEST_AUTH_TOKEN` or `LOADTEST_API_KEY` instead.

## 2. Run `k6`

```bash
BASE_URL=http://127.0.0.1:8011 k6 run tests/load/k6_loadtest.js
```

Enforces two default thresholds: `http_req_failed < 1%` and `http_req_duration p(95) < 500ms`.

## 3. Run `Locust`

```bash
pip install locust
locust -f tests/load/locustfile.py --headless -H http://127.0.0.1:8011 -u 50 -r 10 -t 30s --only-summary
```

Omit `--headless` to open Locust's live web UI on `http://localhost:8089`.

## 4. Clean Up

Stop the test server and drop the temporary database:

```bash
python -c "from pymongo import MongoClient; MongoClient('mongodb://localhost:27017').drop_database('resume_validator_loadtest')"
```
