"""Property-based tests for scoring, cosine similarity, and status/skill normalization.

Business invariants: docs/qa/BUSINESS_INVARIANTS.md (INV-SCR-01 .. INV-SCR-04).
"""
import math

import pytest
from hypothesis import given, settings, strategies as st

from app.services.candidate_status import CANDIDATE_STATUSES, normalize_status
from app.services.embedding_service import cosine_similarity
from app.services.skill_matching.evidence_scorer import SIM_FLOOR, SIM_FULL, _evidence
from app.services.skill_matching.normalizer import normalize_skill

finite_floats = st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False)


@settings(max_examples=200, deadline=None)
@given(
    vec_pair=st.integers(min_value=0, max_value=32).flatmap(
        lambda n: st.tuples(
            st.lists(finite_floats, min_size=n, max_size=n),
            st.lists(finite_floats, min_size=n, max_size=n),
        )
    )
)
def test_inv_scr_01_cosine_similarity_bounds_and_symmetry(vec_pair):
    u, v = vec_pair
    s_uv = cosine_similarity(u, v)
    s_vu = cosine_similarity(v, u)
    assert math.isfinite(s_uv)
    assert 0.0 <= s_uv <= 1.0
    assert abs(s_uv - s_vu) < 1e-12
    if not u or all(x == 0 for x in u) or all(x == 0 for x in v):
        assert s_uv == 0.0


@settings(max_examples=100, deadline=None)
@given(
    u=st.lists(finite_floats, min_size=1, max_size=16),
    v=st.lists(finite_floats, min_size=1, max_size=16),
)
def test_inv_scr_01_cosine_similarity_mismatched_lengths(u, v):
    if len(u) != len(v):
        assert cosine_similarity(u, v) == 0.0


@pytest.mark.xfail(
    raises=OverflowError,
    strict=False,
    reason="R-20: huge finite floats overflow a ** 2 until PR #228 merges",
)
def test_inv_scr_01_cosine_similarity_extreme_float_overflow():
    # Once PR #228 scales vectors before squaring, identical huge vectors return 1.0
    score = cosine_similarity([1e200, 1e200], [1e200, 1e200])
    assert math.isfinite(score)
    assert 0.0 <= score <= 1.0


@settings(max_examples=200, deadline=None)
@given(a=finite_floats, b=finite_floats)
def test_inv_scr_02_evidence_monotonic_and_bounded(a, b):
    ea, eb = _evidence(a), _evidence(b)
    assert 0.0 <= ea <= 1.0
    assert 0.0 <= eb <= 1.0
    if a <= b:
        assert ea <= eb
    if a <= SIM_FLOOR:
        assert ea == 0.0
    if a >= SIM_FULL:
        assert ea == 1.0


@settings(max_examples=200, deadline=None)
@given(st.text(max_size=100))
def test_inv_scr_03_normalize_skill_idempotent(skill):
    once = normalize_skill(skill)
    twice = normalize_skill(once)
    assert isinstance(once, str)
    assert twice == once


@settings(max_examples=200, deadline=None)
@given(st.one_of(st.none(), st.integers(), st.booleans(), st.text(max_size=80)))
def test_inv_scr_04_normalize_status_canonical_or_none(value):
    result = normalize_status(value)
    if not isinstance(value, str):
        assert result is None
    elif result is not None:
        assert result in CANDIDATE_STATUSES
        assert normalize_status(result) == result
        assert normalize_status(f"  {result.lower()}  ") == result
