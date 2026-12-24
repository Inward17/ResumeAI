"""Code clone detection: file filtering, chunking, comparison, and repos that can't be compared."""
import asyncio
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest

from app.services.github_services_v2.analysis import code_similarity as cs

CODE = "\n".join(f"def step_{i}(value):\n    return value * {i}" for i in range(20))


class Client:
    """me/mine and o/theirs share one file unless told otherwise."""
    rate_limited = False

    def __init__(self, similar=None, trees=None, content=CODE):
        self.similar = [{"owner": "o", "name": "theirs", "full_name": "o/theirs"}] if similar is None else similar
        self.trees = trees or {}
        self.content = content

    async def get_repo_info(self, owner, name):
        return {"default_branch": "main"}

    async def get_repo_tree(self, owner, name, branch="HEAD"):
        return self.trees.get(name, [{"type": "blob", "path": "app.py", "size": 900}])

    async def get_file_content(self, owner, name, path):
        return self.content

    async def search_similar_repos(self, query, limit=5):
        return self.similar


REPO = {"owner": {"login": "me"}, "name": "mine"}


async def analyse(client, similarity=1.0):
    """Runs the pipeline with every candidate chunk ``similarity`` close to every reference chunk."""
    ref = np.array([similarity, (1 - similarity ** 2) ** 0.5])
    embed = AsyncMock(side_effect=[np.array([[1.0, 0.0]]), np.array([ref]), np.array([ref])])
    with patch.object(cs, "_embed_chunks", embed):
        return await cs.analyse_code_similarity([REPO], client)


@pytest.mark.parametrize("similarity,verdict", [(1.0, "COPIED"), (0.1, "ORIGINAL")])
async def test_compared_with_the_similar_repo(similarity, verdict):
    out = await analyse(Client(), similarity)
    assert out["codeVerdict"] == verdict and out["codeMatchedRepo"] == "o/theirs"
    assert out["codeOriginality"] == pytest.approx(1 - similarity, abs=1e-3)
    assert out["repoDetails"][0]["skipped"] is False


@pytest.mark.parametrize("client,reason", [
    (Client(trees={"mine": []}), "No code files found"),
    (Client(content=None), "No normalisable code"),
    (Client(content="x = 1"), "No valid chunks after splitting"),
    (Client(similar=[{"owner": "me", "name": "mine", "full_name": "me/mine"}]), "No external repos found"),
])
async def test_repo_that_cannot_be_compared_is_marked_skipped(client, reason):
    detail = (await analyse(client))["repoDetails"][0]
    assert detail["skipped"] is True and detail["reason"] == reason


async def test_unrelated_file_layout_is_not_compared():
    out = await analyse(Client(trees={"theirs": [{"type": "blob", "path": "src/other.go", "size": 900}]}))
    assert out["codeSimilarityMax"] == 0.0 and out["codeMatchedRepo"] is None


async def test_rate_limit_error_and_timeout_are_skips(monkeypatch):
    limited = Client()
    limited.rate_limited = True
    assert (await cs.analyse_code_similarity([REPO], limited))["repoDetails"][0]["skipped"]

    with patch.object(cs, "_analyse_single_repo", AsyncMock(side_effect=RuntimeError("tree failed"))):
        detail = (await cs.analyse_code_similarity([REPO], Client()))["repoDetails"][0]
    assert detail["skipped"] and detail["reason"] == "tree failed"

    async def slow(*a):
        await asyncio.sleep(5)
    monkeypatch.setattr(cs, "DEEP_ANALYSIS_TIMEOUT_SECONDS", 0.01)
    with patch.object(cs, "_analyse_single_repo", slow):
        detail = (await cs.analyse_code_similarity([REPO], Client()))["repoDetails"][0]
    assert detail["skipped"] and detail["reason"] == "Timeout exceeded"


def test_only_source_files_within_limits_are_read(monkeypatch):
    def blob(path, size=10):
        return {"type": "blob", "path": path, "size": size}
    tree = [{"type": "tree", "path": "src"}, blob("src/a.py"), blob("node_modules/x/b.js"), blob("logo.png"),
            blob("big.py", cs.MAX_CODE_FILE_SIZE_BYTES + 1), blob("builder/C.JAVA")]
    assert [f["path"] for f in cs._filter_code_files(tree)] == ["src/a.py", "builder/C.JAVA"]
    monkeypatch.setattr(cs, "MAX_CODE_FILES_PER_REPO", 1)
    assert len(cs._filter_code_files(tree)) == 1
    monkeypatch.setattr(cs, "MAX_TOTAL_CODE_SIZE_BYTES", 5)
    assert cs._filter_code_files(tree) == []


def test_chunks_keep_all_code_and_drop_scraps():
    code = "\n".join(f"line {i:04d}" for i in range(500))
    chunks = cs._chunk_code(code)
    assert "\n".join(chunks) == code and all(len(c) <= cs.CODE_CHUNK_SIZE for c in chunks)
    assert cs._chunk_code("x" * (cs.CODE_CHUNK_SIZE * 2))[0] == "x" * cs.CODE_CHUNK_SIZE  # one long line
    assert cs._chunk_code("short") == []


def test_comments_do_not_hide_a_copy():
    assert cs._normalise_code("import os\n# mine\nx = 1  \n\n\n\ny = 2\n") == "import os\n\nx = 1\n\ny = 2"


async def test_embeddings_are_cached_in_memory_then_on_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "EMBEDDING_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(cs, "EMBEDDING_LRU_MAX_SIZE", 1)
    cache = cs._EmbeddingCache()
    await cache.put_many([("a", np.array([1.0])), ("b", np.array([2.0]))])
    assert len(cache._mem) == 1
    assert [e.tolist() if e is not None else None for e in await cache.get_many(["a", "b", "c"])] == [[1.0], [2.0], None]
    monkeypatch.setattr(cs, "EMBEDDING_CACHE_TTL_HOURS", -1)
    assert await cs._EmbeddingCache().get_many(["a"]) == [None]  # expired
