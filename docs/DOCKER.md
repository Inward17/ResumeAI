# Running ResumeAI with Docker

`docker-compose.yml` at the repository root runs the backend and the frontend in containers. The backend image is the same one the Hugging Face Space uses (`backend/Dockerfile`); the frontend is built with Vite and served by nginx (`frontend/Dockerfile`).

## Quick start

1. Create `backend/.env` from `backend/.env.example` (MongoDB URL, Firebase project, AI keys).
2. Create `frontend/.env` from `frontend/.env.example` (Firebase web config).
3. Run:

   ```bash
   docker compose --env-file frontend/.env up --build
   ```

4. Open http://localhost:3000. The API is on http://localhost:8000.

`--env-file frontend/.env` gives compose the `VITE_*` values. They are baked into the frontend bundle at build time, so rebuild (`--build`) after changing them.

## What compose sets for you

| Setting | Value | Why |
|---|---|---|
| `PORT` (backend) | `8000` | The image defaults to 7860 for Hugging Face. |
| `CORS_ORIGINS`, `APP_URL` | `http://localhost:3000` | Where the browser loads the app. Override them in your shell or the `--env-file` when you serve on another address. |
| `RESUMES_DIR` (backend) | `/home/user/resumes` | The `resumes` volume. Uploads are kept only in MongoDB; this holds files saved before that change, until processed. Overrides `RESUMES_DIR=resumes` copied from `.env.example`. |
| `VITE_API_URL` | `http://localhost:8000` | Unless your env file sets it. |

Everything else comes from `backend/.env`, including `WEB_CONCURRENCY` (web processes, 1 when unset; see [DEPLOYMENT.md](DEPLOYMENT.md#several-web-processes-web_concurrency)) and `RESUME_WORKERS` (resume-processing slots in the API process; 8 when unset) (loaded with `env_file`, never copied into an image: `.env` files are in both `.dockerignore` files).

## Local MongoDB (optional)

```bash
docker compose --env-file frontend/.env --profile local-db up --build
```

and set `MONGO_URL=mongodb://mongo:27017` in `backend/.env`. Data stays in the `mongo-data` volume.

## API and worker split (optional)

By default the API process also processes uploaded resumes, with `RESUME_WORKERS` slots from `backend/.env` (8 when unset). Embedding and parsing are CPU-heavy, so on a busy server you can move them to their own container and keep the API responsive. Add the override file `docker-compose.worker.yml`:

```bash
docker compose -f docker-compose.yml -f docker-compose.worker.yml --env-file frontend/.env up --build
```

- `backend` runs with `RESUME_WORKERS=0` (set by the override file, ahead of `backend/.env`): it saves uploads and queues them, nothing more.
- `worker` runs `python -m app.worker` from the same image with `RESUME_WORKERS` slots from `backend/.env` (8 when unset; at least 1). It uses the same MongoDB, where the API stores uploaded files, so it needs no disk shared with the API (it reads each file through a temporary copy removed after the task). It mounts the `resumes` volume only for files saved before uploads moved to MongoDB.
- Both changes are in the one override file, so the command above always starts a worker next to the API-only backend. Without the file, compose leaves `RESUME_WORKERS` to `backend/.env`.
- The API does not check that a worker is running. If the worker is stopped, crash-looping (it exits at start when MongoDB is unreachable; `restart: unless-stopped` brings it back) or scaled to 0, uploads still succeed but stay `queued`: candidates don't appear and the upload progress doesn't move. Nothing is lost: a worker that starts later picks them up, unless the uploaded file was already removed (after `TASK_MAX_QUEUE_AGE_HOURS` + 24 h, 48 h by default); such a task fails with a "re-upload this resume" message. Check the worker with `docker compose ps worker` (should be `running`, not `restarting` or `exited`) and `docker compose logs worker` (a healthy one logs `Task queue started: worker=... concurrency=N`). The worker has no health check (see below), so `ps` shows only whether the process is up.
- The queue lives in MongoDB and claims tasks atomically, so you can run more workers (add `--scale worker=2`). A task whose worker dies is re-queued after `TASK_STALE_SECONDS`.
- Every compose command for this setup needs both `-f` flags (`down`, `logs`, `ps` too), or set `COMPOSE_FILE=docker-compose.yml:docker-compose.worker.yml` (`;` on Windows).
- Before relying on it, smoke-test once: `docker compose ps` shows `backend` healthy (`/health` 200), then upload one resume and check the `worker` logs pick it up and the candidate appears.

Upgrading from the `--profile worker` setup: that profile is gone, and so are `API_RESUME_WORKERS` and `WORKER_RESUME_WORKERS`; compose ignores them now. Use the override file instead.

On another host the same applies: the same `MONGO_URL` is all the processes share, so this works on hosts without a shared disk (Render, Railway) too, and you can run several API instances behind a load balancer: rate limits and provider keys are read from MongoDB, not process memory. Turn off the image's health check for a worker container (`healthcheck: disable: true`, `docker run --no-healthcheck`): it has no HTTP server.

## Observability (optional)

`docker-compose.observability.yml` adds a local Grafana stack (port 3300) and sends the backend's traces, metrics and logs to it:

```bash
docker compose -f docker-compose.yml -f docker-compose.observability.yml --env-file frontend/.env up --build
```

See [OBSERVABILITY.md](OBSERVABILITY.md).

## Health check

- `GET /` is liveness: the process answers, no database call.
- `GET /health` is readiness: `200 {"status": "ok"}` when MongoDB answers a ping within 3 seconds, `503 {"status": "unavailable"}` otherwise. No auth, no details in the body.

The image's `HEALTHCHECK` calls `/health` on `$PORT` with Python (the slim image has no curl), so `docker compose ps` shows the backend as unhealthy while MongoDB is unreachable. Docker doesn't restart unhealthy containers by itself; orchestrators that do should use `/` for liveness and `/health` for readiness.

## ML models

The backend image downloads its models at build time (~1.9 GB: MiniLM via fastembed, CodeBERT and BGE-large via transformers) into `/home/user/.cache` (`HF_HOME`, `FASTEMBED_CACHE_PATH`), so the first upload doesn't wait for them. The model list is `backend/scripts/prefetch_models.py`; a test checks it against the names the app loads.

To build a smaller image and download the models on first use instead:

```bash
docker compose build --build-arg PREFETCH_MODELS=0
```

For an API-only image with no ML packages at all, see [below](#api-only-image-without-ml-packages).

There's no model-cache volume any more: a volume mounted over `/home/user/.cache` would hide the baked models with an old copy after an upgrade. If you build with `PREFETCH_MODELS=0` and want downloads to survive restarts, add a volume at `/home/user/.cache` yourself. An old `hf-cache` volume from earlier versions is unused; remove it with `docker volume rm <project>_hf-cache`.

## API-only image without ML packages

The API process needs the embedding model only to save a job (it embeds the job description); everything else that uses PyTorch, transformers or FastEmbed runs in resume processing. Point both processes at one embedding server and the API image can drop the ML stack:

1. Run an OpenAI-compatible embeddings server with the same model, for example Hugging Face [text-embeddings-inference](https://github.com/huggingface/text-embeddings-inference):

   ```bash
   docker run -p 8080:80 ghcr.io/huggingface/text-embeddings-inference:cpu-latest --model-id sentence-transformers/all-MiniLM-L6-v2
   ```

2. Set `EMBEDDING_SERVICE_URL=http://<host>:8080/v1/embeddings` in `backend/.env` (optional: `EMBEDDING_SERVICE_KEY` sent as a bearer token, `EMBEDDING_SERVICE_MODEL`, `EMBEDDING_SERVICE_TIMEOUT` in seconds, default 30). Set it for the API **and** the worker, so job and resume vectors come from the same model.
3. Build the API image with `--build-arg ML=0` and run it with `RESUME_WORKERS=0`; build the worker as usual (`ML=1`):

   ```bash
   docker build --build-arg ML=0 -t resumeai-api backend
   ```

`ML=0` also skips the model download. The service must return 384-dimension vectors (all-MiniLM-L6-v2); any other size is refused, because it can't be compared with stored vectors. If the service is down, saving a job answers 503 and nothing is stored. The service must return exactly one vector per input (matched by `index`) with finite numbers; anything else is refused the same way. During resume scoring an outage doesn't mark skills as missing: the whole run falls back to the keyword matcher, as it does when the local model can't load.

Vectors from text-embeddings-inference and from the in-process model are very close but not bit-identical. Before switching an existing deployment, embed a few stored job descriptions through the service and compare them with the stored `jd_embedding` (cosine similarity should be above 0.99); afterwards, edit and save open jobs to re-embed them.

### Resume processing without ML packages

An `ML=0` image can also process resumes (`RESUME_WORKERS` above 0). The GitHub checks then request BGE-large (1024 dimensions) and CodeBERT (768) from the same `EMBEDDING_SERVICE_URL` by model name, at most 16 texts per request. Each model's vector size is checked, so a service that has only MiniLM is never mistaken for another model: the copied-README, copied-code and similar-project checks are skipped, as they are when no service is set. [`deploy/huggingface-models`](../deploy/README.md) serves all three models. With `ML=1`, BGE-large and CodeBERT always run in the process.

With `ML=0` and external embeddings, `WEB_CONCURRENCY` above 1 no longer loads a model copy per process ([DEPLOYMENT.md](DEPLOYMENT.md#several-web-processes-web_concurrency)).

## Data

- Uploaded resumes: stored in MongoDB (`upload_files`) until processed, then deleted. Workers use a temporary copy while processing and remove it afterwards; the `resumes` volume only holds files saved before that change.

`docker compose down` keeps the volumes; `docker compose down -v` deletes them.

## Notes

- `AUTH_DISABLED=true` refuses to start on port 7860, on a hosting platform (`SPACE_ID`, `RENDER`, `RAILWAY_ENVIRONMENT`, `FLY_APP_NAME`, `K_SERVICE`, `DYNO`) or with `ENVIRONMENT`/`APP_ENV=production`. Use it only for local testing, together with `VITE_AUTH_DISABLED=true` in the frontend env file.
- The browser talks to the backend directly (no proxy in front), so compose keeps uvicorn's default `FORWARDED_ALLOW_IPS=127.0.0.1`. If you put a reverse proxy in front, see "Behind a reverse proxy" in [DEPLOYMENT.md](DEPLOYMENT.md).
- Google sign-in needs `localhost` (or your host) in Firebase → Authentication → Authorized domains.
- Calendar, mail and Slack integrations need `OAUTH_REDIRECT_BASE_URL` pointing at the backend address the browser can reach.
