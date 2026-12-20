"""
Local Embedding Service using FastEmbed
Model: all-MiniLM-L6-v2 (22M params, 384-dimensional embeddings)
Free, fast, runs locally without API calls
"""
import threading
from typing import List, Optional
from math import isfinite, sqrt

EMBEDDING_MODEL = "sentence-transformers/all-MiniLM-L6-v2"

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
                from fastembed import TextEmbedding
                _embedding_model = TextEmbedding(model_name=EMBEDDING_MODEL)
    return _embedding_model


def generate_embedding(text: str) -> List[float]:
    """
    Generate 384-dimensional embedding for text.
    
    Args:
        text: Input text to embed
        
    Returns:
        List of 384 floats representing the text embedding
    """
    if not text or not text.strip():
        return [0.0] * 384
    
    model = _get_model()
    embeddings = list(model.embed([text.strip()]))
    return embeddings[0].tolist()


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
        return [[0.0] * 384 for _ in texts]
    
    model = _get_model()
    embeddings_gen = model.embed(valid_texts)
    valid_embeddings = [emb.tolist() for emb in embeddings_gen]
    
    # Reconstruct full list with zeros for empty texts
    result = [[0.0] * 384 for _ in texts]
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
