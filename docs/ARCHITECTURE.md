# Architecture

How ResumeAI is put together, for developers joining the project. For setup and tuning see [SCALING_DATABASE_AUTH.md](SCALING_DATABASE_AUTH.md); for the scoring algorithms in depth see [PROJECT_REPORT.md](PROJECT_REPORT.md).

## Components

```
Browser (React SPA, Vite)
   │  Firebase ID token  or  workspace API key (rai_…)
   ▼
FastAPI backend (backend/app/main.py)
   ├─ auth.py / org.py ........ who is calling, which workspace
   ├─ routes/ ................. HTTP endpoints
   ├─ services/task_queue.py .. durable queue; workers run inside the API process or as `python -m app.worker`
   └─ services/ ............... parsing, verification, scoring, usage checks
   │
   ├─ MongoDB (Motor) ......... all state, including the task queue
   └─ External APIs ........... Gemini, Groq, GitHub, Firecrawl, Apify, DuckDuckGo, Composio
```

Any number of API and worker processes can share one database: no state that matters lives in process memory or on local disk. Uploads are in `upload_files` until processed, tasks are claimed atomically with heartbeats (a clean shutdown re-queues its tasks at once; a crashed process's tasks are re-queued after `TASK_STALE_SECONDS`; each claim has a `claim_id`, and a worker's task updates only apply while it still holds its claim, so a slow worker whose task was re-queued can't overwrite the newer run or save its result; verification results carry the start of the run that made them (`runStartedAt`) and are only replaced by a run that started later; the first result is insert-only under a unique index on `candidateId` + `resumeVersion`), rate limits are counters in `rate_limits`, GitHub repository searches are cached in `github_search_cache`, workspace provider keys are read per request, and project reviews keep their progress on the candidate.

## Request flow: screening a batch of resumes

```
POST /api/v1/jobs/{job_id}/upload        store files in `upload_files`, insert one `tasks` doc per file, return immediately
        │
task_queue dispatcher                      atomically claims queued tasks (workspace with the fewest running
        │                                  first, so workspaces share workers), runs RESUME_WORKERS in parallel,
        │                                  heartbeats, re-queues tasks whose worker died
        ▼
resume._parse_and_store                   text extraction → Gemini parse (bounded concurrency, retries)
        │                                  → section embeddings → de-duplicate → `candidates`
        ▼
unified_verification                      in parallel (asyncio.gather):
        │                                    GitHub v2 15-step authenticity pipeline
        │                                    LinkedIn lookup (Firecrawl → Apify fallback) vs. resume claims
        │                                    web search (DuckDuckGo → Firecrawl search when it answers nothing)
        │                                  → `verification_data` with per-source status
        │                                  (skipped in shortlist mode below the role-match threshold)
        ▼
scoring                                   per-skill evidence scores + JD match + credibility
        │                                  → `applications` (one per job × candidate)
        ▼
GET /api/v1/jobs/{job_id}/tasks          progress the pipeline page polls (no-store; polling backs off while nothing changes)
GET /api/v1/jobs/{job_id}/candidates     ranked list, paged: ?limit= (default 1000, max 5000) &after=<next> cursor; returns total and next (null on the last page); ?skip= still works
```

Verification mode is a workspace setting (`PUT /api/org/verification`, owners and admins). "all" (the default) checks every upload. "shortlist" parses and skill-scores every upload, but runs the external checks only when the role match reaches the threshold (default 60) with no required skill missing; the rest show credibility as "Not checked yet" (`verification_state: "not_checked"`, score null). `POST /api/v1/jobs/{job}/candidates/{candidate}/verify` (`candidate.verify`) queues a run for one candidate without re-uploading (one at a time per candidate, rate-limited, one `verification` quota unit); it re-runs only the sources that couldn't be checked last time unless `full=true`, then rescores the candidate's existing applications. `GET` on the same path returns the run's state. The run is a task (`type: "verify"`) with the job's `job_id`, so deleting the job or the candidate removes it; upload progress, reports and cover-letter pairing skip it. Before any provider call the worker checks that the job, the application and the job's workspace still exist, and uses that workspace's keys (never the server's for a missing workspace). A stored result older than the resume on file (a replacement upload) is never reused for scores.

Each source's status is stored in `verificationStatus.sources` (ok / failed / rate_limited / unavailable / skipped). A GitHub repo list that failed after its first page counts as not checked (`unavailable` / `rate_limited`), not as a partial score. Sources that couldn't be checked are left out of credibility and the weights (GitHub .5, LinkedIn .2, web .3) are re-normalised over the ones used (`matchScore.sourcesUsed`); with none usable there is no score. Calls to Gemini, Groq, GitHub, Firecrawl and DuckDuckGo retry transient failures (429, 5xx, timeouts) with exponential backoff and jitter, honouring Retry-After up to `RETRY_MAX_WAIT_SECONDS` (`app/services/http_retry.py`).

Removing a candidate (`DELETE /api/v1/jobs/{job}/candidates/{candidate}`, owners, admins and recruiters, not API keys) deletes the application (with its status history, interview questions and cover letter), the job's evaluations, scorecards, interviews and tasks for that candidate, and their leftover uploaded files in MongoDB and `RESUMES_DIR`. When no other application remains, the `candidates` and `verification_data` documents go too. It is refused (409) while the resume is still being screened or an interview is booked (a self-scheduling pick that was abandoned for longer than `BOOKING_CLAIM_TIMEOUT` doesn't count); cancel the interview first so the calendar event is removed and the candidate is told. Removal and the writers it races with share one guard on the application (`app/services/erasure.py`): removal takes a `removing` lease, and every calendar change (booking, self-scheduling link, reschedule, cancel, a candidate's pick) takes a `booking` lease, each only while the other is free. The removal renews its lease before acting and deletes the application only while the lease is still its own, so a removal whose lease expired and was taken over stops. Evaluation and scorecard writes that inserted a record while a removal ran delete that record; updates to existing records are left alone. Resume files that can't be deleted are kept in `file_cleanup` and retried by every removal and by the task dispatcher. A cancelled interview whose calendar event couldn't be deleted leaves a `calendar_tombstones` entry (provider, account, event id, time; no candidate details). Deleting a job runs the same purge (`purge_unused_candidate` in `app/routes/resume.py`) for each of its candidates once the applications are gone, so people in no other job lose their candidate record, resume file and verification data too. The job's candidate ids are recorded in `job_cleanups` before the job document is deleted, and the record is removed only when the cleanup has finished, so a job deletion that stops part-way is finished by calling DELETE again (the record stands in for the job) by the script below, or by deleting the workspace (which finishes the workspace's unfinished job deletions first). `python -m scripts.purge_orphan_candidates [--org ID] [--apply]` (dry run by default) finishes unfinished job deletions and purges candidates left without any application by job deletions before this.

Scoring weights (`app/services/scoring.py`, Settings > Scoring): owners and admins set how much each resume section and GitHub count towards role match, and how much each external check counts towards credibility. A job copies the workspace's weights when it is created and keeps them, so its candidates are always compared by the same rules; `POST /api/jobs/{job_id}/rescore` moves a job to the current weights in batches, from stored resumes and verification results, with no new checks or AI calls. Verification results are always stored with the default weights and re-weighed per job. The settings page also downloads and loads the weights as XML (`frontend/src/lib/scoringXml.js`), read in the browser only.

Data retention (`app/services/retention.py`, Settings > Data retention): an owner or admin can have candidates deleted or anonymised N months after their application became Rejected (optionally Hired). Every API process starts a background loop (`RETENTION_CHECK_SECONDS`, default 3600, 0 = off); each run first takes a lease in `locks` (`_id: "retention"`, `until`), so only one process acts per interval however many instances share the database. Deleting reuses the manual removal; anonymising keeps the application's status, dates, status history and numeric scores and strips everything personal. Candidates still screening or with an upcoming interview are skipped until the next run. Each run acts on a scan, so before acting it re-reads the application and the current policy, and the delete or anonymise write only matches the revision it checked (status and `updated_at`): a candidate reopened or moved meanwhile is skipped. Anonymising marks the application `anonymize_pending` and sets `anonymized_at` only after every related record and file is clean; an interrupted cleanup is retried by the next run. The pipeline shows "will be deleted on <date>" in the dossier, and the settings page previews how many candidates a policy would affect. A candidate's data can be downloaded as a zip (JSON plus any resume file still kept) for subject access requests.

Interview questions (`GET /api/jobs/{job}/candidates/{candidate}/interview-questions`) are generated by Groq on first request and cached on the application. Requests that arrive while a run is under way wait for its answer, so it is paid for once. The fact checker (`POST /api/fact-checker/{candidate}`) answers questions from the resume and verification evidence. Job descriptions can be drafted with AI (`POST /api/jobs/generate-description`, Groq): the recruiter gives a title and notes, gets a draft description, required/preferred skills and inclusive-language notes back, and edits them before saving; nothing is stored.

Job edits carry the `version` they started from: `PUT /api/jobs/{job}` answers 409 when someone else saved in between (without a version, the last write wins). `POST /api/jobs` takes an `Idempotency-Key` header, so sending the same request again returns the job the first one made.

## Authentication and workspaces

- Every `/api` route requires `Authorization: Bearer …`, either a Firebase / Google ID token verified against Google's signing keys, or a workspace API key (`rai_…`, looked up by SHA-256 hash).
- Each user has one active **workspace** (`users.org_id`). It is created on first sight; their earlier jobs move into it.
- Jobs carry `org_id`. `require_job_owner` / `require_candidate_access` (in `auth.py`) return 404 for anything outside the caller's workspace.
- Roles: owner, admin (invites, members, API keys), member. Invitations are single-use, expire after 14 days and only work for the invited email address. A role change to anything below admin revokes that person's API keys.
- Privacy rights (signed-in people only, never API keys): `GET /api/auth/me/export` returns the caller's own records as JSON (account, memberships, API key metadata, calendar/Slack connection metadata, invites sent, their last 1000 activity events; no key hashes, tokens or invite links). `DELETE /api/auth/me` with `{"confirm": "DELETE"}` leaves every workspace the way removing a member does (keys revoked, calendar connections dropped and revoked, taken off hiring teams), deletes their pending invites and `users` record, and deletes a workspace they own alone; 409 if they own one with other members. The browser then deletes the Firebase sign-in.
- `DELETE /api/org` with `{"confirm": "<workspace name>"}` (owner only) deletes the workspace: every job through the job-deletion path, its interviews, tasks and files, candidates no other workspace holds (records, resume files, verification data), invites, API keys, provider keys, calendar and Slack connections (revoked at the provider), usage counters, the activity log, members and the workspace record; members' `users.org_id` is cleared. It first marks the workspace `orgs.deleting` (one atomic update), so every member and API-key request for it gets 409 "This workspace is being deleted." (`app.org.ensure_org` / `access`; `GET /api/org` still answers, with `deleting: true`), and takes the removal lease on every application (`app/services/erasure.py`), so public scheduling links can't book either. 409, with the marker cleared, while a booking or candidate removal holds a lease, a resume of the workspace is being processed or an interview is upcoming. Every cleanup step can run again and the workspace record goes last: if a deletion stops part-way the marker stays and the next `DELETE /api/org` (or account deletion) by the person who started it (`orgs.deleting.by`) resumes it, even after their membership was already removed.
- Public legal pages: `/privacy` (privacy notice, with a copyable candidate notice at `/privacy#candidates`) and `/terms`. Both are templates with [bracketed] placeholders for whoever runs the service.

## Data model (MongoDB)

| Collection | One document per | Key fields |
|---|---|---|
| `jobs` | Job posting | `org_id`, `owner_uid`, `status` (Active/Draft/Closed), `required_skills`, `jd_embedding`, `blind_screening` (true/false, null = workspace setting), `scoring` (the weights this job is scored with, copied from the workspace when created; unset = defaults) |
| `tasks` | Uploaded file | `job_id`, `status` (queued/processing/done/failed), `attempts`, `worker_id`, `claim_id`, heartbeat |
| `upload_files` | Uploaded file not yet processed | `_id` (stored name), `data` (bytes), `expires_at` (TTL); deleted once processed |
| `rate_limits` | User (or IP, API key) × bucket × minute | `count`, `expires_at` (TTL) |
| `resume_files` | Original resume kept in Cloudflare R2 | `_id` (stored name), `job_id`, `candidate_id`, `org_id`, `stored` (false while it waits for R2), `size` |
| `github_search_cache` | SHA-256 of a GitHub repository search query | `results`, `expires_at` (TTL, 48 h) |
| `candidates` | One person per workspace (matched by name and phone), with their latest upload | `candidate_id`, `parsed.personal_info`, `parsed.skills/education/experience`, `github_username`, `linkedin_url` |
| `applications` | Candidate × job | `status`, `status_history` (every change, newest 50: `status`, `at`, `by`, `source` human/ai/system), `identity_revealed` (`by`, `by_name`, `at`, `reason`: blind screening reveal, recorded by Reveal identity or a person's first move to Interview/Offer/Hired; API keys and automatic moves never reveal), `score_details` (`jd_match_score` 0–10, `overall_score`, `skill_matches`, `weights` used; unset = defaults), `interview_questions`, `resume` (the upload this application was scored on: parsed resume, file name, profile links; `app/services/app_resume.py`. Every job view, the AI features and blind masking read it, so a later upload of the same person to another job changes nothing here; applications saved before it existed fall back to `candidates`. Until the application has it, the upload's task keeps it as `resume_snapshot`, so a task recovered after a crash uses its own upload. `resume.version` identifies what verification checks (profile links, claims, parsed resume)) |
| `verification_data` | Candidate × resume version | `resumeVersion` (none on results from before versions; only applications from before resume copies read those, a versioned application with no result for its version shows not verified yet), `verificationStatus` (github / linkedin / webCheck), source details, discrepancies. Verify from a job checks that application's resume and rescores only applications with the same version; removing an application drops results of versions no other application has |
| `evaluations` | Submitted interview | per-question covered points, total score |
| `scorecards` | Job × candidate × interviewer | `status` (requested/draft/submitted), `ratings` (1–4 + evidence per competency), `recommendation`, `history`; the template is `jobs.scorecard` |
| `users` | Person who signed in | `uid`, `email`, `org_id` (active workspace) |
| `orgs`, `org_members` | Workspace, membership | `name`, `blind_screening`, `scoring`; `org_id` + `uid` + `role` |
| `invites` | Invitation | `email`, `role`, `token`, `status`, `expires_at`, `email_sent` |
| `api_keys` | Workspace key | `key_hash`, `prefix`, `created_by`, `last_used_at`, `revoked_at` |
| `user_connections` | Person × workspace × provider (Google, Microsoft) | `email`, `scopes`, encrypted `access_token`/`refresh_token`, `expires_at`, `status` (active/expired) |
| `slack_connections` | Workspace | encrypted `bot_token` or `webhook`, `team`, `channel_id` |
| `oauth_states` | Pending OAuth sign-in | PKCE `verifier`, `uid`, `org_id`, `provider`, `expires_at` (TTL) |
| `file_cleanup` | Resume file a removal couldn't delete | absolute `path` or `r2:<object key>`, `attempts`, `last_try` |
| `calendar_tombstones` | Calendar event left behind by a removed candidate's cancelled interview; or one a booking created but couldn't record or delete (with `interview_id` and `reason`), retried by the task dispatcher's sweep (due items by `next_try_at`, failures back off up to 6 hours): kept if the interview is scheduled with that event, deleted otherwise | `org_id`, `organizer_uid`, `provider`, `provider_account`, `provider_event_id`, `start`/`end`, `interview_id`, `reason`, `attempts`, `next_try_at` |
| `audit_events` | Recorded action (append-only, best-effort: written after the change, a failed write is logged, not raised; TTL `AUDIT_RETENTION_DAYS`, default 730) | `org_id`, `at`, `actor` (user / api_key with `key_prefix` / system / ai, with role and name, no email), `action`, `target` (job_id, candidate_id, uid, invite_id...), `details` (ids and names only, never resume text or email addresses; uploads list `task_ids`), `request_id` |
| `interviewer_locks` | One per interviewer, held while a time is checked and booked, so two bookings can't take the same slot | `_id` (uid), `token`, `until` |
| `interviews` | Scheduled or proposed interview | `org_id`, `job_id`, `candidate_id`, `interviewer_uids`, `organizer_uid`, `provider`, `start`/`end` (UTC), `status` (proposed/booking/scheduled/cancelled), `provider_event_id`, `join_url`, `token_hash` + `offered_slots` + `token_expires_at`, `history` |

Indexes for every hot query are created at startup (`database.ensure_indexes`).

## Backend layout

| Path | Responsibility |
|---|---|
| `app/main.py` | App, CORS, router mounting, queue start/stop |
| `app/auth.py` | Token verification, API key sign-in, job/candidate access checks |
| `app/org.py` | Workspace resolution, roles, invitation email (Composio Gmail), key hashing |
| `app/routes/auth_routes.py` | `/api/me`: who is signed in, personal data export, account deletion |
| `app/routes/job_routes.py`, `app/services/job_deletion.py` | Job CRUD with candidate counts; resumable job deletion |
| `app/routes/jd_routes.py` | Write a job description with AI from a few inputs (the recruiter edits it before saving) |
| `app/routes/resume.py` | Upload, task progress, candidate list, status changes, candidate removal and verification endpoints |
| `app/services/resume_pipeline.py` | The parse → verify → score pipeline the task queue runs (`process_resume_task`, `process_verify_task`) |
| `app/services/candidate_removal.py`, `app/services/candidate_status.py` | Removing a candidate and purging people in no job; the status list (matches `frontend/src/lib/statuses.js`) |
| `app/routes/org_routes.py`, `app/services/workspace_deletion.py` | Workspace, members, invitations, API keys, plan & usage; resumable workspace deletion |
| `app/routes/integration_routes.py`, `app/services/integrations.py` | Per-user Google/Microsoft OAuth connections (signed state, PKCE, public callback hands the code to the signed-in app, which finishes it for the same user and workspace; encrypted tokens, refresh; Microsoft work or school accounts only; Google calendar permission required, Gmail optional) and the workspace Slack app or webhook |
| `app/routes/scoring_routes.py`, `app/services/scoring.py` | Scoring weights per workspace and per job, re-scoring a job |
| `app/routes/retention_routes.py`, `app/services/retention.py` | Retention policy, preview, background run with a Mongo lease, candidate data export |
| `app/routes/scheduling_routes.py`, `app/services/scheduling.py` | Free/busy, common free slots, booking, self-scheduling links (public page), reschedule, cancel. A candidate's pick claims the link (`booking`); any failure before the calendar event exists gives it back, once the event exists the booking is saved before email and Slack (whose failures are reported, never fatal), and a claim older than `BOOKING_CLAIM_TIMEOUT` seconds (default 300) is free again for the candidate and can be cancelled |
| `app/services/audit.py`, `app/routes/activity_routes.py` | Audit log: `audit.record(...)` (awaited, never raises), request ids, retention; the owner/admin Activity page with filters and CSV export |
| `app/routes/reports.py` | Hiring reports: funnel, time in stage, stuck candidates, job health, pain points, CSV export |
| `app/routes/onboarding_routes.py`, `app/services/sample_data.py` | Dashboard getting-started checklist (ticked from real data, dismissal per person and workspace) and the one-click sample job: fictional, precomputed candidates tagged `is_sample`, one per workspace, left out of reports and usage |
| `app/routes/interview_questions_routes.py`, `evaluation_routes.py`, `fact_checker_routes.py`; `app/services/interview_questions_service.py`, `app/services/fact_checker_service.py` | Interview kit: AI questions, evaluations, and the fact checker (classifies the interviewer's question, then answers from stored evidence) |
| `app/routes/cover_letter_routes.py`, `app/services/cover_letter_service.py` | Cover letters: attach, detect and pair in bulk uploads, AI analysis (evidence only, never scored) |
| `app/routes/project_review_routes.py`, `app/services/project_reviews/` | On-demand AI review of a candidate's deployed projects (evidence only) |
| `app/routes/unified_verification_routes.py` | Read a candidate's stored verification result |
| `app/routes/observability_routes.py`, `app/routes/client_error_routes.py` | Grafana link for Settings > Observability; browser error reports ([OBSERVABILITY.md](OBSERVABILITY.md)) |
| `app/mcp_server.py` | MCP endpoint at `/mcp` for AI assistants, API-key auth ([MCP.md](MCP.md)) |
| `app/routes/scorecard_routes.py`, `app/services/scorecards.py` | Interview scorecards: template, submissions, independent review, evidence summary |
| `app/services/task_queue.py` | Durable MongoDB queue |
| `app/services/object_store.py` | Cloudflare R2: put, get and delete an object (signed S3 requests) |
| `app/services/upload_store.py` | Uploaded files in MongoDB; workers read them through a temporary copy removed after each task (`RESUMES_DIR` only for files saved before). With R2 configured it also keeps the original of each application's current resume |
| `app/services/parser.py` | Gemini / langextract resume parsing |
| `app/services/unified_verification.py` | Runs and merges GitHub, LinkedIn and web verification |
| `app/services/github_services_v2/` | 15-step GitHub authenticity pipeline (matching, code/README similarity, behaviour, signal fusion) |
| `app/services/skill_matching/` | Evidence-weighted semantic skill scoring |
| `app/services/linkedinScraper.py` | LinkedIn lookup: Firecrawl `fullenrich/people/match`, Apify fallback |
| `app/services/usage_service.py` | Live limits of external API keys |
| `app/services/provider_keys.py` | Per-workspace provider keys (Fernet-encrypted), `key_for(provider)` with the server key as fallback |
| `app/services/quota.py` | Daily workspace quotas and per-user rate limits, stored in MongoDB |
| `app/services/status_history.py` | Every application status change (with who, when, source) and its audit event |
| `app/services/blind.py` | Blind screening: masks identity in API responses until a person reveals it |
| `app/services/coding_profiles/`, `app/services/portfolios/` | Competitive-programming profiles; portfolio and community profiles (evidence only, never scored) |
| `app/services/verifier.py`, `app/services/search.py` | Web verification of education and employment (DuckDuckGo, Firecrawl fallback) |
| `app/services/embedding_service.py` | all-MiniLM-L6-v2 embeddings for skill matching: local FastEmbed, or an OpenAI-compatible service when `EMBEDDING_SERVICE_URL` is set. `remote_embed` sends any model's texts to that service (BGE-large and CodeBERT when the ML packages aren't installed) |

## Frontend layout

See [frontend/README.md](../frontend/README.md) for routes, the shared UI kit and design tokens. In short: pages in `src/components/`, API clients in `src/services/`, theme and statuses in `src/lib/`. Every API call goes through `services/api.js`, which attaches the Firebase token; a 401 signs the user out.
