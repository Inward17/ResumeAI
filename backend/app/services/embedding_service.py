"""
Embeddings for skill matching: all-MiniLM-L6-v2 (384 dimensions).

By default the model runs in this process with FastEmbed (downloaded on first use, or baked
into the Docker image). Set EMBEDDING_SERVICE_URL to an OpenAI-compatible embeddings endpoint
(for example Hugging Face text-embeddings-inference serving the same model at
http://embeddings/v1/embeddings) and the model is never loaded here, so API-only containers
can be built without the ML packages (docs/DOCKER.md#api-only-image-without-ml-packages).
Set the same URL on the API and the worker so every vector comes from one model.

The GitHub checks' models (BGE-large, CodeBERT) go to the same service through ``remote_embed`` when
the ML packages aren't installed here (``github_models_remote``); each caller names its model and size.
"""
import importlib.util
import logging
import math
import os
import threading
from typing import List, Optional
from math import isfinite, sqrt

import httpx

logger = logging.getLogger(__name__)

EMBEDDING_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
DIMENSIONS = 384

EMBEDDING_SERVICE_URL = os.getenv("EMBEDDING_SERVICE_URL", "").strip()
EMBEDDING_SERVICE_KEY = os.getenv("EMBEDDING_SERVICE_KEY", "").strip()
EMBEDDING_SERVICE_MODEL = os.getenv("EMBEDDING_SERVICE_MODEL", EMBEDDING_MODEL).strip()
EMBEDDING_SERVICE_TIMEOUT = float(os.getenv("EMBEDDING_SERVICE_TIMEOUT", "30"))


# One request to the service: small enough to finish well inside the timeout on a slow CPU
MAX_REMOTE_TEXTS = 16
# The models read 512 tokens; the rest of a very long text would only be uploaded and dropped
MAX_REMOTE_CHARS = 50_000


class EmbeddingUnavailable(RuntimeError):
    """The embedding model can't be reached or loaded."""


# Lazy-loaded singleton for efficiency
_embedding_model = None
_model_lock = threading.Lock()


def _get_model():
    """Lazy load the embedding model (first call downloads ~80MB model)"""
    global _embedding_model
    if _embedding_model is None:
        # Embeddings run in worker threads; load the model only once
        with _model_lock:
            if _embedding_model is None:
                try:
                    from fastembed import TextEmbedding
                except ImportError as e:
                    raise EmbeddingUnavailable(
                        "No embedding model: set EMBEDDING_SERVICE_URL or install the ML packages") from e
                # One thread per call: ONNX Runtime's default pool (one thread per core) busy-waits
                # between short calls and keeps every core busy. Calls still run in parallel,
                # each in its own worker thread.
                _embedding_model = TextEmbedding(model_name=EMBEDDING_MODEL, threads=1)
    return _embedding_model


def warm_up() -> None:
    """Load the local model in the background at startup, so the first saved job doesn't wait for it.

    Does nothing with EMBEDDING_SERVICE_URL. A failure is only logged: the next use tries again.
    """
    if EMBEDDING_SERVICE_URL:
        return

    def load():
        try:
            _embed(["warm up"])
        except Exception as e:
            logger.warning("Embedding model not loaded at startup (%s); it loads on first use instead", type(e).__name__)

    # A daemon thread: a slow first download must not hold up shutdown
    threading.Thread(target=load, name="embedding-warm-up", daemon=True).start()


# One pooled client: concurrent skill scoring reuses connections instead of a TLS handshake per call
_http = httpx.Client()


def _number(x) -> float:
    if isinstance(x, bool):  # True/False would pass float() as 1.0/0.0
        raise TypeError("boolean in embedding")
    return float(x)


def _embed(texts: List[str]) -> List[List[float]]:
    """MiniLM embeddings for non-empty texts, from the remote service when configured, else locally."""
    if not EMBEDDING_SERVICE_URL:
        return [emb.tolist() for emb in _get_model().embed(texts)]
    return remote_embed(texts, EMBEDDING_SERVICE_MODEL, DIMENSIONS)


def github_models_remote() -> bool:
    """Whether BGE-large and CodeBERT come from the service: only when they can't run in this process (ML=0 image).

    With the ML packages installed they stay local, so a service that has only MiniLM keeps working.
    """
    return bool(EMBEDDING_SERVICE_URL) and importlib.util.find_spec("transformers") is None


def remote_embed(texts: List[str], model: str, dimensions: int) -> List[List[float]]:
    """``model``'s embeddings for the texts, from the service, at most MAX_REMOTE_TEXTS per request.

    EmbeddingUnavailable when the service fails or answers with vectors of another size than ``dimensions``.
    """
    out: List[List[float]] = []
    for i in range(0, len(texts), MAX_REMOTE_TEXTS):
        out += _remote_batch([t[:MAX_REMOTE_CHARS] for t in texts[i:i + MAX_REMOTE_TEXTS]], model, dimensions)
    return out


def _remote_batch(texts: List[str], model: str, dimensions: int) -> List[List[float]]:
    headers = {"Authorization": f"Bearer {EMBEDDING_SERVICE_KEY}"} if EMBEDDING_SERVICE_KEY else {}
    try:
        r = _http.post(EMBEDDING_SERVICE_URL, json={"input": texts, "model": model},
                       headers=headers, timeout=EMBEDDING_SERVICE_TIMEOUT)
        r.raise_for_status()
        data = r.json()["data"]
        # Each input's vector exactly once, matched by index: a duplicate or missing index
        # would otherwise attach a vector to the wrong text
        by_index = {d["index"]: d["embedding"] for d in data if type(d["index"]) is int}  # not bool
        if len(data) != len(texts) or sorted(by_index) != list(range(len(texts))):
            raise EmbeddingUnavailable(f"Embedding service must return one vector per input (indexes 0-{len(texts) - 1})")
        vectors = [[_number(x) for x in by_index[i]] for i in range(len(texts))]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        # Never log the response body or the key; the type and status are enough
        status = getattr(getattr(e, "response", None), "status_code", None)
        raise EmbeddingUnavailable(f"Embedding service failed ({type(e).__name__}{f' {status}' if status else ''})") from e
    if any(len(v) != dimensions for v in vectors):
        # Another model's vectors can't be compared with this model's
        raise EmbeddingUnavailable(f"Embedding service must return vectors of {dimensions} dimensions for {model}")
    if not all(math.isfinite(x) for v in vectors for x in v):
        raise EmbeddingUnavailable("Embedding service returned a non-finite value")
    return vectors


def generate_embedding(text: str) -> List[float]:
    """
    Generate 384-dimensional embedding for text.
    
    Args:
        text: Input text to embed
        
    Returns:
        List of 384 floats representing the text embedding
    """
    if not text or not text.strip():
        return [0.0] * DIMENSIONS
    
    return _embed([text.strip()])[0]


def batch_generate_embeddings(texts: List[str]) -> List[List[float]]:
    """
    Generate embeddings for multiple texts efficiently.
    
    Args:
        texts: List of texts to embed
        
    Returns:
        List of 384-dimensional embeddings
    """
    if not texts:
        return []
    
    # Filter empty texts and track indices
    valid_texts = []
    valid_indices = []
    for i, text in enumerate(texts):
        if text and text.strip():
            valid_texts.append(text.strip())
            valid_indices.append(i)
    
    if not valid_texts:
        return [[0.0] * DIMENSIONS for _ in texts]
    
    valid_embeddings = _embed(valid_texts)
    
    # Reconstruct full list with zeros for empty texts
    result = [[0.0] * DIMENSIONS for _ in texts]
    for idx, emb in zip(valid_indices, valid_embeddings):
        result[idx] = emb
    
    return result


def cosine_similarity(vec1: List[float], vec2: List[float]) -> float:
    """
    Compute cosine similarity between two vectors.
    
    Formula: cos(θ) = (A · B) / (||A|| × ||B||)
    
    Args:
        vec1: First vector
        vec2: Second vector
        
    Returns:
        Similarity score normalized to 0.0-1.0 range
    """
    if not vec1 or not vec2 or len(vec1) != len(vec2):
        return 0.0
    
    if not all(isfinite(x) for x in vec1) or not all(isfinite(x) for x in vec2):
        return 0.0
    # Scale each vector by its largest component first: squaring very large finite values
    # (above ~1e154) would otherwise overflow. Cosine similarity doesn't change with scale.
    m1, m2 = max(abs(a) for a in vec1), max(abs(b) for b in vec2)
    if m1 == 0 or m2 == 0:  # zero vector
        return 0.0
    vec1, vec2 = [a / m1 for a in vec1], [b / m2 for b in vec2]

    dot_product = sum(a * b for a, b in zip(vec1, vec2))
    norm1 = sqrt(sum(a ** 2 for a in vec1))
    norm2 = sqrt(sum(b ** 2 for b in vec2))
    
    if norm1 == 0 or norm2 == 0:
        return 0.0
    
    similarity = dot_product / (norm1 * norm2)
    # Clamp to [0, 1] — do NOT apply (similarity+1)/2 which compresses the
    # range and inflates weak matches toward 0.5.
    # MiniLM sentence embeddings produce cosine values in [0, 1] for
    # semantically related text; negative values only appear for unrelated
    # content and should simply become 0 (no evidence).
    return max(0.0, min(1.0, similarity))


def build_github_projects_text(github_v2_data: dict) -> str:
    """
    Build a single text corpus from stored GitHub verification data,
    suitable for passing to generate_embedding().

    Pulls from (in priority order):
      1. resumeVerification.matches  — names of repos matched to resume projects
      2. repositoryStats             — language / originality signals
      3. cloneAnalysis               — originality verdicts (as signal words)

    Returns:
        Concatenated text string, or "" if no usable data found.

    This function is pure and stateless — it has no DB or network dependency.
    """
    if not github_v2_data or not isinstance(github_v2_data, dict):
        return ""

    parts: List[str] = []

    # 1. Matched repo names (highest-value signal: these are confirmed projects)
    resume_verification = github_v2_data.get("resumeVerification") or {}
    matches = resume_verification.get("matches") or []
    for m in matches:
        if isinstance(m, dict):
            repo_name = m.get("repoName", "")
            project_name = m.get("projectName", "")
            # Both the GitHub repo name and the claimed project name are useful
            for token in (repo_name, project_name):
                if token:
                    # Convert hyphens/underscores to spaces for better tokenisation
                    parts.append(token.replace("-", " ").replace("_", " "))

    # 2. Repository stats — primary language inferred from the account
    repo_stats = github_v2_data.get("repositoryStats") or {}
    total = repo_stats.get("total", 0)
    original = repo_stats.get("original", 0)
    if total > 0:
        parts.append(f"{original} original repositories")

    # 3. Clone-analysis verdicts — lightweight originality signal
    clone_analysis = github_v2_data.get("cloneAnalysis") or {}
    for detail in clone_analysis.get("repoDetails") or []:
        if isinstance(detail, dict) and not detail.get("skipped"):
            repo = detail.get("repo", "")
            if repo:
                parts.append(repo.replace("-", " ").replace("_", " "))

    return " ".join(parts)
