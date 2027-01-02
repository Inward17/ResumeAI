# Security

## Reporting a vulnerability

Don't open a public issue. Use **Report a vulnerability** on this repository's Security tab if it's available; otherwise contact the repository owner privately through GitHub. Include the steps to reproduce and the impact.

## Personal data breaches

If personal data may have been exposed (candidate or account data, keys, tokens):

1. Contain it: revoke the exposed keys or tokens, take the affected part offline if needed, keep logs.
2. Assess what data, whose, how many people and the risk to them. Record it, even if nobody needs to be told.
3. Tell the affected workspaces (they are the controllers of candidate data) without undue delay.
4. The operator, for account data, and each workspace, for candidate data: notify the supervisory authority within 72 hours when there is a risk to people (GDPR Art. 33), tell the people when the risk is high (Art. 34), and under India's DPDP Act notify the Data Protection Board and each affected person.
5. Fix the cause and add a test.

See [docs/PRIVACY_COMPLIANCE.md](docs/PRIVACY_COMPLIANCE.md) for roles, data held and what each law asks.

## What this app protects

ResumeAI stores resumes and candidate personal data (names, emails, phone numbers, employment and education history), plus interview evaluations. It holds API keys for paid services. Treat all of it as sensitive.

## Security review guidelines

Flag any change that breaks these rules. Severity guidance is in [AGENTS.md](AGENTS.md#review-guidelines).

### Authentication

- Every API route requires `get_current_user`, applied to the routers in `backend/app/main.py`. A new router must be included the same way.
- The only exceptions are the `public_router`s in `main.py`: the OAuth callback (`/api/integrations/oauth/callback/…`), which stores nothing: it checks the HMAC-signed, expiring `state` and sends the code back to Settings, and the signed-in app finishes with `POST /api/integrations/oauth/finish`, which uses the state up once and saves the connection only when the signed-in user and workspace are the ones that started the sign-in and the candidate's scheduling page (`/api/public/schedule/{token}`, by a random token stored only as a hash, expiring and single-use). Both are rate-limited per IP, and the scheduling page returns only the job title, workspace name, interviewer names and slot times. Anything added to a public router needs the same justification.
- `GET /` (liveness) and `GET /health` (readiness: pings MongoDB) have no auth and return only a status word: no version, configuration or error details.
- Per-IP rate limits use the address uvicorn reports. Only proxies listed in `FORWARDED_ALLOW_IPS` may set it through `X-Forwarded-For`; never set it to `*` (clients could then choose their IP). See docs/DEPLOYMENT.md.
- ID tokens must keep being verified for signature, issuer, audience and expiry (`backend/app/auth.py`).
- `AUTH_DISABLED` is for local development only. `check_auth_disabled_allowed()` in `main.py` refuses it on hosting platforms (their environment variables), on port 7860 and with `ENVIRONMENT`/`APP_ENV=production`; extend that list for new hosts. `VITE_AUTH_DISABLED` must stay gated on `import.meta.env.DEV`, so production bundles never contain the bypass.

### Workspace isolation

- Data belongs to a workspace. Job queries must filter on `org_id` from `ensure_org(user)`.
- Routes under a job use `require_job_owner`, and routes taking a candidate id use `require_candidate_access`. Flag any route that accepts a job or candidate id without one of these checks.
- Return 404, not 403, for another workspace's resource, so ids aren't revealed.
- A workspace API key acts only inside its own workspace.

### Roles and invitations

- Changing the workspace, members, invites or API keys requires an owner or admin (`require_manager`). The one exception: members may remove themselves.
- Candidate access and decisions, job, member, invite, key and settings changes are written to the audit log with `audit.record(...)` (`backend/app/services/audit.py`). A new route that reads candidate data in bulk or changes any of these must record an event. Events hold ids and names only, never resume text or contact details: no email addresses (members and invites are stored by uid / invite id and their emails are looked up when the log is read). Nothing in the app updates or deletes them. Events are written after the change they describe and a failed write never fails the request, so the log is best-effort activity history, not a guaranteed or tamper-proof compliance record. Only owners and admins may read the log (`audit.view`); API keys never can.
- What each role may do with jobs and candidates is one table, `PERMISSIONS` in `backend/app/org.py`:

  | Role (stored value) | Sees | May also |
  |---|---|---|
  | Owner, Admin, Recruiter (`member`) | every job in the workspace | create, edit and delete jobs, set hiring teams, upload resumes, remove candidates, change status, re-verify, attach cover letters, run AI checks |
  | Hiring manager (`hiring_manager`) | jobs whose `team_uids` include them | change status, run AI checks (project reviews, cover letter analysis) |
  | Interviewer (`interviewer`) | jobs whose `team_uids` include them | nothing beyond viewing |

  Every role can view candidates, generate interview questions, submit evaluations and use the fact checker on the jobs it sees. Submitting an evaluation or scorecard moves an early-stage candidate to Interview only when the submitter's role has `candidate.status`; otherwise only the evaluation is saved.
- Job queries for listings must use `job_filter(access(user))`, so hiring managers and interviewers never see unassigned jobs, in lists or aggregates. Routes that change something use `require_job_action("<action>")`; an unassigned job is a 404, a job the role may see but not change is a 403.
- Blind screening (`app/services/blind.py`): when it is on for a job, candidate identity (name, contacts, profile handles and links, resume file name, schools, graduation years) is masked in API responses until a reveal is recorded on the application (`identity_revealed`: who, when, why). Only two things record it: an owner/admin's "Reveal identity" (`blind.manage`), or the first move to Interview, Offer or Hired by a person allowed to change the stage (`candidate.status`; interviews need the name and email for calendar invites). Moves by API keys (MCP included) or automatic ones (a candidate booking through a scheduling link) change the stage but never reveal: the candidate stays masked until a person moves or reveals them. Stage history on its own never reveals. While masked, scheduling responses and Slack notices use the pseudonym and report only whether the candidate email went (no address, text or provider error). Masking happens on the server, so every surface that returns candidate data for a job (list, dossier pieces, interview questions, cover letters, project reviews, fact checker, verification data, reports and CSV, interviews list, MCP) must go through it. Recruiters and API keys can't change the setting or use Reveal.
- Workspace API keys always act with Recruiter (`member`) rights. Only owners and admins can create them, and they stop working when the creator leaves or stops being an owner or admin: changing someone to Recruiter, hiring manager or interviewer (from Settings or by accepting an invite) revokes their keys, and the audit event records how many. Keys can't delete jobs, remove candidates or cover letters, or schedule interviews.
- Accepting an invite as someone already in the workspace changes their role only when the person who sent the invite is still an owner or admin, and never for the owner; otherwise it is refused (409) and the invite stays pending.
- The workspace owner can't be removed or demoted.
- Invites must stay random, expiring, single-use and bound to the invited email address: accepting needs a signed-in account with that address.
- Every email sent through Composio (`app.org.send_email`: invites, and interview emails when the organizer's own mailbox isn't connected) needs a verified sender email and counts against the workspace's daily `email` quota (`QUOTA_EMAILS_PER_DAY`, default 30; given back when the send fails). Creating invites is rate-limited per user, and an address gets at most one invite email per workspace per day. Workspace and inviter names go into the email as plain quoted text: one line, at most 60 characters, links broken apart. When an email can't go out, the invite is still created and the link is shown to copy.

### Secrets

- Never commit `.env` files, keys or real connection strings. `.env.example` holds placeholders only.
- Anything with a `VITE_` prefix ends up in the browser bundle, so it must never hold a secret. Firebase web config is the exception: it's public by design.
- Workspace API keys are stored only as hashes and shown once, at creation.
- Workspace provider keys and calendar, email and Slack tokens (and Slack webhook URLs) are Fernet-encrypted with `PROVIDER_KEYS_SECRET` and never returned by the API. Each encrypted value carries its workspace id and is only used by that workspace; a value found under another workspace counts as unreadable. Values saved before this binding still work and are rewritten bound the next time they are saved. OAuth scopes stay minimal, and after sign-in the browser is redirected only to `APP_URL`. Slack webhooks must be `https://hooks.slack.com/services/…`. A person's calendar and mail connections act only while they are a member of that workspace: removing or leaving deletes and revokes them.
- Keys must not appear in logs, error messages, API responses or URLs. Send them in headers where the provider allows it.
- `OTEL_EXPORTER_OTLP_HEADERS` holds the telemetry backend's API key: keep it in the host's secrets like any other key.
- Deploy secrets stay in GitHub Actions and Hugging Face settings. Workflows must not print them, or expose them to pull requests from forks.

### Untrusted input

Resumes, and everything fetched about a candidate (GitHub repositories, READMEs, LinkedIn data, web results), are controlled by the candidate.

- **Prompt injection:** a resume or README may try to instruct the model. Keep this text clearly separated from instructions in prompts, and treat model output as untrusted: validate its structure before storing it, and never execute it or use it to choose a privileged action.
- **Hidden text:** text a reader can't see (PDF render mode 3/7, white or near-white text off a coloured background, text at 2 pt or smaller or off the page; DOCX `w:vanish`, white or tiny runs, including style-defined) is kept out of parsing and scoring by `app/utils/file_utils.py` and shown in the dossier as a warning. If the PDF check itself fails, the resume is kept for people to read but gets no automated scores (`hidden_text_unchecked`, `score_source: "unchecked"`); never fall back to scoring unchecked text. Extract resume and cover-letter text from uploads through `extract_document_bounded` (a child process stopped at `TEXT_EXTRACT_TIMEOUT_SECONDS`, with page, text and unpacked-size limits), never straight from pdfplumber or python-docx.
- **User-facing errors:** plain words only. No environment variable names, exception types or provider error text in API responses or the UI; log the detail on the server.
- **Uploads:** keep the extension allow-list and the size limit, enforced on the server. Stored names must stay `uuid_basename`, so a filename can't traverse paths. Never serve an upload as active content.
- **Cloned or fetched code:** GitHub analysis must never execute candidate code or install its dependencies.
- **Outbound requests:** URLs and usernames from resumes must not let a caller reach internal addresses or arbitrary hosts (SSRF). Validate the host before fetching, and use timeouts.
- **Database queries:** never pass request JSON directly into a MongoDB filter, because it can inject operators. Use typed models and cast ids.
- **Rendering:** candidate and model text must render as plain text. Flag `dangerouslySetInnerHTML`, and `href` values built from candidate data that could be `javascript:` links.

### Personal data

- Don't log resume contents or contact details. Log candidate ids instead.
- Deleting a job must also remove its applications and evaluations, and purge (same as removing a candidate) every candidate of the job who is in no other job, so no candidate data is left that nothing can reach. Like removing a candidate, it is permanent, so workspace API keys can't call it.
- Original resume files (`app/services/object_store.py`, only when R2 is configured) live in a private bucket and reach people only through `GET /api/v1/jobs/{job_id}/candidates/{candidate_id}/resume-file`: never make the bucket public or hand out its URLs. The route needs access to the job, refuses workspace API keys and masked candidates (a file can't be masked), and is recorded in the activity log. Object names are hashes, so they carry no candidate names. Anything that deletes an upload must go through `upload_store.delete` or `resume_pipeline.delete_stored_uploads`, which remove the R2 object too.
- Removing a candidate from a job (`DELETE /api/v1/jobs/{job_id}/candidates/{candidate_id}`, `candidate.delete`) must remove everything stored for that application, and the candidate's resume and verification data once no job holds them. It is permanent, so workspace API keys can't call it, even though they otherwise act with Recruiter rights. A write that can recreate candidate data (bookings, evaluations, scorecards) must go through the application's removal guard in `app/services/erasure.py`, and a resume file that can't be deleted must stay in `file_cleanup` until it is.
- Retention policies (`orgs.retention`, owner/admin only, off by default) delete or anonymise candidates some months after a final status, with the same refusals as a manual removal. Anonymising must leave nothing that identifies the person (name, contacts, links, resume text or file, cover letter, interview notes, raw verification data); only status, dates, history and scores stay for reports.
- The candidate data export (`GET /api/v1/jobs/{job_id}/candidates/{candidate_id}/export`, `candidate.export`: owners, admins, recruiters) returns only this workspace's records and never secrets such as scheduling-link hashes. It is a bulk copy of personal data, so workspace API keys can't call it.
- Account deletion (`DELETE /api/auth/me`) and workspace deletion (`DELETE /api/org`, owner only) are permanent, need a typed confirmation and refuse workspace API keys. Account deletion leaves each workspace through the same cleanup as removing a member (keys revoked, calendar connections revoked, off hiring teams) for every workspace they belong to and is refused while the person owns a workspace with other members; a workspace they own alone is deleted with it. Workspace deletion removes every job through the job-deletion path and everything else stored under the workspace, including its activity log, and is refused while a resume is being processed, an interview is upcoming or being booked; it marks the workspace as being deleted before removing anything, which refuses every member and API-key request for it, holds every application's removal lease so scheduling links can't book, and resumes on retry if it stops part-way; success is reported only once the workspace record, removed last, is gone. The account export (`GET /api/auth/me/export`) returns only the caller's own records and never key hashes, tokens or invite links. The `account.deleted` event holds the uid only.
- Candidate data sent to a new third-party service, or stored in new browser storage, needs a stated reason in the pull request.
- Test data and fixtures must be fictional (`example.com` addresses).
- Telemetry (`app/telemetry.py`, [OBSERVABILITY.md](docs/OBSERVABILITY.md#privacy-rules)) carries ids, counts, statuses and error types only: never names, emails, resume text, file names, prompts, query strings, URL paths of outgoing calls, exception messages or database statements. Log export to the telemetry backend stays off by default.
- Telemetry covers every workspace. The Settings > Observability tab (`GET /api/observability/config`) appears only for verified emails in `OBSERVABILITY_ADMIN_EMAILS` (never API keys), but that only hides the iframe: Grafana must enforce its own login. Anonymous Grafana access exists only in `docker-compose.observability.yml`, bound to 127.0.0.1.

### Browser and transport

- `CORS_ORIGINS` must list exact origins. Never use `*`, because credentials are allowed.
- Error responses must not leak stack traces, connection strings or provider responses.
- Built pages carry a content security policy (`frontend/vite.config.js`). A new script, font, API or stylesheet host must be added there; never add `'unsafe-inline'` or `'unsafe-eval'` to `script-src`.

### Dependencies and CI

- A new dependency needs a stated reason. Pin versions of security-sensitive ones, and check that the package name is the intended one.
- Workflows keep least-privilege `permissions`. Flag untrusted pull request input used directly in a `run:` step.
