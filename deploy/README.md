# Deploying on several hosts, for several companies

This guide sets up one HireCert deployment across small or free hosts: the ML models on one, the backend on two (a primary and a standby), and a Worker in front that switches between them. One deployment serves many companies, each in its own workspace. [Part B](#part-b-serving-several-companies-tenants) covers that.

It is optional. For a single server, use [docs/DOCKER.md](../docs/DOCKER.md); for the release workflow, [docs/DEPLOYMENT.md](../docs/DEPLOYMENT.md).

```
                                        +-> Oracle VM: Caddy -> backend (primary)  -+
Browser -> GitHub Pages (frontend)      |                                           +-> model service (Hugging Face)
        -> Cloudflare Worker (API) -----+                                           |
                                        +-> Render: backend (standby)  -------------+-> MongoDB Atlas
```

**Tested so far:** the model service with the real models, the Worker and the Caddy rules, all on one PC. **Not tested:** real Hugging Face, Render, Oracle or Cloudflare accounts, and the backend within Render's 512 MB. Follow the checks at the end of each step. Provider limits below were read from their documentation in December 2026 and change often.

| Folder | What it is |
|---|---|
| `huggingface-models/` | Gradio app with all three models behind `POST /v1/embeddings` (about 2.6 GB of memory, CPU only) |
| `cloudflare/` | The Worker: failover, and a call to every host each 10 minutes so free ones don't fall asleep |
| `oracle/` | Compose file and Caddyfile for the VM |

---

# Part A: Setting it up

Do the steps in order. After step 5 the app is live on one backend; steps 6 and 7 add the second.

## Step 1: Accounts and secrets

You need MongoDB Atlas, Firebase, Hugging Face, Render, Cloudflare and Oracle Cloud accounts, and keys for the services in `backend/.env.example` (at least `GEMINI_API_KEY`, `GROQ_API_KEY` and `GITHUB_TOKEN`).

Create these three secrets and keep them in a password manager, never in the repository:

```bash
openssl rand -hex 32                           # MODEL_API_KEY: backends -> model service
openssl rand -hex 32                           # ORIGIN_KEY: Worker -> VM
openssl rand -base64 32 | tr '+/' '-_'         # PROVIDER_KEYS_SECRET: encrypts stored keys and tokens
```

`PROVIDER_KEYS_SECRET` must never change. If it is lost, every workspace has to add its provider keys and calendar connections again.

## Step 2: Database (Atlas)

1. Create a cluster and a database user for production only, with a long random password.
2. **Network Access:** you will add the outgoing address ranges of your Render region (Render dashboard → **Connect** → **Outbound**) and the VM's reserved IP address. Render's ranges are shared with its other customers, so the password still matters.

A free cluster allows 100 operations per second, 500 connections, and 10 GB in and out per 7 days, for **all** backends and workspaces together. It has no regular backups; see [Backups](#backups).

## Step 3: Model service (Hugging Face)

A free account can't create a Docker Space or a normal Gradio Space. It can host up to 2 Gradio Spaces on **ZeroGPU** hardware if its email is verified and it is more than 30 days old. The models use the Space's CPU, not the GPU quota.

1. **Create new Space** → SDK **Gradio** → hardware **ZeroGPU** → visibility **Public**. A private Space can't be reached with the backend's key.
2. Upload the three files in `huggingface-models/`.
3. **Settings → Variables and secrets → New secret**: `MODEL_API_KEY`.
4. Wait until the build has finished and the models (about 1.9 GB) are downloaded. They are downloaded again after every restart.

**Check** (replace the address and key):

```bash
MODELS=https://<user>-<space>.hf.space
curl "$MODELS/health"                          # {"status":"ok"}
curl -s "$MODELS/v1/embeddings" -H "Authorization: Bearer <MODEL_API_KEY>" -H "Content-Type: application/json" \
  -d '{"input":["python developer"],"model":"BAAI/bge-large-en-v1.5"}' | head -c 200      # numbers
curl -s -o /dev/null -w "%{http_code}\n" -X POST "$MODELS/v1/embeddings"                  # 401
```

Check again the next day before building on it: this uses a free offer meant for demos, and Hugging Face promises no uptime. The way out is to run the same app on the VM, which has enough memory, and change `EMBEDDING_SERVICE_URL`. Stored scores stay valid.

## Step 4: First backend (Render)

1. **New → Web Service** → connect the repository. Language **Docker**, root directory `backend`, Dockerfile path `./Dockerfile`, compute plan **Free**.
2. Add the variables in [Settings for both backends](#settings-for-both-backends) and the Render column of the table after it. Render also passes them to the image build, which is how `ML=0` takes effect.
3. **Health check path:** `/`, not `/health`. `/health` fails when the database is down, and restarting the backend doesn't fix that.
4. **Auto-Deploy: Off.** Deploy a release with **Manual Deploy**, so both backends run the same version.

**Check:** `https://<service>.onrender.com/health` answers `{"status":"ok"}`. Then watch the memory graph while you upload 5 to 10 real resumes. If the service restarts, 512 MB is not enough: set `RESUME_WORKERS=0` here and continue with step 6 before accepting uploads.

A free Render service sleeps after 15 minutes without traffic, and Render says not to use it for production. The 750 free hours a month are enough to keep **one** service awake. Render may also suspend a free service that sends unusually much traffic to outside services, including databases.

## Step 5: Worker and frontend (Cloudflare, GitHub)

1. Put the addresses in `cloudflare/wrangler.toml`, without a trailing slash. Until the VM exists, use the Render address for both `PRIMARY` and `STANDBY`.
2. Deploy:

   ```bash
   cd deploy/cloudflare
   npx wrangler login
   npx wrangler deploy
   ```

3. GitHub → **Settings → Secrets and variables → Actions → Variables**: set `API_URL` to the Worker's address. Leave `HF_SPACE` unset, otherwise a release tries to deploy the whole backend to Hugging Face.
4. Firebase → **Authentication → Settings → Authorized domains**: add the frontend's domain.
5. If calendars, email or Slack are used: set `OAUTH_REDIRECT_BASE_URL` to the Worker's address on every backend, and register `<Worker address>/api/integrations/oauth/callback/google` (and `/microsoft`, `/slack`) with each provider.
6. Publish a release ([docs/RELEASING.md](../docs/RELEASING.md)). The frontend is rebuilt with the Worker's address.

**Check:** `<Worker address>/health` answers `{"status":"ok"}`, and you can sign in on the site and save a job.

Limits of the free plan: 100,000 requests a day for all workspaces together, including the progress checks a page makes while resumes are processed, and 100 MB per upload request.

## Step 6: Main backend (Oracle VM)

1. Create a `VM.Standard.A1.Flex` instance with Ubuntu, 2 OCPUs and 12 GB, which is the whole free allowance. For "out of host capacity", try another availability domain or try again later.
2. Reserve a public IP address and add it to Atlas (step 2).
3. In the subnet's security list allow TCP 80 and 443 from anywhere, and SSH only from your own address. Don't open 7860.
4. Point a host name at the address. Caddy needs one to get its HTTPS certificate.
5. Install Docker with the Compose plugin, then:

   ```bash
   git clone --branch <release tag> https://github.com/Inward17/ResumeAI.git
   cd ResumeAI/deploy/oracle
   nano backend.env      # settings below, one NAME=value per line
   nano caddy.env        # API_HOST=<host name>  and  ORIGIN_KEY=<value from step 1>
   chmod 600 backend.env caddy.env
   docker compose up -d --build
   ```

   Put a value that contains `$` or `#` in single quotes, otherwise Compose changes it. Git ignores both files.

**Check:**

```bash
curl https://<host name>/health                                          # {"status":"ok"}
curl -s -o /dev/null -w "%{http_code}\n" https://<host name>/api/org      # 403: only the Worker gets in
```

If the first one times out although the security list is right, look at the image's own firewall (`sudo iptables -L INPUT -n`). Restart the VM once and check again.

Oracle may reclaim a free VM whose CPU, network and memory use all stay under 20% for 7 days. A quiet deployment can meet that. Render then takes over, and you create the VM again.

## Step 7: Switch over and test failover

1. In `cloudflare/` run `npx wrangler secret put ORIGIN_KEY` and enter the value from step 1. Then set `PRIMARY` in `wrangler.toml` to the VM's address, leave `STANDBY` on Render, and run `npx wrangler deploy`.
2. On Render set `RESUME_WORKERS=0`, so the small instance only answers requests.
3. Go through this list once, with test data:

| Do | Expect |
|---|---|
| `docker compose stop backend` on the VM | Pages keep loading, from Render, within about 15 seconds |
| Upload a resume while it is stopped | Accepted and queued |
| `docker compose start backend` | The queued resume is processed |
| `docker compose kill backend` during a resume, then start it | The resume finishes once, after about 5 minutes |
| Pause the Space, save a job | A clear error, and nothing half-saved |
| Pause the Space, upload a resume | It gets a score from the simpler keyword matcher |
| Restart the Space, click **Re-verify** on that candidate | The GitHub checks are complete |

The Worker tries a failed **read** once more on the standby. It never repeats a **write**, because it may already have been saved: the person sees an error and tries again.

## Settings for both backends

These must be **identical** on every backend:

| Variable | Value |
|---|---|
| `MONGO_URL`, `DB_NAME` | the production database |
| `PROVIDER_KEYS_SECRET` | from step 1. If it differs, one backend can't read keys and calendar connections saved by the other |
| `FIREBASE_PROJECT_ID` | your Firebase project |
| `GEMINI_API_KEY`, `GROQ_API_KEY`, `GITHUB_TOKEN` and other provider keys | see `backend/.env.example` |
| `EMBEDDING_SERVICE_URL` | `https://<user>-<space>.hf.space/v1/embeddings`. Backends with different model services compare vectors that don't belong together, without any error |
| `EMBEDDING_SERVICE_KEY` | the Space's `MODEL_API_KEY` |
| `EMBEDDING_SERVICE_TIMEOUT` | `60` |
| `CORS_ORIGINS` | the frontend's origin without a path, e.g. `https://<user>.github.io` |
| `APP_URL` | the frontend's full address, e.g. `https://<user>.github.io/ResumeAI` |
| `OAUTH_REDIRECT_BASE_URL` | the Worker's address |
| `ALLOWED_EMAIL_DOMAINS`, `ALLOWED_EMAILS` | who may sign in, see [Part B](#who-can-sign-in). **Empty means anyone** |
| `QUOTA_…_PER_DAY` | limits per workspace, see [Part B](#shared-limits) |

These differ:

| Variable | Render | Oracle |
|---|---|---|
| `ML` | `0` | set in the compose file |
| `ENVIRONMENT` | `production` | set in the compose file |
| `RESUME_WORKERS` | `1`, then `0` after step 7 | set in the compose file (2) |
| `MONGO_MAX_POOL_SIZE` | `10` | set in the compose file (20) |
| `FORWARDED_ALLOW_IPS` | see [Behind a reverse proxy](../docs/DEPLOYMENT.md#behind-a-reverse-proxy-forwarded_allow_ips) | set in the compose file |

On the standby, visitors arriving through the Worker may share one per-address rate limit on the public scheduling pages, because Render sees the Worker's address. The VM gets the real one.

---

# Part B: Serving several companies (tenants)

## How tenants are separated

Each company is a **workspace**. All workspaces share the backends, the database and the model service. They are kept apart in the application: every job belongs to a workspace, and everything under it is only reachable through that check. Another workspace's data answers 404. [SECURITY.md](../SECURITY.md#workspace-isolation) has the rules, and both backends apply the same ones, so failover doesn't change who sees what.

| Each workspace has its own | All workspaces share |
|---|---|
| Jobs, candidates, interviews, scorecards, reports | Backends, Worker, database, model service |
| Members, roles and invites | Sign-in rules (`ALLOWED_…`) |
| API keys | Resume workers. The workspace with the fewest resumes in progress goes first, so one large upload doesn't block the others |
| Provider keys (Settings → Integrations), encrypted | The server's provider keys, used when a workspace has none of its own |
| Calendar, email and Slack connections | The OAuth apps behind them |
| Blind screening, verification mode, retention, activity log | Daily limits: the same numbers for everyone, counted per workspace |

There is no operator screen: you can't list, limit or suspend a workspace from the app.

## Who can sign in

With both variables empty, anyone with a verified account can create a workspace and spend your provider credits. For a deployment with known customers, set them:

- `ALLOWED_EMAIL_DOMAINS=acme.com,globex.com`: everyone with a verified email address there.
- `ALLOWED_EMAILS=owner@acme.com`: single people.

People with a pending invite and existing members get in without being listed.

## Adding a company

1. Add **only the owner's** address to `ALLOWED_EMAILS` on **both** backends and restart them (Render restarts by itself; on the VM run `docker compose up -d`).
2. The owner signs in. Their workspace is created at that moment. They rename it under **Settings**.
3. The owner invites colleagues from **Settings**, with a role each.
4. Optional: the owner adds the company's own provider keys under **Settings → Integrations**, so their usage is billed to them.
5. The owner sets retention, blind screening and the verification mode.

Use invites rather than listing the whole domain. Someone who signs in **before** being invited gets a separate, empty workspace of their own. Accepting an invite moves them to the company's workspace.

A person works in one workspace at a time. There is no switch between workspaces in the app, so someone who serves two companies needs two accounts.

## Shared limits

Set the same values on both backends. Counters are in the database, so failover doesn't reset them.

| Variable | Default per workspace and day |
|---|---|
| `QUOTA_RESUME_UPLOADS_PER_DAY` | 500 |
| `QUOTA_AI_CALLS_PER_DAY` | 300 |
| `QUOTA_VERIFICATIONS_PER_DAY` | 300 |
| `QUOTA_EMAILS_PER_DAY` | 30 |

The defaults are per workspace: ten workspaces can use ten times as much of your Gemini quota and database space. On free plans, lower them.

## Removing a company

The owner deletes the workspace under **Settings** (permanent, with a typed confirmation). That removes its jobs, candidates and files. Then remove their addresses from `ALLOWED_…` on both backends. Data in backups stays until those are deleted.

## When a company needs its own deployment

Use a separate deployment when a contract asks for a separate database, a specific region, or its own encryption secret. Workspaces can't offer that.

- **Separate:** database, `PROVIDER_KEYS_SECRET`, backends, Worker (change `name` in `wrangler.toml`), Firebase project and frontend build. The frontend has the API address built in, so each deployment needs its own build and address.
- **Can be shared:** the model service. It keeps nothing. Give it a separate Space if the contract requires that too.

Each one has to be released, monitored and backed up separately, so prefer workspaces where the contract allows it. There is no tool that moves a workspace between deployments.

---

# Part C: Running it

## Releasing a new version

1. Publish the release. This rebuilds the frontend.
2. Render: **Manual Deploy** of the release's commit. Check `/health`.
3. VM: `git fetch --tags && git checkout <new tag>`, then in `deploy/oracle` run `docker compose up -d --build`. Render answers while the backend restarts.

The two versions run side by side for a few minutes on the same database. If the model service changed, update the Space as well.

**Going back:** use Render's rollback, check out the previous tag on the VM and run the compose command again, or run `npx wrangler rollback` for the Worker.

## Monitoring

Point an uptime checker at all four: the Worker's, the VM's and Render's `/health`, and the Space's `/health`. Without it you won't notice that you are running without a standby or without models. For traces and metrics see [docs/OBSERVABILITY.md](../docs/OBSERVABILITY.md).

| Stops | Effect |
|---|---|
| Oracle VM | The Worker uses Render within about 15 seconds. New resumes wait in the queue while Render has `RESUME_WORKERS=0`; set it to `1` if the outage lasts |
| Render | None while the VM is up |
| Model service | The app stays up, but jobs can't be saved, scores come from the keyword matcher, and code and README checks are skipped |
| Atlas | Everything |
| Cloudflare | The API can't be reached until the frontend is rebuilt with a backend's own address. The VM refuses requests without the Worker's key, so that would be Render |

The model service, Atlas and the Worker have no standby.

## Backups

Run `mongodump` every night from a machine you control, encrypt the file, and keep it somewhere other than the VM. Restore one into an empty database once to make sure it works. Delete old dumps in line with the retention you promise your customers: they contain candidate data.

## Privacy

Every host here processes personal data for every workspace. Name them in your privacy notice, and check that each one's terms allow it and in which region it runs. The model service receives text from resumes and job descriptions; it doesn't store or log it.

## Model speed

Measured with two CPU threads on a desktop PC; a free host can be slower.

| Model | Per text | Largest request the backend sends |
|---|---|---|
| CodeBERT (copied code) | 0.45 s | 8 code chunks, about 4 s |
| BGE-large (READMEs, project names) | 1.5 s for a long README | 4 long READMEs, about 6 s, or 16 short lines |
| MiniLM (role match) | 0.02 s | 16 texts |

The model service works on one batch at a time for all workspaces. The copied-code check stops after 60 seconds per repository. At most 40 chunks per repository are compared, larger repositories are sampled by file, and finished batches are cached so a later check continues from them.
