"""
Enterprise GitHub Verification — Code Clone Detection
Uses CodeBERT (microsoft/codebert-base) for code-level similarity.

Pipeline:
  1. File tree extraction (GitHub Trees API, recursive)
  2. Filter by extension, exclude dirs, enforce limits
  3. Fetch + normalise code (remove comments, headers, whitespace)
  4. Structural pre-filter (Jaccard on file paths ≥ 0.25)
  5. Chunk (1500c, newline boundaries, drop <200c)
  6. Embed with CodeBERT (cached: LRU in-memory + optional disk)
  7. Per-chunk max similarity, top-30% average → repo sim
  8. codeSimilarityMax = max across reference repos
  9. CodeOriginality = 1 - codeSimilarityMax
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np

from ..config import (
    CODEBERT_MODEL,
    CODEBERT_REVISION,
    CODEBERT_EMBEDDING_DIM,
    CODE_CHUNK_MIN_SIZE,
    CODE_CHUNK_SIZE,
    CODE_SIMILARITY_COPIED,
    CODE_SIMILARITY_SUSPICIOUS,
    DEEP_ANALYSIS_TIMEOUT_SECONDS,
    DEVICE,
    EMBEDDING_BATCH_SIZE,
    EMBEDDING_CACHE_DIR,
    EMBEDDING_CACHE_TTL_HOURS,
    EMBEDDING_LRU_MAX_SIZE,
    EXCLUDED_DIRECTORIES,
    MAX_CODE_FILE_SIZE_BYTES,
    MAX_CODE_CHUNKS_PER_REPO,
    MAX_CODE_FILES_PER_REPO,
    MAX_EXTERNAL_REPOS,
    MAX_SAMPLED_CHUNKS_PER_FILE,
    MAX_TOTAL_CODE_SIZE_BYTES,
    NUM_THREADS,
    STRUCTURE_JACCARD_THRESHOLD,
    SUPPORTED_CODE_EXTENSIONS,
    TOP_CHUNK_PERCENT,
)
from ..github_client import GitHubClient
from app.services import embedding_service

logger = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════════════
# Guaranteed singleton CodeBERT loader
# ═══════════════════════════════════════════════════════════════════

_codebert_model = None
_codebert_tokenizer = None
_codebert_lock: Optional[asyncio.Lock] = None


def _get_codebert_lock() -> asyncio.Lock:
    global _codebert_lock
    if _codebert_lock is None:
        _codebert_lock = asyncio.Lock()
    return _codebert_lock


async def _ensure_codebert():
    """Lazy-load CodeBERT model exactly once. Double-check locking."""
    global _codebert_model, _codebert_tokenizer
    if _codebert_model is not None:
        return

    lock = _get_codebert_lock()
    async with lock:
        if _codebert_model is not None:
            return

        def _load():
            global _codebert_model, _codebert_tokenizer
            import torch
            from transformers import AutoModel, AutoTokenizer

            torch.set_num_threads(NUM_THREADS)
            _codebert_tokenizer = AutoTokenizer.from_pretrained(CODEBERT_MODEL, revision=CODEBERT_REVISION)
            _codebert_model = AutoModel.from_pretrained(CODEBERT_MODEL, revision=CODEBERT_REVISION)
            _codebert_model.to(DEVICE)
            _codebert_model.eval()
            logger.info("CodeBERT model loaded: %s", CODEBERT_MODEL)

        await asyncio.to_thread(_load)


# ═══════════════════════════════════════════════════════════════════
# In-memory LRU embedding cache + optional disk cache
# ═══════════════════════════════════════════════════════════════════

def _disk_load(key: str) -> Optional[np.ndarray]:
    """Sync disk read of one cached embedding (expired entries are deleted). Run via asyncio.to_thread."""
    path = os.path.join(EMBEDDING_CACHE_DIR, f"{key}.npy")
    meta_path = os.path.join(EMBEDDING_CACHE_DIR, f"{key}.meta")
    if not (os.path.exists(path) and os.path.exists(meta_path)):
        return None
    try:
        with open(meta_path, "r") as f:
            ts = datetime.fromisoformat(f.read().strip())
        if datetime.now() - ts > timedelta(hours=EMBEDDING_CACHE_TTL_HOURS):
            os.remove(path)
            os.remove(meta_path)
            return None
        return np.load(path)
    except Exception:
        return None


def _disk_save(key: str, emb: np.ndarray) -> None:
    """Sync disk write of one embedding. Run via asyncio.to_thread."""
    try:
        np.save(os.path.join(EMBEDDING_CACHE_DIR, f"{key}.npy"), emb)
        with open(os.path.join(EMBEDDING_CACHE_DIR, f"{key}.meta"), "w") as f:
            f.write(datetime.now().isoformat())
    except Exception:
        pass


class _EmbeddingCache:
    """In-memory LRU + optional disk at EMBEDDING_CACHE_DIR. Key = SHA256(text).
    The memory LRU is only touched on the event loop; disk I/O runs in one thread call per batch."""

    def __init__(self):
        self._mem: OrderedDict[str, np.ndarray] = OrderedDict()
        os.makedirs(EMBEDDING_CACHE_DIR, exist_ok=True)

    def _key(self, text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    async def get_many(self, texts: List[str]) -> List[Optional[np.ndarray]]:
        keys = [self._key(t) for t in texts]
        out: List[Optional[np.ndarray]] = []
        for key in keys:
            if key in self._mem:
                self._mem.move_to_end(key)
            out.append(self._mem.get(key))
        missing = [i for i, emb in enumerate(out) if emb is None]
        if missing:
            loaded = await asyncio.to_thread(lambda: [_disk_load(keys[i]) for i in missing])
            for i, emb in zip(missing, loaded):
                if emb is not None:
                    self._put_mem(keys[i], emb)
                    out[i] = emb
        return out

    async def put_many(self, pairs: List[Tuple[str, np.ndarray]]) -> None:
        items = [(self._key(text), emb) for text, emb in pairs]
        for key, emb in items:
            self._put_mem(key, emb)
        await asyncio.to_thread(lambda: [_disk_save(key, emb) for key, emb in items])

    def _put_mem(self, key: str, emb: np.ndarray) -> None:
        if key in self._mem:
            self._mem.move_to_end(key)
        else:
            self._mem[key] = emb
            if len(self._mem) > EMBEDDING_LRU_MAX_SIZE:
                self._mem.popitem(last=False)


_embedding_cache = _EmbeddingCache()


# ═══════════════════════════════════════════════════════════════════
# Code normalisation
# ═══════════════════════════════════════════════════════════════════

_RE_SINGLE_LINE = re.compile(r"(//.*?$|#.*?$)", re.MULTILINE)
_RE_MULTI_LINE = re.compile(r'/\*.*?\*/|""".*?"""|\'\'\'.*?\'\'\'', re.DOTALL)
_RE_LICENSE = re.compile(r"\A\s*(?:(?://|#|/\*|\*|\"\"\"|''').*\n){2,15}", re.MULTILINE)
_RE_EXCESS_NL = re.compile(r"\n{3,}")
_RE_TRAILING = re.compile(r"[ \t]+$", re.MULTILINE)


def _normalise_code(code: str) -> str:
    """
    Remove license header, all comments, trailing whitespace, excessive
    blank lines.  Preserve indentation + function names + structure.
    """
    code = _RE_LICENSE.sub("", code)
    code = _RE_MULTI_LINE.sub("", code)
    code = _RE_SINGLE_LINE.sub("", code)
    code = _RE_TRAILING.sub("", code)
    code = _RE_EXCESS_NL.sub("\n\n", code)
    return code.strip()


def _ext_to_lang(path: str) -> str:
    mapping = {
        ".py": "python", ".js": "javascript", ".ts": "typescript",
        ".java": "java", ".cpp": "cpp", ".c": "c", ".go": "go",
        ".cs": "csharp", ".php": "php", ".rb": "ruby",
    }
    ext = os.path.splitext(path)[1].lower()
    return mapping.get(ext, "unknown")


# ═══════════════════════════════════════════════════════════════════
# Chunking
# ═══════════════════════════════════════════════════════════════════

def _chunk_code(code: str) -> List[str]:
    """Split into chunks of CODE_CHUNK_SIZE chars, prefer newline boundaries."""
    chunks: List[str] = []
    while len(code) > CODE_CHUNK_SIZE:
        # Find last newline within window
        cut = code[:CODE_CHUNK_SIZE].rfind("\n")
        if cut <= 0:
            cut = CODE_CHUNK_SIZE
        chunks.append(code[:cut])
        code = code[cut:].lstrip("\n")
    if code:
        chunks.append(code)
    # Drop small chunks
    return [c for c in chunks if len(c) >= CODE_CHUNK_MIN_SIZE]


def _code_chunks(blocks: List[Tuple[str, str]], first: Set[str] = frozenset()) -> Tuple[List[str], Set[str]]:
    """(chunks to compare, paths they came from) for a repository's (path, code) blocks.

    A repository over MAX_CODE_CHUNKS_PER_REPO is sampled whole files at a time, ordered by a hash of
    the path, so a copy with the same paths yields the same files. ``first`` (the candidate's sampled
    paths) go ahead of the rest in a reference repository.
    ponytail: in a sampled repository, code copied under other paths can be missed; raise the limit if
    the models get faster.
    """
    chunks = _chunk_code("\n\n".join(block for _, block in blocks))
    if len(chunks) <= MAX_CODE_CHUNKS_PER_REPO:
        return chunks, {path for path, _ in blocks}
    sampled: List[str] = []
    paths: Set[str] = set()
    for path, block in sorted(blocks, key=lambda b: (b[0] not in first, hashlib.sha256(b[0].encode()).hexdigest())):
        if len(sampled) >= MAX_CODE_CHUNKS_PER_REPO:
            break
        sampled += _chunk_code(block)[:MAX_SAMPLED_CHUNKS_PER_FILE]
        paths.add(path)
    return sampled[:MAX_CODE_CHUNKS_PER_REPO], paths


async def _fetch_code(client: GitHubClient, owner: str, repo: str, files: List[Dict[str, Any]]) -> List[Tuple[str, str]]:
    """(path, normalised code block) for each readable file, fetched in parallel (the client caps concurrency)."""
    contents = await asyncio.gather(*(client.get_file_content(owner, repo, f["path"]) for f in files))
    blocks = []
    for f, content in zip(files, contents):
        norm = _normalise_code(content) if content else ""
        if norm:
            blocks.append((f["path"], f"FILE_PATH: {f['path']}\nLANGUAGE: {_ext_to_lang(f['path'])}\nCONTENT:\n{norm}"))
    return blocks


# ═══════════════════════════════════════════════════════════════════
# Embedding helper
# ═══════════════════════════════════════════════════════════════════

async def _embed_chunks(chunks: List[str]) -> np.ndarray:
    """Embed code chunks with CodeBERT, in this process or through the embedding service. Uses LRU + disk cache."""

    cached_results: Dict[int, np.ndarray] = {}
    to_encode: List[Tuple[int, str]] = []

    for i, (chunk, cached) in enumerate(zip(chunks, await _embedding_cache.get_many(chunks))):
        if cached is not None:
            cached_results[i] = cached
        else:
            to_encode.append((i, chunk))

    # Batch encode uncached
    if to_encode:
        remote = embedding_service.github_models_remote()
        if not remote:
            await _ensure_codebert()

        def _encode_batch(batch: List[str]) -> np.ndarray:
            if remote:
                return np.array(embedding_service.remote_embed(batch, CODEBERT_MODEL, CODEBERT_EMBEDDING_DIM), dtype=np.float32)
            import torch
            encoded = _codebert_tokenizer(
                batch,
                padding=True,
                truncation=True,
                max_length=512,
                return_tensors="pt",
            )
            with torch.no_grad():
                outputs = _codebert_model(**encoded)
            # CLS pooling
            embs = outputs.last_hidden_state[:, 0, :].cpu().numpy()
            # L2 normalise
            norms = np.linalg.norm(embs, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            return embs / norms

        # Each batch is cached as soon as it is done: after a timeout, the next run continues from there
        for start in range(0, len(to_encode), EMBEDDING_BATCH_SIZE):
            batch = to_encode[start : start + EMBEDDING_BATCH_SIZE]
            embs = await asyncio.to_thread(_encode_batch, [text for _, text in batch])
            for (idx, _), emb in zip(batch, embs):
                cached_results[idx] = emb
            await _embedding_cache.put_many([(text, emb) for (_, text), emb in zip(batch, embs)])

    # Reassemble in original order
    return np.array([cached_results[i] for i in range(len(chunks))])


# ═══════════════════════════════════════════════════════════════════
# File tree filtering
# ═══════════════════════════════════════════════════════════════════

def _filter_code_files(tree: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Filter tree entries to supported code files within guardrails."""
    files: List[Dict[str, Any]] = []
    total_size = 0

    for entry in tree:
        if entry.get("type") != "blob":
            continue
        path = entry.get("path", "")
        size = entry.get("size", 0)

        # Extension check
        ext = os.path.splitext(path)[1].lower()
        if ext not in SUPPORTED_CODE_EXTENSIONS:
            continue

        # Excluded directory check
        if any(excl in path.split("/") for excl in EXCLUDED_DIRECTORIES):
            continue

        # Size guards
        if size > MAX_CODE_FILE_SIZE_BYTES:
            continue
        if total_size + size > MAX_TOTAL_CODE_SIZE_BYTES:
            break  # hard stop
        if len(files) >= MAX_CODE_FILES_PER_REPO:
            break

        files.append({"path": path, "size": size})
        total_size += size

    return files


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a and not b:
        return 0.0
    return len(a & b) / len(a | b)


# ═══════════════════════════════════════════════════════════════════
# Public API
# ═══════════════════════════════════════════════════════════════════

async def analyse_code_similarity(
    repos: List[Dict[str, Any]],
    client: GitHubClient,
) -> Dict[str, Any]:
    """
    Run code clone detection for *repos* (max 3).

    Returns::

        {
            "codeSimilarityMax": float | None,   # None when no repo could be compared
            "codeVerdict": str,                  # "UNKNOWN" in that case
            "codeMatchedRepo": str | None,
            "codeOriginality": float | None,
            "repoDetails": [...]
        }
    """
    if client.rate_limited:
        return _not_compared([{"skipped": True, "reason": "Skipped: GitHub rate-limited"}])

    overall_max_sim: float = 0.0
    overall_matched: Optional[str] = None
    repo_details: List[Dict[str, Any]] = []

    for repo in repos:
        owner = repo.get("owner", {})
        owner_login = owner.get("login", owner) if isinstance(owner, dict) else str(owner)
        repo_name = repo.get("name", "")
        partial: Dict[str, Any] = {}

        try:
            detail = await asyncio.wait_for(
                _analyse_single_repo(owner_login, repo_name, client, partial),
                timeout=DEEP_ANALYSIS_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            # Keep the comparisons that did finish
            detail = {**partial, "reason": "Time limit reached: not every similar repository was compared"} if partial else {
                "repo": repo_name,
                "similarity": 0.0,
                "verdict": "ORIGINAL",
                "matchedRepo": None,
                "skipped": True,
                "reason": "Timeout exceeded",
            }
        except Exception as exc:
            detail = {
                "repo": repo_name,
                "similarity": 0.0,
                "verdict": "ORIGINAL",
                "matchedRepo": None,
                "skipped": True,
                "reason": str(exc),
            }

        repo_details.append(detail)
        sim = detail.get("similarity", 0.0)
        if sim > overall_max_sim:
            overall_max_sim = sim
            overall_matched = detail.get("matchedRepo")

    if all(d["skipped"] for d in repo_details):
        return _not_compared(repo_details)

    originality = max(0.0, min(1.0, 1.0 - overall_max_sim))
    return {
        "codeSimilarityMax": round(overall_max_sim, 4),
        "codeVerdict": _verdict(overall_max_sim),
        "codeMatchedRepo": overall_matched,
        "codeOriginality": round(originality, 4),
        "repoDetails": repo_details,
    }


async def _analyse_single_repo(
    owner: str,
    repo_name: str,
    client: GitHubClient,
    partial: Dict[str, Any],
) -> Dict[str, Any]:
    """Run code clone detection on a single repo. ``partial`` holds the result so far after each comparison."""

    # 1. Get default branch
    repo_info = await client.get_repo_info(owner, repo_name)
    default_branch = "HEAD"
    if repo_info:
        default_branch = repo_info.get("default_branch", "HEAD")

    # 2. File tree
    tree = await client.get_repo_tree(owner, repo_name, branch=default_branch)
    cand_files = _filter_code_files(tree)
    if not cand_files:
        return _skip(repo_name, "No code files found")

    # 3. Fetch + normalise candidate code
    cand_blocks = await _fetch_code(client, owner, repo_name, cand_files)
    if not cand_blocks:
        return _skip(repo_name, "No normalisable code")

    cand_paths = {path for path, _ in cand_blocks}
    cand_chunks, cand_sampled = _code_chunks(cand_blocks)
    if not cand_chunks:
        return _skip(repo_name, "No valid chunks after splitting")

    # 4. Search similar external repos
    ext_repos = await client.search_similar_repos(repo_name, limit=MAX_EXTERNAL_REPOS)
    ext_repos = [r for r in ext_repos if r.get("full_name", "") != f"{owner}/{repo_name}"]
    if not ext_repos:
        return _skip(repo_name, "No external repos found")

    # 5. Embed candidate chunks
    cand_embs = await _embed_chunks(cand_chunks)

    # 6. Compare against each reference repo
    max_repo_sim = 0.0
    matched_ref: Optional[str] = None
    compared = False  # an unreadable reference (for example GitHub's limit was hit) compares nothing

    for ref in ext_repos:
        ref_owner = ref["owner"]
        ref_name = ref["name"]

        # Get ref tree
        ref_info = await client.get_repo_info(ref_owner, ref_name)
        ref_branch = ref_info.get("default_branch", "HEAD") if ref_info else "HEAD"
        ref_tree = await client.get_repo_tree(ref_owner, ref_name, branch=ref_branch)
        ref_files = _filter_code_files(ref_tree)
        if not ref_files:
            continue

        ref_paths = {f["path"] for f in ref_files}

        # Structural pre-filter
        j = _jaccard(cand_paths, ref_paths)
        if j < STRUCTURE_JACCARD_THRESHOLD:
            compared = True  # a different file layout is a result: not a copy
            continue

        # Fetch + normalise ref code
        ref_chunks, _ = _code_chunks(await _fetch_code(client, ref_owner, ref_name, ref_files), first=cand_sampled)
        if not ref_chunks:
            continue

        ref_embs = await _embed_chunks(ref_chunks)
        compared = True

        # 7. Similarity: per candidate chunk → max vs ref chunks
        # Then top 30% average
        chunk_max_sims: List[float] = []
        for c_emb in cand_embs:
            sims = ref_embs @ c_emb  # dot product
            chunk_max_sims.append(float(np.max(sims)) if len(sims) > 0 else 0.0)

        chunk_max_sims.sort(reverse=True)
        top_n = max(1, int(len(chunk_max_sims) * TOP_CHUNK_PERCENT))
        repo_sim = float(np.mean(chunk_max_sims[:top_n]))

        if repo_sim > max_repo_sim:
            max_repo_sim = repo_sim
            matched_ref = ref.get("full_name", "")
        partial.update(_compared(repo_name, max_repo_sim, matched_ref))

    if not compared:
        return _skip(repo_name, "No external repo could be read")
    return _compared(repo_name, max_repo_sim, matched_ref)


def _compared(repo_name: str, similarity: float, matched_ref: Optional[str]) -> Dict[str, Any]:
    return {
        "repo": repo_name,
        "similarity": round(max(0.0, min(1.0, similarity)), 4),
        "verdict": _verdict(similarity),
        "matchedRepo": matched_ref,
        "skipped": False,
    }


def _verdict(sim: float) -> str:
    if sim >= CODE_SIMILARITY_COPIED:
        return "COPIED"
    if sim >= CODE_SIMILARITY_SUSPICIOUS:
        return "SUSPICIOUS"
    return "ORIGINAL"


def _skip(repo: str, reason: str) -> Dict[str, Any]:
    return {
        "repo": repo,
        "similarity": 0.0,
        "verdict": "ORIGINAL",
        "matchedRepo": None,
        "skipped": True,
        "reason": reason,
    }


def _not_compared(repo_details: List[Dict[str, Any]]) -> Dict[str, Any]:
    """No repo could be compared: not available, not "100% original"."""
    return {
        "codeSimilarityMax": None,
        "codeVerdict": "UNKNOWN",
        "codeMatchedRepo": None,
        "codeOriginality": None,
        "repoDetails": repo_details,
    }
