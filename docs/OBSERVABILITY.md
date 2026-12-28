# Observability

The backend can send traces, metrics and logs with [OpenTelemetry](https://opentelemetry.io/) over OTLP/HTTP to any backend that speaks it: Grafana Cloud, Honeycomb, SigNoz, Jaeger, Datadog, or the local Grafana stack below. The frontend reports browser errors to the backend.

It is **off by default**. While off, no exporter or SDK provider is created and every hook is a no-op call.

## Turn it on

Set in `backend/.env` (or the host's secrets):

| Variable | Default | Meaning |
|---|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | Collector base URL, e.g. `http://localhost:4318`. Setting it turns telemetry on. |
| `OTEL_EXPORTER_OTLP_HEADERS` | unset | Auth headers for a hosted backend, `key=value,key2=value2`. **A secret.** |
| `OTEL_ENABLED` | unset | `true` turns it on without an endpoint (sends to `http://localhost:4318`); `false` forces it off. |
| `OTEL_SDK_DISABLED` | unset | `true` forces it off. |
| `OTEL_SERVICE_NAME` | `resumeai-backend` | Use e.g. `resumeai-worker` for `python -m app.worker`. |
| `SERVICE_VERSION` or `GIT_SHA` | `unknown` | `service.version` resource attribute. |
| `DEPLOYMENT_ENVIRONMENT` (else `ENVIRONMENT`, `APP_ENV`) | `development` | `deployment.environment` resource attribute. |
| `OTEL_RESOURCE_ATTRIBUTES` | unset | Extra resource attributes; wins over the three above. |
| `OTEL_TRACES_SAMPLER`, `OTEL_TRACES_SAMPLER_ARG` | see [Sampling](#sampling) | |
| `OTEL_TRACES_EXPORTER`, `OTEL_METRICS_EXPORTER` | `otlp` | `none` turns one signal off; `console` prints it (debugging). |
| `OTEL_LOGS_EXPORTER` | `none` | `otlp` also ships log lines. See [Logs](#logs). |
| `OTEL_METRIC_EXPORT_INTERVAL` | `60000` | Milliseconds between metric exports. |

The other standard `OTEL_EXPORTER_OTLP_*` variables (per-signal endpoints, timeouts, compression) work as documented by OpenTelemetry. Only OTLP over HTTP/protobuf is installed.

The API process starts telemetry in its lifespan; `python -m app.worker` starts it too. Both flush on shutdown.

## What is collected

### Traces

- **Incoming requests**: one server span per request, from FastAPI's own telemetry (route template, method, status). `/` and `/health` are not traced.
- **Outgoing HTTP** (httpx): Gemini, Groq, GitHub, Firecrawl, Apify, Google, Microsoft, Slack, Composio, coding-profile sites.
- **MongoDB**: one span per command inside a traced request or task (collection and command name only).
- **Resume tasks**: `resume_task.process` (task id, job id, attempt, outcome) is a child of the upload request's trace: the upload stores the W3C `traceparent` on the task document (`trace_context`) and the worker continues it, even in another process. Children: `resume.extract`, `resume.parse`, `resume.verify` with `verify.github`, `verify.linkedin`, `verify.webSearch`, `verify.codingProfiles`, `verify.portfolios`, and `resume.score`.
- **AI calls**: `ai.gemini` / `ai.groq` with `gen_ai.system`, `gen_ai.request.model`, and Groq's token counts (`gen_ai.usage.input_tokens` / `output_tokens`).
- **Calendar and mail calls**: `integration.api` (provider, operation such as "create the event").
- **MCP tools**: `mcp.tool` (tool name).
- **Errors**: a span that ends in an exception gets status ERROR, `error.type` and an `exception` event with the exception type and stack frames (file, line, function). Server spans for 5xx responses are ERROR too.

### Metrics

| Metric | Attributes |
|---|---|
| `http.server.request.duration` (histogram: request count and latency) | `http.route`, `http.request.method`, `http.response.status_code` |
| `http.client.request.duration` / `http.client.duration` | `server.address`, status |
| `resumeai.task.queue_depth` (gauge, every 30 s) | `status` (queued, processing, parsed, verifying) |
| `resumeai.task.duration` | `outcome` (done, failed, verification_failed, crashed, ...) |
| `resumeai.task.failures` | `reason` (failed, verification_failed, crashed), `error.type` for crashes |
| `resumeai.ai.calls`, `resumeai.ai.duration` | `provider`, `outcome` (ok, error, cancelled) |
| `resumeai.ai.tokens` | `provider`, `type` (input, output) |
| `resumeai.verification.sources` | `source`, `outcome` (ok, failed, error) |
| `resumeai.quota.rejections` | `kind` (resume_upload, ai_call) |
| `resumeai.rate_limit.hits` | `bucket` |
| `resumeai.integration.errors` | `provider` (google, microsoft, slack, composio), `operation` |
| `resumeai.mcp.tool_calls` | `tool`, `outcome` |
| `resumeai.client_errors` | `kind`, `error.type` |
| `resumeai.db.operation.duration` | `db.operation.name`, `outcome` |

An AI call counts as an error when it raises or returns nothing (provider down, bad answer, key not configured). The queue depth gauge is a count of the shared queue, so every process reports the same number: use `max`, not `sum`.

In Prometheus-style backends dots become underscores and counters get `_total`, e.g. `resumeai_task_failures_total`, `http_server_request_duration_seconds_count`.

### Logs

Stdout logs stay as they are, with `trace_id=... span_id=...` appended while telemetry is on, so a log line leads to its trace.

`OTEL_LOGS_EXPORTER=otlp` also ships log records. It is off by default because some existing log lines quote provider error text, which can include candidate data. Turn it on only for a backend you would also trust with the database.

### Browser errors

The frontend catches uncaught errors, unhandled promise rejections and React render errors (a fallback page with a reload button replaces the blank screen) and sends them to `POST /api/client-errors`: kind, error type, message, stack and page path, at most 10 per page load. No sign-in needed. The backend rate-limits per IP (`RATE_LIMIT_PER_MINUTE`), refuses bodies over 16 KB, scrubs the report again, and records it as a warning log line, a `client_error` span event and the `resumeai.client_errors` metric. It works with telemetry off too (log line only).

## Privacy rules

Telemetry may hold ids (job, candidate, task, workspace), counts, statuses, provider names, durations and error types. Never names, emails, phone numbers, resume or cover-letter text, file names, prompts or model output, query strings, or database statements. How that is enforced:

- **Outgoing URLs** keep scheme and host only: paths hold GitHub usernames, profile handles and (Slack webhooks) secrets.
- **Incoming URLs** lose their query string (OAuth codes), and the tokens in `/schedule/`, `/join/` and `/invites/` paths become `:token`.
- **Exceptions** are recorded by type and stack frames, never their message or source lines: library errors quote URLs and data.
- **MongoDB spans** carry the collection and command name, never the command body.
- **FastAPI's OTel log records** are turned off: they include validation errors with the submitted values.
- **Browser reports** lose query strings, link tokens, emails and long numbers, in the browser and again on the server.

`tests/test_telemetry.py` checks spans and events against a list of forbidden attribute names and sample personal data. New spans or attributes must follow the same rules (see [SECURITY.md](../SECURITY.md#personal-data)).

## Local stack (Grafana)

`docker-compose.observability.yml` adds [`grafana/otel-lgtm`](https://github.com/grafana/docker-otel-lgtm) (Grafana, Tempo, Prometheus, Loki and an OTel collector in one container) and points the backend at it:

```bash
docker compose -f docker-compose.yml -f docker-compose.observability.yml --env-file frontend/.env up --build
# with the worker split:
docker compose -f docker-compose.yml -f docker-compose.worker.yml -f docker-compose.observability.yml -f docker-compose.observability.worker.yml --env-file frontend/.env up --build
```

Open Grafana at http://localhost:3300. It opens on the **ResumeAI** dashboard (read-only without signing in; admin / admin to edit). Only this dashboard and the Prometheus, Tempo and Loki data sources are loaded: the image's sample JVM/RED dashboards and Pyroscope are replaced by the files in `observability/grafana/`.

The dashboard, top to bottom (each panel's (i) icon explains it):

| Row | Panels |
|---|---|
| Overview | requests per minute, server error % (5xx), p95 response time, requests in progress; requests by status class; p95 by route |
| Screening queue | waiting, being processed, finished, failed; queue over time; finished tasks by outcome; time per resume (p95, median) |
| AI and outside services | AI calls, AI failure %, verification failure %, calendar/mail/Slack errors; AI calls by provider; AI p95; verification checks by source; requests refused by quota or rate limit; integration errors by provider |
| Database | MongoDB p95 by command; commands per minute (failed ones apart) |
| Browser errors | count; by kind and error type |
| Recent warnings and errors | Loki log lines at warning or above, each linked to its trace (needs `OTEL_LOGS_EXPORTER=otlp`) |
| Slow or failed requests | Tempo traces that errored or took over 1 s |

Panels say what an empty result means ("No AI calls in this time range", "Backend not reporting"). To change the dashboard, edit `observability/grafana/dashboards/resumeai.json` (or edit in Grafana as admin, then *Export > JSON* into that file); Grafana reloads the file within a minute.

For ad-hoc questions:

- **Explore > Tempo**: search service `resumeai-backend`; open an upload request to see its resume tasks under it.
- **Explore > Prometheus**: e.g. `sum by (http_route) (rate(http_server_request_duration_seconds_count[5m]))`.
- **Explore > Loki**: `{service_name="resumeai-backend"}` (the override turns log export on).

A backend run outside Docker can use the same container: start only it (`docker compose -f docker-compose.yml -f docker-compose.observability.yml up lgtm`) and set `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318`. The stack keeps data only while the container exists.

## Dashboard in Settings

The app can show the dashboard under **Settings > Observability** (an iframe in Grafana's kiosk mode, following the app's light/dark theme, with time range buttons and links to Grafana, logs and traces). It is for the people who run the service: the data covers every workspace and logs can quote candidate data, so workspace owners and admins do not see it.

| Variable | Default | Meaning |
|---|---|---|
| `GRAFANA_URL` | unset | Grafana base URL as the browser reaches it, e.g. `http://localhost:3300`. Unset: no tab, `GET /api/observability/config` returns 404. |
| `OBSERVABILITY_ADMIN_EMAILS` | empty | Comma-separated emails that see the tab. Must be verified sign-ins; API keys never qualify. Empty: nobody (except the local `AUTH_DISABLED` dev user). Everyone else gets 403. |

**The gate only hides the tab.** The iframe loads Grafana directly in the browser, so Grafana decides who sees the data:

- The local compose file turns on anonymous read-only access (`GF_AUTH_ANONYMOUS_ENABLED`, role Viewer, `GF_USERS_VIEWERS_CAN_EDIT` so Explore works without saving) and embedding (`GF_SECURITY_ALLOW_EMBEDDING`), with the ports bound to 127.0.0.1. Never use those settings on a reachable Grafana.
- A deployed Grafana (Grafana Cloud or your own) must require its own login. Embedding then needs `allow_embedding = true` and a session cookie the iframe can send (Grafana on the same site as the app, or `cookie_samesite = none` over HTTPS); otherwise use the "Open in Grafana" link. It must also be on HTTPS or on localhost: the page's content security policy blocks other plain HTTP frames.

## Hosted backends (free tiers)

Set the endpoint and the auth header; keep `OTEL_EXPORTER_OTLP_HEADERS` in the host's secrets, never in the repository. Check each vendor's OTLP page for your region's exact values.

| Backend | `OTEL_EXPORTER_OTLP_ENDPOINT` | `OTEL_EXPORTER_OTLP_HEADERS` |
|---|---|---|
| Grafana Cloud | `https://otlp-gateway-<zone>.grafana.net/otlp` (stack > OpenTelemetry > Configure) | `Authorization=Basic <base64 of instanceID:token>` |
| Honeycomb | `https://api.honeycomb.io` (EU: `https://api.eu1.honeycomb.io`) | `x-honeycomb-team=<ingest key>` |
| SigNoz Cloud | `https://ingest.<region>.signoz.cloud:443` | `signoz-ingestion-key=<key>` |
| Jaeger, SigNoz or a collector you run | `http://<host>:4318` | none |

On Hugging Face Spaces, add both as Space secrets. Set `OTEL_SERVICE_NAME=resumeai-worker` on worker containers so the two are told apart.

## Sampling

Default: `parentbased_traceidratio` with ratio `1.0`, i.e. keep every trace and follow the caller's decision when a request arrives with a `traceparent`. ResumeAI's traffic is small, and one upload's trace is what you want when it fails. At higher volume lower the ratio, e.g. `OTEL_TRACES_SAMPLER_ARG=0.1`, or set any standard `OTEL_TRACES_SAMPLER`. Metrics are not sampled: counts and rates stay exact.

## Suggested alerts

PromQL as stored by Prometheus/Mimir; adapt thresholds to your traffic.

| Alert | Query | Fire when |
|---|---|---|
| 5xx rate | `sum(rate(http_server_request_duration_seconds_count{http_response_status_code=~"5.."}[5m])) / sum(rate(http_server_request_duration_seconds_count[5m]))` | > 2% for 10 min |
| Task failure rate | `sum(rate(resumeai_task_failures_total[15m])) / sum(rate(resumeai_task_duration_seconds_count[15m]))` | > 10% for 15 min |
| Stuck queue | `max(resumeai_task_queue_depth{status="queued"}) > 0 and sum(rate(resumeai_task_duration_seconds_count[15m])) == 0` | for 15 min (no worker is taking tasks) |
| AI provider errors | `sum by (provider) (rate(resumeai_ai_calls_total{outcome="error"}[10m])) / sum by (provider) (rate(resumeai_ai_calls_total[10m]))` | > 20% for 10 min |
| Verification unavailable | `sum by (source) (rate(resumeai_verification_sources_total{outcome!="ok"}[30m])) / sum by (source) (rate(resumeai_verification_sources_total[30m]))` | > 50% for 30 min |
| Browser errors | `sum(increase(resumeai_client_errors_total[1h]))` | above your normal level |
