"""BGE-large and CodeBERT through the embedding service, and the limits on the copied-code check."""
import asyncio
import re
from pathlib import Path

import httpx
import numpy as np
import pytest

from app.services import embedding_service as es
from app.services.github_services_v2 import config
from app.services.github_services_v2.analysis import code_similarity as cs
from app.services.github_services_v2.matching import project_matcher as pm

SIZES = {config.BGE_MODEL: 1024, config.CODEBERT_MODEL: 768, es.EMBEDDING_MODEL: 384}


@pytest.fixture
def service(monkeypatch):
    """A model service that records each request and answers with the requested model's vector size."""
    sent = []

    def post(url, json, headers, timeout):
        sent.append(json)
        data = [{"index": i, "embedding": [float(len(t))] + [0.0] * (SIZES[json["model"]] - 1)}
                for i, t in enumerate(json["input"])]
        return httpx.Response(200, json={"data": data}, request=httpx.Request("POST", url))

    monkeypatch.setattr(es, "EMBEDDING_SERVICE_URL", "http://models.test/v1/embeddings")
    monkeypatch.setattr(es, "github_models_remote", lambda: True)
    monkeypatch.setattr(es._http, "post", post)
    return sent


@pytest.fixture
def cache(monkeypatch, tmp_path):
    monkeypatch.setattr(cs, "EMBEDDING_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(cs, "_embedding_cache", cs._EmbeddingCache())


def test_remote_only_without_the_ml_packages(monkeypatch):
    for url, installed, expected in (("", False, False), ("http://m", False, True), ("http://m", True, False)):
        monkeypatch.setattr(es, "EMBEDDING_SERVICE_URL", url)
        monkeypatch.setattr(es.importlib.util, "find_spec", lambda name: object() if installed else None)
        assert es.github_models_remote() is expected


def test_requests_are_split_and_keep_their_order(service):
    out = es.remote_embed(["x" * n for n in range(1, 41)], config.BGE_MODEL, 1024)
    assert [len(r["input"]) for r in service] == [16, 16, 8]
    assert [v[0] for v in out] == [float(n) for n in range(1, 41)]


def test_another_models_vector_size_is_refused(service):
    with pytest.raises(es.EmbeddingUnavailable, match="1024"):
        es.remote_embed(["a"], es.EMBEDDING_MODEL, 1024)


async def test_bge_batches_are_small_for_long_texts(service):
    out = await pm._embed_texts_bge(["r" * 9000] * 10)
    assert out.shape == (10, 1024) and [len(r["input"]) for r in service] == [4, 4, 2]
    assert {r["model"] for r in service} == {config.BGE_MODEL}
    service.clear()
    await pm._embed_texts_bge(["short repo line"] * 40)
    assert [len(r["input"]) for r in service] == [16, 16, 8]
    service.clear()  # one long text doesn't join a batch of short ones it would slow down
    out = await pm._embed_texts_bge(["s"] * 10 + ["r" * 9000])
    assert [len(r["input"]) for r in service] == [10, 1] and len(out) == 11
    assert (await pm._embed_texts_bge([])).shape == (0, 1024)


async def test_finished_batches_survive_a_failure(service, cache, monkeypatch):
    chunks = [f"chunk {i} " * 40 for i in range(20)]
    real, calls = es.remote_embed, []

    def third_call_fails(texts, model, dimensions):
        calls.append(len(texts))
        if len(calls) == 3:
            raise es.EmbeddingUnavailable("down")
        return real(texts, model, dimensions)

    monkeypatch.setattr(es, "remote_embed", third_call_fails)
    with pytest.raises(es.EmbeddingUnavailable):
        await cs._embed_chunks(chunks)
    assert calls == [8, 8, 4]
    out = await cs._embed_chunks(chunks)
    assert calls == [8, 8, 4, 4] and out.shape == (20, 768)  # only the missing batch again
    assert {r["model"] for r in service} == {config.CODEBERT_MODEL}


def _blocks(n, prefix="src", size=4000):
    return [(f"{prefix}/f{i}.py", f"FILE_PATH: {prefix}/f{i}.py\n" + f"value_{i} = {i}\n" * (size // 14)) for i in range(n)]


def test_large_repository_is_sampled_the_same_way_for_a_copy():
    small, paths = cs._code_chunks(_blocks(3))
    assert small == cs._chunk_code("\n\n".join(b for _, b in _blocks(3))) and len(paths) == 3
    chunks, sampled = cs._code_chunks(_blocks(40))
    assert len(chunks) == config.MAX_CODE_CHUNKS_PER_REPO and 5 <= len(sampled) < 40
    # The same project with more files around it: the candidate's files are still the ones compared
    bigger = _blocks(40) + _blocks(200, prefix="other")
    assert set(cs._code_chunks(bigger, first=sampled)[0]) == set(chunks)
    # One huge file doesn't fill the sample
    huge = [("a.py", "x = 1\n" * 30_000)] + _blocks(40)
    assert len(cs._code_chunks(huge)[1]) >= 5


class _GitHub:
    rate_limited = False

    def __init__(self, repos, slow=()):
        self.repos, self.slow = repos, slow

    async def get_repo_info(self, owner, name):
        if name in self.slow:
            await asyncio.sleep(30)
        return {"default_branch": "main"}

    async def get_repo_tree(self, owner, name, branch):
        return [{"path": p, "type": "blob", "size": len(t)} for p, t in self.repos[name].items()]

    async def get_file_content(self, owner, name, path):
        return self.repos[name][path]

    async def search_similar_repos(self, name, limit):
        return [{"owner": "o", "name": n, "full_name": f"o/{n}"} for n in self.repos if n != "mine"]


async def test_copy_of_a_large_repository_found_and_kept_when_time_runs_out(cache, monkeypatch):
    code = {f"src/f{i}.py": f"value_{i} = {i}\n" * 300 for i in range(40)}
    vectors = {}

    async def embed(chunks):  # one direction per distinct chunk: only identical code is similar
        return np.array([np.eye(500)[vectors.setdefault(c, len(vectors))] for c in chunks])

    monkeypatch.setattr(cs, "_embed_chunks", embed)
    client = _GitHub({"mine": code, "copy": dict(code), "never-answers": code}, slow=("never-answers",))
    monkeypatch.setattr(cs, "DEEP_ANALYSIS_TIMEOUT_SECONDS", 1)
    result = await cs.analyse_code_similarity([{"owner": "me", "name": "mine"}], client)
    detail = result["repoDetails"][0]
    assert result["codeMatchedRepo"] == "o/copy" and result["codeVerdict"] == "COPIED"
    assert detail["skipped"] is False and "Time limit" in detail["reason"]


def test_model_service_matches_the_backend():
    """deploy/huggingface-models/app.py can't import the app: its models, commits and limit are checked here."""
    source = (Path(__file__).parents[1] / "deploy/huggingface-models/app.py").read_text(encoding="utf-8")
    assert f'MINILM = "{es.EMBEDDING_MODEL}"' in source
    for model, revision in ((config.BGE_MODEL, config.BGE_REVISION), (config.CODEBERT_MODEL, config.CODEBERT_REVISION)):
        assert f'"{model}": "{revision}"' in source
    limit = int(re.search(r"MAX_INPUTS, MAX_BODY = (\d+)", source)[1])
    assert limit >= max(es.MAX_REMOTE_TEXTS, config.EMBEDDING_BATCH_SIZE, config.BGE_BATCH_TEXTS)


@pytest.fixture
def model_service(monkeypatch):
    """The Space's own app.py, with stand-ins for the packages only it installs. Yields (module, client)."""
    import importlib.util
    import sys
    from unittest.mock import MagicMock
    from fastapi import FastAPI

    fakes = {name: MagicMock() for name in ("gradio", "spaces", "torch", "fastembed", "transformers")}
    fakes["gradio"].Blocks.return_value.__enter__.return_value.launch.return_value = (FastAPI(), None, None)
    for name, fake in fakes.items():
        monkeypatch.setitem(sys.modules, name, fake)
    monkeypatch.setenv("MODEL_API_KEY", "test-model-key")
    spec = importlib.util.spec_from_file_location(
        "model_service_app", Path(__file__).parents[1] / "deploy/huggingface-models/app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "embed", MagicMock(return_value=[[1.0]]))
    return module, httpx.AsyncClient(transport=httpx.ASGITransport(app=module.app), base_url="http://space.test")


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "test-model-key"},
                                     {"Authorization": "Bearer "}])
async def test_model_service_refuses_a_missing_or_wrong_key(model_service, headers):
    module, client = model_service
    async with client:
        assert (await client.post("/v1/embeddings", json={"input": ["hi"]}, headers=headers)).status_code == 401
    module.embed.assert_not_called()


async def test_model_service_answers_the_right_key(model_service):
    module, client = model_service
    async with client:
        resp = await client.post("/v1/embeddings", json={"input": ["hi"]}, headers={"Authorization": "Bearer test-model-key"})
    assert resp.status_code == 200 and resp.json()["data"][0]["embedding"] == [1.0]
    module.embed.assert_called_once_with(module.MINILM, ["hi"])
