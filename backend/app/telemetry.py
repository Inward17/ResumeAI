"""
OpenTelemetry for the backend: traces, metrics and (optionally) logs over OTLP.
Guide: docs/OBSERVABILITY.md.

Off unless OTEL_EXPORTER_OTLP_ENDPOINT (or OTEL_EXPORTER_OTLP_TRACES_ENDPOINT) is set,
or OTEL_ENABLED=true; OTEL_ENABLED=false or OTEL_SDK_DISABLED=true turn it off again.
While off, ``tracer`` and ``m`` are no-op objects, so call sites cost a function call.

Privacy (SECURITY.md): span and metric attributes carry ids, counts, statuses,
providers and error types only. Never names, emails, resume text, file names,
prompts, query strings or database statements.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import os
import re
import time
import traceback
from contextlib import contextmanager
from urllib.parse import urlsplit
from typing import Optional

from opentelemetry import metrics, propagate, trace
from opentelemetry.sdk.trace import SpanProcessor
from opentelemetry.trace import Status, StatusCode
from pymongo import monitoring

logger = logging.getLogger(__name__)

SERVICE_NAME = "resumeai-backend"
# Root liveness and the readiness probe run every few seconds; tracing them is noise
UNTRACED_PATHS = ("/", "/health")

# FastAPI's own request telemetry (FastAPI(telemetry=...)). It stays idle until setup() gives it
# providers. Its OTel log records are off: they carry validation errors with the submitted values.
FASTAPI_TELEMETRY = {"logs": False, "exclude": lambda scope: scope.get("path") in UNTRACED_PATHS}
QUEUE_DEPTH_SECONDS = 30

enabled = False
tracer: trace.Tracer = trace.NoOpTracer()


# Bucket bounds in seconds. Without them the SDK uses its millisecond defaults (0, 5, 10, 25, ...),
# which put every database command and most AI calls in the first bucket.
DB_BUCKETS = [0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10]
AI_BUCKETS = [0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120]
TASK_BUCKETS = [1, 2.5, 5, 10, 20, 30, 60, 120, 300, 600, 1200]


class _Metrics:
    """Every custom instrument. Request count/latency by route and status, and outgoing HTTP
    latency by host, come from the FastAPI and httpx instrumentations (http.server.request.duration,
    http.client.request.duration)."""

    def __init__(self, meter: metrics.Meter):
        self.task_duration = meter.create_histogram(
            "resumeai.task.duration", unit="s", description="Resume task run time, by outcome",
            explicit_bucket_boundaries_advisory=TASK_BUCKETS)
        self.task_failures = meter.create_counter(
            "resumeai.task.failures", description="Resume tasks that ended failed, by reason")
        self.ai_calls = meter.create_counter(
            "resumeai.ai.calls", description="AI provider calls, by provider and outcome")
        self.ai_duration = meter.create_histogram(
            "resumeai.ai.duration", unit="s", description="AI provider call time, by provider and outcome",
            explicit_bucket_boundaries_advisory=AI_BUCKETS)
        self.ai_tokens = meter.create_counter(
            "resumeai.ai.tokens", description="Tokens reported by the AI provider, by provider and type")
        self.verification = meter.create_counter(
            "resumeai.verification.sources", description="Verification source runs, by source and outcome")
        self.quota_rejections = meter.create_counter(
            "resumeai.quota.rejections", description="Requests refused by a daily workspace quota, by kind")
        self.rate_limited = meter.create_counter(
            "resumeai.rate_limit.hits", description="Requests refused by the per-minute rate limit, by bucket")
        self.integration_errors = meter.create_counter(
            "resumeai.integration.errors",
            description="Calendar, Slack and email provider failures, by provider and operation")
        self.client_errors = meter.create_counter(
            "resumeai.client_errors", description="Browser errors reported by the frontend, by kind")
        self.mcp_calls = meter.create_counter(
            "resumeai.mcp.tool_calls", description="MCP tool calls, by tool and outcome")
        self.db_duration = meter.create_histogram(
            "resumeai.db.operation.duration", unit="s",
            description="MongoDB command time, by command and outcome",
            explicit_bucket_boundaries_advisory=DB_BUCKETS)


m = _Metrics(metrics.NoOpMeter("resumeai"))

_providers: list = []
_log_handlers: list = []
_queue_depth: dict = {}
_poller: Optional[asyncio.Task] = None
_app = None


def is_configured() -> bool:
    flag = os.getenv("OTEL_ENABLED", "").strip().lower()
    if flag == "false" or os.getenv("OTEL_SDK_DISABLED", "").strip().lower() == "true":
        return False
    return flag == "true" or bool(os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
                                  or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"))


def _resource():
    from opentelemetry.sdk.resources import OTELResourceDetector, Resource

    defaults = {
        "service.name": SERVICE_NAME,
        "service.version": os.getenv("SERVICE_VERSION") or os.getenv("GIT_SHA") or "unknown",
        "deployment.environment": (os.getenv("DEPLOYMENT_ENVIRONMENT") or os.getenv("ENVIRONMENT")
                                   or os.getenv("APP_ENV") or "development"),
    }
    # OTEL_SERVICE_NAME / OTEL_RESOURCE_ATTRIBUTES win over these defaults
    from_env = OTELResourceDetector().detect().attributes
    return Resource.create({k: v for k, v in defaults.items() if k not in from_env})


def _exporter(signal: str) -> str:
    return os.getenv(f"OTEL_{signal}_EXPORTER", "none" if signal == "LOGS" else "otlp").strip().lower()


def _providers_from_env():
    """Tracer and meter providers from the standard OTEL_* variables (endpoint, headers, sampler...)."""
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import ConsoleMetricExporter, PeriodicExportingMetricReader
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
    from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

    resource = _resource()
    # Default: keep every trace (ResumeAI's traffic is small) and follow the caller's decision.
    # OTEL_TRACES_SAMPLER / OTEL_TRACES_SAMPLER_ARG override it (docs/OBSERVABILITY.md#sampling).
    sampler = None if os.getenv("OTEL_TRACES_SAMPLER") else ParentBased(
        TraceIdRatioBased(float(os.getenv("OTEL_TRACES_SAMPLER_ARG", "1.0"))))
    tp = TracerProvider(resource=resource, sampler=sampler)
    if _exporter("TRACES") == "otlp":
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        tp.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    elif _exporter("TRACES") == "console":
        tp.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))

    readers = []
    if _exporter("METRICS") == "otlp":
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        readers.append(PeriodicExportingMetricReader(OTLPMetricExporter()))
    elif _exporter("METRICS") == "console":
        readers.append(PeriodicExportingMetricReader(ConsoleMetricExporter()))
    mp = MeterProvider(resource=resource, metric_readers=readers)

    if _exporter("LOGS") == "otlp":
        # Off by default: log lines can quote candidate data (docs/OBSERVABILITY.md#logs)
        from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
        from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
        from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

        lp = LoggerProvider(resource=resource)
        lp.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
        handler = LoggingHandler(level=logging.INFO, logger_provider=lp)
        logging.getLogger().addHandler(handler)
        _log_handlers.append((logging.getLogger(), handler, None))
        _providers.append(lp)
    return tp, mp


_TOKEN_PATH = re.compile(r"/(schedule|join|invites)/[^/?#]+")


def _redact_path(path: str) -> str:
    return _TOKEN_PATH.sub(lambda mt: f"/{mt.group(1)}/:token", path.split("?")[0].split("#")[0])


def _redact_urls(span, *_):
    """Outgoing calls keep only scheme and host: their paths and queries hold GitHub
    usernames, profile handles, search terms and (Slack webhooks) secrets. Incoming
    requests lose their query string (OAuth codes) and the scheduling / invite link tokens.
    """
    if span.is_recording():
        attrs = span.attributes or {}
        client = span.kind == trace.SpanKind.CLIENT
        for key in ("url.full", "http.url"):
            value = attrs.get(key)
            if isinstance(value, str):
                parts = urlsplit(value)
                host = parts.netloc.rsplit("@", 1)[-1]
                span.set_attribute(key, f"{parts.scheme}://{host}" + ("" if client else _redact_path(parts.path)))
        for key in ("http.target", "url.path"):
            value = attrs.get(key)
            if isinstance(value, str):
                span.set_attribute(key, "" if client else _redact_path(value))
        if "url.query" in attrs:
            span.set_attribute("url.query", "")


class _RedactUrls(SpanProcessor):
    """Redacts every span as it starts, before anything is exported (client spans: httpx)."""

    def on_start(self, span, parent_context=None):
        _redact_urls(span)


class _TraceIds(logging.Filter):
    """Adds trace_id / span_id to stdout log lines, to jump from a log line to its trace."""

    def filter(self, record):
        ctx = trace.get_current_span().get_span_context()
        record.trace_id = format(ctx.trace_id, "032x") if ctx.is_valid else "-"
        record.span_id = format(ctx.span_id, "016x") if ctx.is_valid else "-"
        return True


def _correlate_logs():
    for handler in logging.getLogger().handlers:
        if any(handler is h for _, h, _ in _log_handlers):
            continue
        old = handler.formatter
        fmt = getattr(old, "_fmt", None) or logging.BASIC_FORMAT
        handler.addFilter(_TRACE_FILTER)
        handler.setFormatter(logging.Formatter(fmt + " trace_id=%(trace_id)s span_id=%(span_id)s"))
        _log_handlers.append((None, handler, old))


_TRACE_FILTER = _TraceIds()


def setup(app=None, *, tracer_provider=None, meter_provider=None, poll_queue: bool = True) -> bool:
    """Turn telemetry on for this process (FastAPI lifespan, app.worker). True when on.

    Tests pass in-memory providers; otherwise they come from the environment, and
    nothing happens unless telemetry is configured.
    """
    global enabled, tracer, m, _poller, _app
    if enabled:
        return True
    if tracer_provider is None:
        if not is_configured():
            return False
        tracer_provider, meter_provider = _providers_from_env()
        trace.set_tracer_provider(tracer_provider)
        metrics.set_meter_provider(meter_provider)
    _providers.extend([tracer_provider, meter_provider])
    tracer_provider.add_span_processor(_RedactUrls())

    tracer = tracer_provider.get_tracer("resumeai")
    meter = meter_provider.get_meter("resumeai")
    m = _Metrics(meter)
    meter.create_observable_gauge(
        "resumeai.task.queue_depth", callbacks=[_observe_queue_depth],
        description="Unfinished resume tasks in the shared queue, by status (same value from every process)")

    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    HTTPXClientInstrumentor().instrument(tracer_provider=tracer_provider, meter_provider=meter_provider)
    if app is not None:
        # FastAPI (0.162+) traces requests itself (FASTAPI_TELEMETRY in app.main), using these
        # providers; it reads this config on every request, so no middleware is added
        app._telemetry.update(tracer_provider=tracer_provider, meter_provider=meter_provider)
        _app = app
    _correlate_logs()
    if poll_queue:
        try:
            _poller = asyncio.get_running_loop().create_task(_poll_queue_depth())
        except RuntimeError:  # no event loop (scripts): no gauge
            pass
    enabled = True
    logger.info("OpenTelemetry on")
    return True


def shutdown():
    """Flush what is buffered and turn telemetry off (end of lifespan / worker)."""
    global enabled, tracer, m, _poller, _app
    if _poller is not None:
        _poller.cancel()
        _poller = None
    if enabled:
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
        HTTPXClientInstrumentor().uninstrument()
        if _app is not None:
            _app._telemetry.update(tracer_provider=None, meter_provider=None)
            _app = None
    for owner, handler, old_formatter in _log_handlers:
        if owner is not None:
            owner.removeHandler(handler)
        else:
            handler.removeFilter(_TRACE_FILTER)
            handler.setFormatter(old_formatter)
    _log_handlers.clear()
    for provider in _providers:
        try:
            provider.shutdown()
        except Exception:  # a failed final export must not block shutdown
            logger.warning("Telemetry flush failed", exc_info=True)
    _providers.clear()
    _queue_depth.clear()
    enabled = False
    tracer = trace.NoOpTracer()
    m = _Metrics(metrics.NoOpMeter("resumeai"))


# ── Spans ────────────────────────────────────────────────────────────────

@contextmanager
def span(name: str, context=None, **attributes):
    """A child span; an exception escaping it marks it ERROR (see ``record_error``)."""
    with tracer.start_as_current_span(name, context=context, attributes=attributes or None,
                                      record_exception=False, set_status_on_exception=False) as current:
        try:
            yield current
        except Exception as exc:
            record_error(current, exc)
            raise


def record_error(current, exc: BaseException):
    """Exception type and stack frames on the span, never the message: library errors quote
    URLs, handles and candidate data in their messages. The log line keeps the full detail."""
    current.add_event("exception", {
        "exception.type": type(exc).__name__,
        # File, line and function per frame; no source lines (they can quote string literals)
        "exception.stacktrace": "".join(f'  File "{f.filename}", line {f.lineno}, in {f.name}\n'
                                        for f in traceback.extract_tb(exc.__traceback__))[-4000:],
    })
    mark_error(current, type(exc).__name__)


def traced(name: str):
    """Decorator: run an async function inside a span."""
    def decorator(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            with span(name):
                return await fn(*args, **kwargs)
        return wrapper
    return decorator


def mark_error(current, error_type: str):
    current.set_attribute("error.type", error_type)
    current.set_status(Status(StatusCode.ERROR, error_type))


def trace_carrier() -> dict:
    """W3C trace context of the current span, to store with queued work ({} when there is none)."""
    if not trace.get_current_span().get_span_context().is_valid:
        return {}
    carrier: dict = {}
    propagate.inject(carrier)
    return {k: v for k, v in carrier.items() if k in ("traceparent", "tracestate")}


def task_span(task: dict):
    """Span for one queued resume task, continuing the trace of the upload that queued it."""
    parent = propagate.extract(task.get("trace_context") or {})
    return span("resume_task.process", context=parent, **{
        "resumeai.task.id": task.get("task_id"),
        "resumeai.job.id": task.get("job_id"),
        "resumeai.task.attempt": task.get("attempts", 0),
    })


def task_finished(current, outcome: str, seconds: float, error_type: str = None):
    """Record a task's end: duration by outcome, failures by reason, ERROR status on the span."""
    m.task_duration.record(seconds, {"outcome": outcome})
    current.set_attribute("resumeai.task.outcome", outcome)
    if outcome in ("failed", "verification_failed", "crashed"):
        m.task_failures.add(1, {"reason": outcome, **({"error.type": error_type} if error_type else {})})
        if outcome != "crashed":  # a crash already recorded its exception
            mark_error(current, outcome)


def ai_call(provider: str, model: str = None):
    """Decorator for one AI provider call: span, count, latency. Raising or returning None is an error."""
    def decorator(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            started, outcome = time.perf_counter(), "error"
            attrs = {"gen_ai.system": provider, **({"gen_ai.request.model": model} if model else {})}
            with span(f"ai.{provider}", **attrs) as current:
                try:
                    result = await fn(*args, **kwargs)
                    if result is None:
                        mark_error(current, "no_result")
                    else:
                        outcome = "ok"
                    return result
                except asyncio.CancelledError:
                    outcome = "cancelled"
                    raise
                finally:
                    labels = {"provider": provider, "outcome": outcome}
                    m.ai_calls.add(1, labels)
                    m.ai_duration.record(time.perf_counter() - started, labels)
        return wrapper
    return decorator


def ai_usage(provider: str, usage) -> None:
    """Token counts from an OpenAI-style ``usage`` object (Groq) or Gemini's ``usageMetadata``,
    on the current span and as a metric."""
    if not isinstance(usage, dict):
        return
    current = trace.get_current_span()
    for key, kind in (("prompt_tokens", "input"), ("completion_tokens", "output"),
                      ("promptTokenCount", "input"), ("candidatesTokenCount", "output")):
        value = usage.get(key)
        if isinstance(value, int):
            current.set_attribute(f"gen_ai.usage.{kind}_tokens", value)
            m.ai_tokens.add(value, {"provider": provider, "type": kind})


def _source_outcome(result) -> str:
    if isinstance(result, dict):
        failed = result.get("status") == "failed" or result.get("success") is False or "error" in result
    else:  # GitHubVerificationResult: success False, sourceStatus set when GitHub couldn't be reached
        failed = getattr(result, "success", None) is False or bool(getattr(result, "sourceStatus", None))
    return "failed" if failed else "ok"


async def verification_source(source: str, coro):
    """Run one verification source (GitHub, LinkedIn, web search...) in a span and count its outcome."""
    with span(f"verify.{source}", **{"resumeai.verification.source": source}) as current:
        outcome = "error"
        try:
            result = await coro
            outcome = _source_outcome(result)
            if outcome != "ok":
                mark_error(current, outcome)
            return result
        finally:
            current.set_attribute("resumeai.verification.outcome", outcome)
            m.verification.add(1, {"source": source, "outcome": outcome})


# ── Task queue depth ─────────────────────────────────────────────────────

def _observe_queue_depth(_options):
    return [metrics.Observation(n, {"status": status}) for status, n in _queue_depth.items()]


async def _poll_queue_depth():
    """Count unfinished tasks every QUEUE_DEPTH_SECONDS (one indexed aggregate) for the gauge."""
    from app.database import db
    from app.services.task_queue import IN_PROGRESS_STATUSES

    statuses = ["queued", *IN_PROGRESS_STATUSES]
    while True:
        try:
            counts = dict.fromkeys(statuses, 0)
            async for row in db.tasks.aggregate([
                {"$match": {"status": {"$in": statuses}}},
                {"$group": {"_id": "$status", "n": {"$sum": 1}}},
            ]):
                counts[row["_id"]] = row["n"]
            _queue_depth.update(counts)
        except Exception as exc:  # database briefly away: keep the last values
            logger.debug("Queue depth poll failed: %s", type(exc).__name__)
        await asyncio.sleep(QUEUE_DEPTH_SECONDS)


# ── MongoDB ──────────────────────────────────────────────────────────────

class MongoListener(monitoring.CommandListener):
    """pymongo command listener (Motor runs pymongo underneath and copies the caller's context).

    Always records command time while telemetry is on; adds a span only inside a sampled
    trace, so background polling doesn't create a root trace every two seconds. Command
    bodies (which hold candidate data) are never recorded.
    """

    def __init__(self):
        self._spans: dict = {}

    def started(self, event):
        if not enabled or not trace.get_current_span().is_recording():
            return
        collection = event.command.get(event.command_name)
        attrs = {"db.system": "mongodb", "db.operation.name": event.command_name,
                 "db.namespace": event.database_name}
        if isinstance(collection, str):
            attrs["db.collection.name"] = collection
        self._spans[(event.connection_id, event.request_id)] = tracer.start_span(
            f"mongodb.{event.command_name}", kind=trace.SpanKind.CLIENT, attributes=attrs)

    def _finish(self, event, outcome: str):
        if not enabled:
            return
        m.db_duration.record(event.duration_micros / 1e6, {"db.operation.name": event.command_name,
                                                         "outcome": outcome})
        current = self._spans.pop((event.connection_id, event.request_id), None)
        if current is not None:
            if outcome != "ok":
                mark_error(current, outcome)
            current.end()

    def succeeded(self, event):
        self._finish(event, "ok")

    def failed(self, event):
        self._finish(event, "error")


mongo_listener = MongoListener()
