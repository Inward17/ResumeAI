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
    with patch.object(es, "_get_model", return_value=model), patch("httpx.post") as post:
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
         patch("httpx.post", return_value=_response(payload)) as post:
        out = es.batch_generate_embeddings(["a", "b"])
    assert out == [[1.0] * es.DIMENSIONS, [2.0] * es.DIMENSIONS]
    args, kwargs = post.call_args
    assert args[0] == URL
    assert kwargs["json"] == {"input": ["a", "b"], "model": es.EMBEDDING_SERVICE_MODEL}
    assert kwargs["headers"] == {"Authorization": "Bearer k-123"}


def test_single_text_and_empty_text_remote(remote):
    payload = {"data": [{"index": 0, "embedding": [0.5] * es.DIMENSIONS}]}
    with patch("httpx.post", return_value=_response(payload)) as post:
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
    with patch("httpx.post", return_value=_response(payload, status)):
        with pytest.raises(es.EmbeddingUnavailable):
            es.generate_embedding("text")


def test_remote_connection_error_raises_unavailable(remote):
    with patch("httpx.post", side_effect=httpx.ConnectError("refused")):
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
