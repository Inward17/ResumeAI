"""Cosine similarity on extreme values; SHA-1 used only as a non-security fingerprint."""
import math
from pathlib import Path

from app.services.embedding_service import cosine_similarity

BACKEND = Path(__file__).resolve().parents[1] / "backend"


def test_cosine_similarity_handles_huge_and_non_finite_values():
    assert math.isclose(cosine_similarity([1e200, 1e200], [1e200, 1e200]), 1.0)
    assert math.isclose(cosine_similarity([1e200, 0.0], [1.0, 0.0]), 1.0)
    assert cosine_similarity([float("nan"), 1.0], [1.0, 1.0]) == 0.0
    assert cosine_similarity([float("inf"), 1.0], [1.0, 1.0]) == 0.0
    assert cosine_similarity([0.0, 0.0], [1.0, 1.0]) == 0.0
    assert math.isclose(cosine_similarity([1.0, 2.0, 3.0], [2.0, 4.0, 6.0]), 1.0)


def test_sha1_only_used_as_a_non_security_fingerprint():
    for path in BACKEND.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            if "hashlib.sha1(" in line:
                assert "usedforsecurity=False" in line, f"{path}: {line.strip()}"
