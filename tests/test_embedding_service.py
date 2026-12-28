"""Embeddings: local FastEmbed by default, an OpenAI-compatible service when EMBEDDING_SERVICE_URL is set."""
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from app.services import embedding_service as es

URL = "http://embeddings.test/v1/embeddings"


class _Vec(list):
    def tolist(self):
        return list(self)


class _FakeModel:
    def __init__(self):
        self.calls = []

    def embed(self, texts):
        self.calls.append(list(texts))
        return [_Vec([float(i)] * es.DIMENSIONS) for i, _ in enumerate(texts)]


def _response(payload, status=200):
    return httpx.Response(status, json=payload, request=httpx.Request("POST", URL))


@pytest.fixture
def remote(monkeypatch):
    monkeypatch.setattr(es, "EMBEDDING_SERVICE_URL", URL)
    monkeypatch.setattr(es, "EMBEDDING_SERVICE_KEY", "")


def test_local_model_used_when_no_url(monkeypatch):
    monkeypatch.setattr(es, "EMBEDDING_SERVICE_URL", "")
    model = _FakeModel()
    with patch.object(es, "_get_model", return_value=model), patch.object(es._http, "post") as post:
        out = es.batch_generate_embeddings(["  python ", "", "go"])
    post.assert_not_called()
    assert model.calls == [["python", "go"]]
    assert out[0] == [0.0] * es.DIMENSIONS and out[1] == [0.0] * es.DIMENSIONS and out[2] == [1.0] * es.DIMENSIONS


def test_remote_service_used_and_model_never_loaded(remote, monkeypatch):
    monkeypatch.setattr(es, "EMBEDDING_SERVICE_KEY", "k-123")
    # Returned out of order: results follow "index", not position
    payload = {"data": [{"index": 1, "embedding": [2.0] * es.DIMENSIONS},
                        {"index": 0, "embedding": [1.0] * es.DIMENSIONS}]}
    with patch.object(es, "_get_model", side_effect=AssertionError("local model loaded")), \
         patch.object(es._http, "post", return_value=_response(payload)) as post:
        out = es.batch_generate_embeddings(["a", "b"])
    assert out == [[1.0] * es.DIMENSIONS, [2.0] * es.DIMENSIONS]
    args, kwargs = post.call_args
    assert args[0] == URL
    assert kwargs["json"] == {"input": ["a", "b"], "model": es.EMBEDDING_SERVICE_MODEL}
    assert kwargs["headers"] == {"Authorization": "Bearer k-123"}


def test_single_text_and_empty_text_remote(remote):
    payload = {"data": [{"index": 0, "embedding": [0.5] * es.DIMENSIONS}]}
    with patch.object(es._http, "post", return_value=_response(payload)) as post:
        assert es.generate_embedding(" hello ") == [0.5] * es.DIMENSIONS
        assert es.generate_embedding("   ") == [0.0] * es.DIMENSIONS
    assert post.call_count == 1  # empty text never leaves the process


@pytest.mark.parametrize("payload,status", [
    ({"error": "boom"}, 500),                                           # server error
    ({"data": [{"index": 0, "embedding": [1.0] * 768}]}, 200),          # another model's size
    ({"data": []}, 200),                                                # wrong count
    ({"nope": 1}, 200),                                                 # not the OpenAI shape
])
def test_remote_failures_raise_unavailable(remote, payload, status):
    with patch.object(es._http, "post", return_value=_response(payload, status)):
        with pytest.raises(es.EmbeddingUnavailable):
            es.generate_embedding("text")


@pytest.mark.parametrize("data", [
    [{"index": 0, "embedding": [1.0] * 384}, {"index": 0, "embedding": [2.0] * 384}],   # duplicate index
    [{"index": 0, "embedding": [1.0] * 384}, {"index": 2, "embedding": [2.0] * 384}],   # index 1 missing
    [{"index": 0, "embedding": [1.0] * 384}],                                           # one vector short
    [{"embedding": [1.0] * 384}, {"embedding": [2.0] * 384}],                           # no indexes
    [{"index": False, "embedding": [1.0] * 384}, {"index": True, "embedding": [2.0] * 384}],  # booleans
])
def test_remote_index_must_match_each_input_once(remote, data):
    with patch.object(es._http, "post", return_value=_response({"data": data})):
        with pytest.raises(es.EmbeddingUnavailable):
            es.batch_generate_embeddings(["a", "b"])


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", "true"])
def test_remote_non_numeric_values_are_refused(remote, bad):
    body = '{"data": [{"index": 0, "embedding": [%s%s]}]}' % ("0.1, " * 383, bad)
    resp = httpx.Response(200, content=body.encode(), headers={"content-type": "application/json"},
                          request=httpx.Request("POST", URL))
    with patch.object(es._http, "post", return_value=resp):
        with pytest.raises(es.EmbeddingUnavailable):
            es.generate_embedding("text")


async def test_partial_outage_falls_back_for_every_skill_not_just_the_failed_one():
    """One skill's embedding failing must not record that skill as missing while others score."""
    from app.services.skill_matching.pipeline import run_unified_skill_scoring
    parsed = {"skills": ["Python", "Go"], "experience": ["Backend developer: Python and Go services."]}

    failed = []

    def embed(text):
        if "using go in production" in text:  # only the "Go" skill phrase fails
            failed.append(text)
            raise es.EmbeddingUnavailable("timeout")
        return [0.1] * es.DIMENSIONS

    with patch("app.services.embedding_service.generate_embedding", side_effect=embed):
        result = await run_unified_skill_scoring(required_skills=["Python", "Go"], preferred_skills=[], parsed=parsed)
    assert failed
    # No partial scores: the application falls back to the keyword matcher for all skills
    assert result == {"skill_scores": [], "jd_match_score": None}


async def test_section_embedding_outage_abandons_the_run():
    from app.services.skill_matching.section_embedder import embed_sections
    with patch("app.services.embedding_service.generate_embedding", side_effect=es.EmbeddingUnavailable("down")):
        with pytest.raises(es.EmbeddingUnavailable):
            await embed_sections({"skills": "Python", "experience": "Built APIs"})


def test_remote_connection_error_raises_unavailable(remote):
    with patch.object(es._http, "post", side_effect=httpx.ConnectError("refused")):
        with pytest.raises(es.EmbeddingUnavailable):
            es.generate_embedding("text")


def test_missing_fastembed_without_url_is_unavailable(monkeypatch):
    monkeypatch.setattr(es, "EMBEDDING_SERVICE_URL", "")
    monkeypatch.setattr(es, "_embedding_model", None)
    monkeypatch.setitem(sys.modules, "fastembed", None)  # import fastembed -> ImportError
    with pytest.raises(es.EmbeddingUnavailable):
        es.generate_embedding("text")


async def test_job_create_is_503_when_embeddings_unavailable(client, sample_job_data, mock_db):
    with patch("app.services.embedding_service.generate_embedding",
               side_effect=es.EmbeddingUnavailable("down")):
        r = await client.post("/api/jobs", json=sample_job_data)
    assert r.status_code == 503
    assert await mock_db.jobs.count_documents({}) == 0


def test_api_imports_without_ml_packages():
    """The slim API image (ML=0) has no torch/transformers/fastembed/onnxruntime: app.main must still import."""
    blocked = ["torch", "transformers", "fastembed", "onnxruntime", "tokenizers", "safetensors",
               "huggingface_hub", "sympy"]
    code = ("import sys\n"
            f"for m in {blocked!r}: sys.modules[m] = None\n"
            "import app.main\n"
            "print('ok')\n")
    backend = Path(__file__).resolve().parents[1] / "backend"
    env = {**os.environ, "EMBEDDING_SERVICE_URL": URL}
    r = subprocess.run([sys.executable, "-c", code], cwd=backend, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and r.stdout.strip().endswith("ok"), r.stderr[-2000:]


async def test_model_loads_in_the_background_at_startup(monkeypatch):
    """The app's startup loads the local model, without waiting for it."""
    import threading
    from unittest.mock import AsyncMock
    from app import main

    monkeypatch.setattr(es, "EMBEDDING_SERVICE_URL", "")
    release, loaded = threading.Event(), threading.Event()

    def slow_load(texts):
        release.wait(10)
        loaded.set()
        return [[0.0] * es.DIMENSIONS]

    with patch.object(es, "_embed", side_effect=slow_load), \
         patch.object(main, "ping_database", AsyncMock(return_value=False)), \
         patch.object(main.telemetry, "setup"), patch.object(main.telemetry, "shutdown"), \
         patch.object(main.task_queue, "start"), patch.object(main.task_queue, "stop", AsyncMock()), \
         patch.object(main.retention, "start", return_value=None), patch.object(main, "client"), \
         patch.object(main.mcp_server.mcp, "_session_manager") as manager:
        manager.run.return_value.__aenter__ = AsyncMock()
        manager.run.return_value.__aexit__ = AsyncMock(return_value=False)
        async with main.lifespan(main.app):
            assert not loaded.is_set()  # serving while the model still loads
            release.set()
            assert loaded.wait(10)


def _warm_up_and_wait():
    import threading
    es.warm_up()
    for t in threading.enumerate():
        if t.name == "embedding-warm-up":
            t.join(10)


def test_warm_up_skipped_with_a_remote_service(remote):
    with patch.object(es, "_embed") as embed:
        _warm_up_and_wait()
    embed.assert_not_called()


def test_warm_up_failure_is_only_logged(monkeypatch, caplog):
    monkeypatch.setattr(es, "EMBEDDING_SERVICE_URL", "")
    with patch.object(es, "_get_model", side_effect=es.EmbeddingUnavailable("no model")):
        _warm_up_and_wait()
    assert "loads on first use" in caplog.text


def test_local_model_uses_one_thread_per_call(monkeypatch):
    """ONNX Runtime's default pool busy-waits on every core between short calls."""
    fastembed = pytest.importorskip("fastembed")
    monkeypatch.setattr(es, "_embedding_model", None)
    with patch.object(fastembed, "TextEmbedding") as model:
        es._get_model()
    assert model.call_args.kwargs["threads"] == 1
