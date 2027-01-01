# Deployment (CI/CD)

`.github/workflows/ci-cd.yml` runs the tests on every pull request and every push to `main`. It deploys only when a GitHub Release is published, or when someone clicks **Run workflow** on `main` (urgent redeploy). See [RELEASING.md](RELEASING.md).

| Job | When | What |
|---|---|---|
| Backend tests | Always | `pytest` with CPU-only PyTorch; every external service is mocked |
| Frontend build | Always | `yarn build` for GitHub Pages (base path `/<repo>/`; prerenders `/`, `/privacy`, `/terms` and writes the `404.html` app shell for deep links) |
| Deploy frontend | Release published (or Run workflow on `main`), tests and build green | Publishes `frontend/dist` to **GitHub Pages** |
| Deploy backend | Release published (or Run workflow on `main`), tests green, `HF_SPACE` set | Uploads `backend/` to a **Hugging Face Docker Space** and syncs its settings |

`.github/workflows/keep-warm.yml` requests the backend's `GET /health` every 6 hours (and on **Run workflow**) so the Space doesn't sleep. It uses `API_URL`, or the URL derived from `HF_SPACE`, and is skipped when neither is set. It needs no secrets; a failed ping marks the run failed so you can see the backend is down.

Live URLs once set up:

- App: `https://<github-user>.github.io/<repo>/` (here: <https://inward17.github.io/ResumeAI/>)
- API: `https://<hf-user>-<space-name>.hf.space`

GitHub Pages can only serve static files, so the FastAPI backend needs its own host. The workflow can deploy it to a Hugging Face Docker Space, which has enough memory for the embedding models (MiniLM, CodeBERT, BGE-large). Creating a Docker Space needs a paid Hugging Face account (checked December 2026); to use free hosts instead, follow the [guide to deploying on several hosts](../deploy/README.md), which also covers serving several companies.

## One-time setup

### 1. GitHub Pages

Repository **Settings → Pages → Build and deployment → Source: GitHub Actions**.

### 2. Repository variables (Settings → Secrets and variables → Actions → Variables)

| Variable | Value |
|---|---|
| `VITE_FIREBASE_API_KEY`, `VITE_FIREBASE_AUTH_DOMAIN`, `VITE_FIREBASE_PROJECT_ID`, `VITE_FIREBASE_STORAGE_BUCKET`, `VITE_FIREBASE_MESSAGING_SENDER_ID`, `VITE_FIREBASE_APP_ID`, `VITE_FIREBASE_MEASUREMENT_ID` | Same values as `frontend/.env`. Firebase web config is public by design; it ends up in the browser bundle. |
| `HF_SPACE` | `<hf-user>/<space-name>`, e.g. `jane/resumeai-api`. Created automatically on first deploy. |
| `API_URL` | Optional. Overrides the API URL derived from `HF_SPACE`. |

### 3. Hugging Face

1. Create an account at <https://huggingface.co> that can create Docker Spaces.
2. **Settings → Access Tokens → Create new token** with **Write** access.
3. Add it to GitHub as the repository **secret** `HF_TOKEN`.

### 4. Backend secrets (Settings → Secrets and variables → Actions → Secrets)

Each deploy copies these to the Space's secrets. You can also set them directly in the Space (**Settings → Variables and secrets**) and skip them here.

| Secret | Needed for |
|---|---|
| `MONGO_URL`, `DB_NAME` | Database (required) |
| `GEMINI_API_KEY` | Resume parsing (required) |
| `GROQ_API_KEY` | Interview questions, fact checker |
| `GH_VERIFICATION_TOKEN` | GitHub verification. Becomes `GITHUB_TOKEN` in the Space; GitHub reserves the `GITHUB_` prefix for its own secrets. |
| `FIRECRAWL_API_KEY`, `APIFY_TOKEN` | LinkedIn verification |
| `COMPOSIO_API_KEY` | Invitation emails (also set `COMPOSIO_USER_ID` in the Space if it isn't `default`) |
| `PROVIDER_KEYS_SECRET` | Optional. Lets workspaces add their own provider keys in Settings → Integrations (see the README for generating it); also needed for calendar, email and Slack connections. Keep it stable: changing it makes stored workspace keys and connections unreadable. |
| `GOOGLE_OAUTH_CLIENT_ID`/`_SECRET`, `MICROSOFT_OAUTH_CLIENT_ID`/`_SECRET`, `SLACK_CLIENT_ID`/`_SECRET` | Optional. Calendar, email and Slack connections for interview scheduling. The deploy doesn't copy them: set them directly in the Space with `OAUTH_REDIRECT_BASE_URL` (the Space URL), set `PROVIDER_KEYS_SECRET`, and register `<Space URL>/api/integrations/oauth/callback/google` (and `/microsoft`, `/slack`) as redirect URIs with each provider. |

The deploy also sets these Space variables: `CORS_ORIGINS` (your Pages origin), `APP_URL` (Pages URL, used in invitation links) and `FIREBASE_PROJECT_ID`. If you add a repository **variable** `FORWARDED_ALLOW_IPS`, it is copied too. Set it: without it the Space keeps the image default `127.0.0.1`, and every visitor shares one per-IP rate limit (see "Behind a reverse proxy" below).

### 5. Firebase and MongoDB

- Firebase console → **Authentication → Settings → Authorized domains** → add `<github-user>.github.io`. Without it, Google sign-in fails on the live site.
- MongoDB Atlas → **Network Access**: Hugging Face doesn't publish fixed outbound IPs, so allow `0.0.0.0/0` and rely on a strong database password. Use a separate database user for production.

### 6. Deploy

Merge to `main` (or **Actions → CI/CD → Run workflow** on `main`). The first backend build takes 10–15 minutes while PyTorch installs and the models (~1.9 GB) download into the image, so the first upload doesn't wait for them. A Space variable `PREFETCH_MODELS=0` skips the model download (Spaces pass variables to the Docker build as build arguments); the models then download on first use and again after every restart.

## Notes

- **Cold starts:** free Spaces sleep after about 48 hours without traffic, and the first request afterwards takes a minute or two. The keep-warm workflow above prevents this; scheduled workflows pause after 60 days without repository activity, so re-enable it under **Actions** if it stops.
- **Keeping original resumes (optional, Cloudflare R2):** without it only the details read from a resume are kept and the file is deleted. With it, the original file of each application's current resume moves to a private R2 bucket once the candidate is saved, and anyone who can see the candidate can download it (not API keys, and not while blind screening hides the candidate).
  1. Cloudflare dashboard → **R2 object storage**: turn R2 on (it asks for a payment method; the first 10 GB a month are free) and create a bucket. Pick the European Union jurisdiction if your candidates' data must stay there. Leave public access (the `r2.dev` URL and custom domains) off.
  2. **API Tokens → Manage → Create Account API token** with **Object Read & Write**, limited to that bucket.
  3. Set `R2_ENDPOINT` (`https://<ACCOUNT_ID>.r2.cloudflarestorage.com`, or `https://<ACCOUNT_ID>.eu.r2.cloudflarestorage.com` for an EU bucket), `R2_BUCKET`, `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY` on every backend process, workers included. All four are needed. The deploy workflow doesn't copy them: set them directly on the host.

  Resumes uploaded before this have no original to download. Files are deleted from R2 with the candidate, the job, the workspace or by the retention policy; a deletion R2 didn't answer is retried, so keep the keys set for as long as files are in the bucket. Don't add an R2 lifecycle rule that deletes objects earlier than your retention policy.
- **Uploaded resumes** are stored in MongoDB (`upload_files`, one document per file, at most `MAX_UPLOAD_MB`, capped at 15) until processed, then deleted; a TTL index removes any still there (failed or never processed) after `TASK_MAX_QUEUE_AGE_HOURS` + 24 h. No instance keeps a copy on disk (a worker writes a temporary file only while it processes the task, and removes it however the task ends), so a redeploy or restart loses nothing: tasks it interrupted are re-queued (right away on a clean shutdown, after `TASK_STALE_SECONDS` after a crash) and any instance continues them. On the Atlas free tier (512 MB) keep in mind that a large queued batch occupies its file size until processed.
- **Several instances** can share one database: task claims are atomic, rate limits are counters in MongoDB (`rate_limits`, one-minute windows), and workspace provider keys are read from MongoDB on each request, so a removed key stops working on every instance at once. Project reviews running on an instance that shuts down are marked interrupted and can be run again at once; after a crash they can be re-run after 15 minutes.
- **Pull requests** run tests and the build but never deploy.
- **Search engines (public name HireCert):** `yarn build` runs `frontend/scripts/prerender.mjs`, which server-renders the public pages into `dist/index.html`, `dist/privacy/index.html` and `dist/terms/index.html` (status 200, real text, per-page title and canonical) and copies the plain app shell to `dist/404.html`, which Pages serves for every other path (status 404; the app marks those pages `noindex`). Canonical URLs use the trailing-slash form Pages serves (`/ResumeAI/privacy/`); set `SITE_URL` at build time if the site lives elsewhere. To get indexed, add a **URL-prefix** property for `https://inward17.github.io/ResumeAI/` in Google Search Console (verify with the HTML-tag method: put the meta tag in `frontend/index.html`) and submit `https://inward17.github.io/ResumeAI/sitemap.xml`. There is no `robots.txt`: Pages would only serve it under `/ResumeAI/`, where crawlers don't look.
- The backend image (`backend/Dockerfile`) runs on any container host: set `PORT` and the variables in `backend/.env.example`. See below.

## Running the backend image on other hosts

Render, Railway, Fly.io, Cloud Run, a VPS: build `backend/Dockerfile` and set the variables from `backend/.env.example`.

- **Health check:** point the platform's health or readiness check at `GET /health` (200 when MongoDB answers, 503 otherwise; no auth). `GET /` is a liveness check that never touches the database; use it where a failed check restarts the container, so a database outage doesn't cause restart loops. The image also has a Docker `HEALTHCHECK` on `/health`.
- **Models:** baked in at build time; `--build-arg PREFETCH_MODELS=0` skips them (see [DOCKER.md](DOCKER.md#ml-models)).
- **`AUTH_DISABLED=true`** refuses to start when `SPACE_ID`, `RENDER`, `RAILWAY_ENVIRONMENT`, `FLY_APP_NAME`, `K_SERVICE` (Cloud Run) or `DYNO` (Heroku) is set, when `PORT=7860`, or when `ENVIRONMENT`/`APP_ENV` is `production`. On other hosts, set `ENVIRONMENT=production` so the guard applies.
- **Separate worker:** needs only the same `MONGO_URL`, no shared disk; see [DOCKER.md](DOCKER.md#api-and-worker-split-optional).
- **More than one CPU:** set `WEB_CONCURRENCY`; see [below](#several-web-processes-web_concurrency).
- **Monitoring:** set `OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_EXPORTER_OTLP_HEADERS` (as a secret) to send traces and metrics to Grafana Cloud, Honeycomb, SigNoz or any OTLP backend; see [OBSERVABILITY.md](OBSERVABILITY.md), which also lists suggested alerts.

### Several web processes: `WEB_CONCURRENCY`

One Python process serves requests on one CPU core. On a host with more cores, set `WEB_CONCURRENCY` (the image passes it to `uvicorn --workers`; 1 when unset). Nothing else changes: rate limits, quotas, the resume queue, the retention lease, OAuth state and project-review runs are kept in MongoDB, so processes don't need to share memory. A few things are cached per process and can be a little stale in one process while fresh in another: Reports (`REPORTS_CACHE_SECONDS`), provider usage numbers and Firebase signing keys.

Measured on one machine (16 logical cores, local MongoDB, k6 with 60 users and no pauses, mixed reads):

| `WEB_CONCURRENCY` | Requests/s | Median | Memory |
|---|---|---|---|
| 1 | 68 | 759 ms | ~270 MB |
| 2 | 143 | 362 ms | ~230 MB each |
| 4 | 105 | 245 ms (p95 2.6 s) | ~220 MB each |

More processes are not always better: past about one per spare core they compete with MongoDB and each other. Start with 2 and measure on your host.

- Memory adds up per process (about 220 MB each when idle), and each process also loads the embedding model in the background when it starts, so the first saved job doesn't wait for it. With `RESUME_WORKERS=0` and `EMBEDDING_SERVICE_URL` set, web processes load no model, and the image can be built without the ML packages ([DOCKER.md](DOCKER.md#api-only-image-without-ml-packages)). Check the host's memory before raising it.
- Each web process also starts `RESUME_WORKERS` resume-processing slots (8 when unset), so `WEB_CONCURRENCY=4` means up to 32 resumes processed at once on the same host. With more than one web process, set `RESUME_WORKERS=0` on the web container and run the queue in its own container ([DOCKER.md](DOCKER.md#api-and-worker-split-optional)).
- Free hosting tiers with 512 MB of memory can't fit more than one process; keep the default there.

### Database indexes: `STRICT_INDEXES`

On startup the API and the worker create MongoDB indexes. Some are unique (one application per candidate per job, one verification per resume version, and so on). If existing duplicate documents stop a unique index from building, the app logs an error naming the index and keeps running without that guarantee. Set `STRICT_INDEXES=true` in production to refuse to start instead, then remove the duplicates and restart.

### Behind a reverse proxy: `FORWARDED_ALLOW_IPS`

uvicorn runs with `--proxy-headers`: it replaces the client address and scheme with `X-Forwarded-For`/`X-Forwarded-Proto`, but only for connections from the addresses in `FORWARDED_ALLOW_IPS` (IPs or CIDR ranges, comma-separated). The image default is `127.0.0.1`.

The client address matters: the public scheduling page and the OAuth callback rate-limit per IP (`RATE_LIMIT_PER_MINUTE`). Behind a proxy with the default, every visitor appears as the proxy's address and shares one limit. Set `FORWARDED_ALLOW_IPS` to the addresses your proxy connects from:

| Where | Value |
|---|---|
| Local, Docker Compose without a proxy | Leave the default. |
| Your own nginx/Caddy/Traefik in front | That proxy's IP (or its Docker network range), and make sure the backend port isn't published to the internet. |
| Hugging Face Spaces, Render, Railway, Fly.io, Cloud Run | The address range the platform's proxy connects from. The platforms don't publish it, so the operator has to set it: the app is reachable only through that proxy, which typically connects from a private address, so the private ranges `10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fc00::/7` are a starting point. Check once deployed that rate-limit keys show real client IPs, and narrow the list if you can. On Hugging Face, set it as the repository variable `FORWARDED_ALLOW_IPS` (the deploy copies it) or directly in the Space's variables. |

Never use `*`. uvicorn then trusts every hop and takes the leftmost `X-Forwarded-For` entry, which the client writes, so anyone can pick their own IP and get a fresh rate limit on every request. With a list of proxy ranges uvicorn reads the header from the right and stops at the first address it doesn't trust, which is the one the platform proxy saw.
