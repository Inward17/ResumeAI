# Stagehand E2E Tests (Gemini + Local Browser)

AI-resilient end-to-end tests using [`@browserbasehq/stagehand`](https://github.com/browserbase/stagehand) in `LOCAL` mode with **Gemini** (`google/gemini-3.5-flash-lite`).

> Keep `tests/stagehand/` separate from CI's deterministic `frontend/e2e/` Playwright tests and `pytest` backend tests.
>
> **Safety guards enforced in code:**
> - `BASE_URL` must point to a loopback host (`localhost`, `127.0.0.1`, or `::1`); remote URLs are rejected before the browser launches.
> - `test:pipeline` never falls back to an arbitrary job. It opens the explicit sample job (`SAMPLE_JOB_ID`, the `Try a sample pipeline` button, or `Backend Engineer (Python) · Sample`) and verifies the `"These candidates are fictional and already screened"` banner **before** calling Gemini `extract()`.

## 1. Setup

```bash
cd tests/stagehand
npm install
cp .env.example .env
# Edit .env and set GEMINI_API_KEY=...
```

## 2. Start an Isolated Local Stack

Run against a local database (never a shared/production Atlas cluster):

```bash
# Terminal 1 — Backend
cd backend
MONGO_URL=mongodb://127.0.0.1:27017 \
DB_NAME=resume_validator_e2e \
AUTH_DISABLED=true \
uvicorn app.main:app --host 127.0.0.1 --port 8000

# Terminal 2 — Frontend
cd frontend
VITE_AUTH_DISABLED=true \
VITE_API_URL=http://127.0.0.1:8000 \
npm start
```

## 3. Run Stagehand Tests

```bash
cd tests/stagehand
npm run test:smoke     # Public routes, NotFound, product tour, Reports, Settings
npm run test:pipeline  # Sample pipeline, candidate list extract(), and dossier check
```

Set `STAGEHAND_HEADLESS=false` in `.env` if you want to watch the browser live, or set `SAMPLE_JOB_ID` to target a specific seeded sample job (`is_sample: true`) directly.
