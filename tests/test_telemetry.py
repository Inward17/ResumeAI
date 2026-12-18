"""
OpenTelemetry (app/telemetry.py) and browser error reports (POST /api/client-errors).
In-memory exporters only: nothing leaves the process.
"""
import asyncio
import io
import logging
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from app import telemetry
from tests.conftest import create_owned_job

# Values that must never reach a span, event or metric
PII = ["Jane Doe", "jane.doe@example.com", "secret-token-123", "+15551234567", "resume text body"]
FORBIDDEN_KEYS = {"db.statement", "db.query.text", "http.request.body", "candidate.name", "candidate.email",
                  "user.email", "enduser.id", "file.name", "gen_ai.prompt", "gen_ai.completion"}


@pytest.fixture()
def otel(monkeypatch):
    """Telemetry on, with in-memory span exporter and metric reader."""
    exporter, reader = InMemorySpanExporter(), InMemoryMetricReader()
    tp = TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(exporter))
    mp = MeterProvider(metric_readers=[reader])

    def on(app=None):
        assert telemetry.setup(app, tracer_provider=tp, meter_provider=mp, poll_queue=False)

    ns = SimpleNamespace(on=on, exporter=exporter, reader=reader, tracer=tp.get_tracer("test"))
    yield ns
    telemetry.shutdown()


def spans(otel, name=None):
    return [s for s in otel.exporter.get_finished_spans() if name is None or s.name == name]


def points(otel, name):
    data = otel.reader.get_metrics_data()
    out = []
    for rm in (data.resource_metrics if data else []):
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                if metric.name == name:
                    out.extend(metric.data.data_points)
    return out


def total(otel, name, **attrs):
    return sum(p.value for p in points(otel, name) if all(p.attributes.get(k) == v for k, v in attrs.items()))


def assert_no_pii(otel):
    for s in otel.exporter.get_finished_spans():
        items = list(s.attributes.items()) + [kv for e in s.events for kv in e.attributes.items()]
        for key, value in items:
            assert key not in FORBIDDEN_KEYS, (s.name, key)
            for bad in PII:
                assert bad not in str(value), (s.name, key, value)


# ── Off by default ───────────────────────────────────────────────────────
class TestDisabled:
    def test_not_configured_means_off(self, monkeypatch):
        for var in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_ENABLED"):
            monkeypatch.delenv(var, raising=False)
        assert telemetry.setup(FastAPI()) is False
        assert telemetry.enabled is False
        assert isinstance(telemetry.tracer, trace.NoOpTracer)
        assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)  # no global SDK provider

    def test_env_switches(self, monkeypatch):
        for var in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_ENABLED",
                    "OTEL_SDK_DISABLED"):
            monkeypatch.delenv(var, raising=False)
        assert not telemetry.is_configured()
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
        assert telemetry.is_configured()
        monkeypatch.setenv("OTEL_ENABLED", "false")
        assert not telemetry.is_configured()
        monkeypatch.setenv("OTEL_ENABLED", "true")
        monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
        assert not telemetry.is_configured()

    async def test_helpers_are_no_ops_when_off(self):
        @telemetry.ai_call("groq")
        async def call():
            return "x"

        with telemetry.span("anything") as s:
            assert not s.is_recording()
        assert await call() == "x"
        assert telemetry.trace_carrier() == {}

    def test_resource_defaults_and_env_override(self, monkeypatch):
        monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)
        monkeypatch.delenv("OTEL_RESOURCE_ATTRIBUTES", raising=False)
        monkeypatch.setenv("GIT_SHA", "abc123")
        attrs = telemetry._resource().attributes
        assert attrs["service.name"] == "resumeai-backend" and attrs["service.version"] == "abc123"
        monkeypatch.setenv("OTEL_SERVICE_NAME", "resumeai-worker")
        monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "deployment.environment=staging")
        attrs = telemetry._resource().attributes
        assert attrs["service.name"] == "resumeai-worker" and attrs["deployment.environment"] == "staging"


# ── HTTP server spans ────────────────────────────────────────────────────
class TestRequests:
    async def test_request_span_has_route_and_metric(self, otel, anon_client):
        from app.main import app
        otel.on(app)
        resp = await anon_client.post("/api/client-errors", json={"kind": "error", "message": "boom"})
        assert resp.status_code == 204
        [server] = [s for s in spans(otel) if s.kind == trace.SpanKind.SERVER]
        assert server.attributes["http.route"] == "/api/client-errors"
        [point] = points(otel, "http.server.request.duration")
        assert point.count == 1 and point.attributes["http.route"] == "/api/client-errors"
        assert point.attributes["http.response.status_code"] == 204

    async def test_root_and_health_not_traced(self, otel, anon_client):
        from app.main import app
        otel.on(app)
        await anon_client.get("/")
        await anon_client.get("/health")
        assert not [s for s in spans(otel) if s.kind == trace.SpanKind.SERVER]

    async def test_tokens_and_query_strings_redacted(self, otel, anon_client):
        from app.main import app
        otel.on(app)
        await anon_client.get("/api/public/schedule/secret-token-123?email=jane.doe@example.com")
        [server] = [s for s in spans(otel) if s.kind == trace.SpanKind.SERVER]
        assert "secret-token-123" not in str(dict(server.attributes))
        assert_no_pii(otel)

    async def test_error_report_cannot_add_log_lines(self, anon_client, caplog):
        import logging
        with caplog.at_level(logging.WARNING, logger="app.routes.client_error_routes"):
            resp = await anon_client.post("/api/client-errors", json={
                "kind": "error", "message": "boom\r\nCRITICAL forged line\u2028more", "path": "/x\ny"})
        assert resp.status_code == 204
        [record] = [r for r in caplog.records if r.name == "app.routes.client_error_routes"]
        assert not any(c in record.getMessage() for c in "\r\n\u2028")
        assert "boom CRITICAL forged line more" in record.getMessage()

    def test_outgoing_url_keeps_host_only(self, otel):
        otel.on()
        with telemetry.tracer.start_as_current_span("GET", kind=trace.SpanKind.CLIENT, attributes={
                "url.full": "https://hooks.slack.com/services/T0/B0/secret-token-123?q=Jane Doe"}):
            pass
        [s] = spans(otel, "GET")
        assert s.attributes["url.full"] == "https://hooks.slack.com"

    async def test_server_error_marks_span(self, otel):
        from httpx import ASGITransport, AsyncClient
        app = FastAPI()

        @app.get("/boom")
        async def boom():
            raise RuntimeError("Jane Doe")

        otel.on(app)
        async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                               base_url="http://test") as ac:
            assert (await ac.get("/boom")).status_code == 500
        [server] = [s for s in spans(otel) if s.kind == trace.SpanKind.SERVER]
        assert server.status.status_code == StatusCode.ERROR


# ── Resume tasks ─────────────────────────────────────────────────────────
async def _run_task(mock_db, handler, **task_fields):
    from app.services import task_queue as tq
    queue = tq.TaskQueue()
    task = {"task_id": "t1", "job_id": "job-1", "status": "processing", "attempts": 1,
            "worker_id": queue.worker_id, **task_fields}
    await mock_db.tasks.insert_one(dict(task))
    queue._handler, queue._slots = handler, asyncio.Semaphore(0)
    await queue._run(task)


class TestTasks:
    async def test_task_span_stages_and_metrics(self, otel, mock_db):
        otel.on()

        async def handler(task):
            with telemetry.span("resume.parse"):
                pass
            await telemetry.verification_source("github", asyncio.sleep(0, {"score": 80}))
            await telemetry.verification_source("linkedin", asyncio.sleep(0, {"status": "failed", "error": "x"}))
            await mock_db.tasks.update_one({"task_id": task["task_id"]}, {"$set": {"status": "done"}})

        await _run_task(mock_db, handler, original_filename="Jane Doe.pdf")
        [root] = spans(otel, "resume_task.process")
        assert root.attributes["resumeai.task.id"] == "t1"
        assert root.attributes["resumeai.task.outcome"] == "done"
        child_names = {s.name for s in spans(otel) if s.parent and s.parent.span_id == root.context.span_id}
        assert {"resume.parse", "verify.github", "verify.linkedin"} <= child_names
        assert spans(otel, "verify.linkedin")[0].status.status_code == StatusCode.ERROR
        assert [p for p in points(otel, "resumeai.task.duration") if p.attributes["outcome"] == "done"]
        assert total(otel, "resumeai.verification.sources", source="github", outcome="ok") == 1
        assert total(otel, "resumeai.verification.sources", source="linkedin", outcome="failed") == 1
        assert_no_pii(otel)

    async def test_crash_recorded_without_message(self, otel, mock_db):
        otel.on()

        async def handler(task):
            raise ValueError("Jane Doe jane.doe@example.com")

        await _run_task(mock_db, handler)
        [root] = spans(otel, "resume_task.process")
        assert root.status.status_code == StatusCode.ERROR
        [event] = [e for e in root.events if e.name == "exception"]
        assert event.attributes["exception.type"] == "ValueError"
        assert total(otel, "resumeai.task.failures", reason="crashed") == 1
        assert (await mock_db.tasks.find_one({"task_id": "t1"}))["status"] == "failed"
        assert_no_pii(otel)

    async def test_failed_status_counts_as_failure(self, otel, mock_db):
        otel.on()

        async def handler(task):
            await mock_db.tasks.update_one({"task_id": task["task_id"]}, {"$set": {"status": "failed"}})

        await _run_task(mock_db, handler)
        assert total(otel, "resumeai.task.failures", reason="failed") == 1
        assert spans(otel, "resume_task.process")[0].status.status_code == StatusCode.ERROR

    async def test_trace_continues_from_upload(self, otel, mock_db):
        otel.on()
        with otel.tracer.start_as_current_span("upload") as upload:
            carrier = telemetry.trace_carrier()
        assert set(carrier) == {"traceparent"}

        async def handler(task):
            pass

        await _run_task(mock_db, handler, trace_context=carrier)
        [root] = spans(otel, "resume_task.process")
        assert root.context.trace_id == upload.get_span_context().trace_id
        assert root.parent.span_id == upload.get_span_context().span_id

    async def test_upload_stores_trace_context(self, otel, client, mock_db):
        from app.main import app
        otel.on(app)
        job_id = await create_owned_job(mock_db)
        resp = await client.post(f"/api/v1/jobs/{job_id}/upload",
                                 files=[("files", ("Jane Doe.pdf", b"%PDF-1.4 resume", "application/pdf"))])
        assert resp.status_code == 200
        task = await mock_db.tasks.find_one({})
        [server] = [s for s in spans(otel) if s.kind == trace.SpanKind.SERVER]
        assert task["trace_context"]["traceparent"].split("-")[1] == format(server.context.trace_id, "032x")
        assert_no_pii(otel)

    async def test_upload_without_telemetry_stores_nothing(self, client, mock_db):
        job_id = await create_owned_job(mock_db)
        await client.post(f"/api/v1/jobs/{job_id}/upload",
                          files=[("files", ("r.pdf", b"%PDF-1.4 resume", "application/pdf"))])
        assert (await mock_db.tasks.find_one({}))["trace_context"] == {}


# ── AI calls, limits, MongoDB, logs ──────────────────────────────────────
class TestSignals:
    async def test_ai_call_metrics_and_tokens(self, otel):
        otel.on()

        @telemetry.ai_call("groq", "model-x")
        async def ok(prompt):
            telemetry.ai_usage("groq", {"prompt_tokens": 12, "completion_tokens": 5})
            return "answer"

        @telemetry.ai_call("gemini")
        async def down(prompt):
            return None

        @telemetry.ai_call("groq")
        async def broken(prompt):
            raise RuntimeError("Jane Doe")

        await ok("Jane Doe resume text body")
        await down("x")
        with pytest.raises(RuntimeError):
            await broken("x")
        assert total(otel, "resumeai.ai.calls", provider="groq", outcome="ok") == 1
        assert total(otel, "resumeai.ai.calls", provider="gemini", outcome="error") == 1
        assert total(otel, "resumeai.ai.calls", provider="groq", outcome="error") == 1
        assert total(otel, "resumeai.ai.tokens", provider="groq", type="input") == 12
        span = spans(otel, "ai.groq")[0]
        assert span.attributes["gen_ai.request.model"] == "model-x"
        assert span.attributes["gen_ai.usage.output_tokens"] == 5
        assert_no_pii(otel)

    async def test_quota_and_rate_limit_rejections_counted(self, otel, mock_db, monkeypatch):
        from app.services.quota import rate_limit, use_quota
        otel.on()
        monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "1")
        monkeypatch.setenv("QUOTA_AI_CALLS_PER_DAY", "0")
        await rate_limit("u", "upload")
        with pytest.raises(HTTPException):
            await rate_limit("u", "upload")
        with pytest.raises(HTTPException):
            await use_quota("org1", "ai_call", user=SimpleNamespace(org_id=None, email_verified=True))
        assert total(otel, "resumeai.rate_limit.hits", bucket="upload") == 1
        assert total(otel, "resumeai.quota.rejections", kind="ai_call") == 1

    def test_mongo_listener_span_without_statement(self, otel):
        otel.on()
        listener = telemetry.mongo_listener
        cmd = {"find": "candidates", "filter": {"email": "jane.doe@example.com"}}
        start = SimpleNamespace(command=cmd, command_name="find", database_name="db", connection_id=("h", 1),
                                request_id=7)
        with otel.tracer.start_as_current_span("parent"):
            listener.started(start)
        listener.succeeded(SimpleNamespace(**vars(start), duration_micros=1500))
        # No parent span (background polling): timing only, no root span
        listener.started(SimpleNamespace(**{**vars(start), "request_id": 8}))
        listener.failed(SimpleNamespace(**{**vars(start), "request_id": 8}, duration_micros=10))
        [s] = spans(otel, "mongodb.find")
        assert s.attributes["db.collection.name"] == "candidates"
        assert len(points(otel, "resumeai.db.operation.duration")) == 2
        # Second-based buckets, not the SDK's millisecond defaults (0, 5, 10, ...)
        assert points(otel, "resumeai.db.operation.duration")[0].explicit_bounds[0] == 0.001
        assert_no_pii(otel)

    def test_logs_get_trace_ids(self, otel):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(message)s"))
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            otel.on()
            with otel.tracer.start_as_current_span("x") as s:
                logging.getLogger("t").warning("hello")
            telemetry.shutdown()
            logging.getLogger("t").warning("after")
        finally:
            root.removeHandler(handler)
        first, second = stream.getvalue().splitlines()[:2]
        assert first == f"hello trace_id={format(s.get_span_context().trace_id, '032x')} " \
                        f"span_id={format(s.get_span_context().span_id, '016x')}"
        assert second == "after"  # formatter restored


# ── POST /api/client-errors ──────────────────────────────────────────────
class TestClientErrors:
    async def test_report_scrubbed_logged_and_counted(self, otel, anon_client, caplog):
        from app.main import app
        otel.on(app)
        with caplog.at_level(logging.WARNING, logger="app.routes.client_error_routes"):
            resp = await anon_client.post("/api/client-errors", json={
                "kind": "react", "error_type": "TypeError",
                "message": "x of jane.doe@example.com at https://a.b/c?token=secret-token-123",
                "stack": "at f (app.js?v=secret-token-123:1:2)",
                "path": "/schedule/secret-token-123",
            })
        assert resp.status_code == 204
        assert total(otel, "resumeai.client_errors", kind="react") == 1
        log = caplog.text
        assert "jane.doe@example.com" not in log and "secret-token-123" not in log
        assert "[email]" in log and "/schedule/:token" in log
        assert [e for s in spans(otel) for e in s.events if e.name == "client_error"]
        assert_no_pii(otel)

    async def test_works_with_telemetry_off(self, anon_client):
        resp = await anon_client.post("/api/client-errors", json={"kind": "error", "message": "boom"})
        assert resp.status_code == 204

    @pytest.mark.parametrize("body", [
        {"kind": "other", "message": "x"},
        {"kind": "error"},
        {"kind": "error", "message": "x" * 1001},
    ])
    async def test_invalid_reports_rejected(self, anon_client, body):
        assert (await anon_client.post("/api/client-errors", json=body)).status_code == 422

    async def test_body_size_capped(self, anon_client):
        resp = await anon_client.post("/api/client-errors", content=b"{" + b" " * 20000 + b"}",
                                      headers={"Content-Type": "application/json"})
        assert resp.status_code == 413

    async def test_rate_limited_per_ip(self, anon_client, monkeypatch):
        monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "2")
        body = {"kind": "error", "message": "boom"}
        assert (await anon_client.post("/api/client-errors", json=body)).status_code == 204
        assert (await anon_client.post("/api/client-errors", json=body)).status_code == 204
        assert (await anon_client.post("/api/client-errors", json=body)).status_code == 429

    def test_scrub(self):
        from app.routes.client_error_routes import scrub
        assert scrub("see /join/abc123/x?y=1 or a.b@c.io, 5551234567") == "see /join/:token/x or [email], [number]"
