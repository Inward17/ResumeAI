# Deploying with the ML models on a separate host

The backend needs about 1.9 GB of ML models. These files let it run on small or free hosts by moving the models to their own service. Everything here is optional: the normal setup is in [docs/DEPLOYMENT.md](../docs/DEPLOYMENT.md).

```
Browser -> Cloudflare Worker -> Oracle VM: Caddy -> backend (primary)  -+-> model service (Hugging Face Space)
                             -> Render: backend (standby)              -+-> MongoDB Atlas
```

| Folder | What it is |
|---|---|
| `huggingface-models/` | Gradio Space with all three models (MiniLM, BGE-large, CodeBERT) behind `POST /v1/embeddings`. Runs on the Space's CPU; needs about 2.6 GB of memory |
| `cloudflare/` | Worker that sends requests to the primary backend, or to the standby when the primary is down, and calls all hosts every 10 minutes so free ones don't fall asleep |
| `oracle/` | Compose file and Caddyfile for a VM: the backend without ML packages, reachable only through the Worker |

You can start with only the model service and one backend, and add the rest later. Provider limits and free plans change: check them before you rely on one.

## 1. Model service

1. Create a Hugging Face Space with the Gradio SDK and upload the files in `huggingface-models/`.
2. Add the secret `MODEL_API_KEY` (a long random value). Without it the app doesn't start.
3. Wait for the models to download, then open `https://<user>-<space>.hf.space/health`.

The Space has to be public to be reachable, so its code is visible, but requests without the key are refused. It doesn't log or store texts. It does receive text from resumes, job descriptions and public GitHub repositories: name the provider in your privacy notice.

## 2. Backends

Build the image with `ML=0` and set these on **every** backend, with the same values:

| Variable | Value |
|---|---|
| `EMBEDDING_SERVICE_URL` | `https://<user>-<space>.hf.space/v1/embeddings` |
| `EMBEDDING_SERVICE_KEY` | the Space's `MODEL_API_KEY` |
| `EMBEDDING_SERVICE_TIMEOUT` | `60` |
| `MONGO_URL`, `DB_NAME`, `PROVIDER_KEYS_SECRET`, `FIREBASE_PROJECT_ID` and the API keys | see `backend/.env.example` |

Backends using different model services would compare vectors that don't belong together, without any error.

On the VM, from a checkout of a release tag:

```bash
cd deploy/oracle
# backend.env: the settings above. caddy.env: API_HOST=<host name> and ORIGIN_KEY=<long random value>
chmod 600 backend.env caddy.env
docker compose up -d --build
```

Open ports 80 and 443 only. `/health` answers without a key; everything else answers 403 unless the Worker's key is sent.

## 3. Worker

Put your addresses in `cloudflare/wrangler.toml`, then:

```bash
cd deploy/cloudflare
npx wrangler secret put ORIGIN_KEY   # the same value as in caddy.env
npx wrangler deploy
```

Set the repository variable `API_URL` to the Worker's address, leave `HF_SPACE` unset (it deploys the whole backend to Hugging Face), and publish a release. A failed read is tried once more on the standby; a write never is, because it may already have been saved.

With only one backend, use its address for both `PRIMARY` and `STANDBY`.

## Speed

Measured with two CPU threads on a desktop PC; a free host can be slower.

| Model | Per text | Largest request the backend sends |
|---|---|---|
| CodeBERT (copied code) | 0.45 s | 8 code chunks, about 4 s |
| BGE-large (READMEs, project names) | 1.5 s for a long README | 4 long READMEs, about 6 s, or 16 short lines |
| MiniLM (role match) | 0.02 s | 16 texts |

The copied-code check stops after 60 seconds per repository. At most 40 chunks per repository are compared, larger repositories are sampled by file, and finished batches are cached so a later check continues from them.
