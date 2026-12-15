# Load Testing

Repeatable `k6` and `Locust` load-test scripts live in `tests/load/` (`k6_loadtest.js` and `locustfile.py`). Both cover:

- `GET /health`
- `GET /api/jobs`
- `GET /api/v1/jobs/{id}/candidates`
- `GET /api/v1/jobs/{id}/tasks`
- `GET /api/reports/overview`
- `POST /api/v1/jobs/{id}/upload`

> **Warning:** Load tests must **never** point at a shared or production database. `app/database.py` calls `load_dotenv()`, which reads `MONGO_URL` from `backend/.env` unless you override it explicitly below.

## 1. Start an Isolated Local Backend

Start a local or throwaway MongoDB instance (for example, `docker run --rm -p 27017:27017 mongo:7`), and always override both `MONGO_URL` and `DB_NAME` so dev or shared Atlas data is never touched.

Setting `RESUME_WORKERS=0` leaves uploaded resumes queued without calling external AI providers, so the upload numbers measure **enqueue latency only** (not end-to-end resume processing):

```bash
cd backend
MONGO_URL=mongodb://127.0.0.1:27017 \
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

`locust` is not in `requirements-dev.txt`; install it in a separate virtual environment (not the backend runtime venv):

```bash
python -m venv .locust-venv
.locust-venv/bin/pip install locust
.locust-venv/bin/locust -f tests/load/locustfile.py --headless -H http://127.0.0.1:8011 -u 50 -r 10 -t 30s --only-summary
```

Omit `--headless` to open Locust's live web UI on `http://localhost:8089`.

## 4. Clean Up

Stop the test server (and throwaway container, if used) or drop the temporary database on localhost:

```bash
python -c "from pymongo import MongoClient; MongoClient('mongodb://127.0.0.1:27017').drop_database('resume_validator_loadtest')"
```
