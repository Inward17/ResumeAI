"""
Unit tests for the GitHub v2 pieces that had none: signal fusion, project matching,
README similarity, the LLM verdict parser, and the standalone worker's start-up check.
Embeddings are faked (no model download).
"""
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest

from app.services.github_services_v2.analysis import readme_similarity as rs
from app.services.github_services_v2.llm.llm_provider import _parse_json
from app.services.github_services_v2.matching import project_matcher as pm
from app.services.github_services_v2.models import SignalScores
from app.services.github_services_v2.scoring.signal_fusion import compute_confidence, fuse_signals


def _unit(*v):
    a = np.array(v, dtype=float)
    return a / np.linalg.norm(a)


class TestSignalFusion:
    def test_no_signals(self):
        auth, flags = fuse_signals(SignalScores())
        assert auth.score100 == 0 and auth.confidenceLevel == "LOW"
        assert flags == ["No verification signals available"]

    def test_missing_signals_reweighted(self):
        # Only two signals: their weights (0.20 each) are scaled to 0.5 each
        auth, _ = fuse_signals(SignalScores(ResumeConsistency=1.0, CodeOriginality=0.5))
        assert auth.score100 == 75.0 and auth.score40 == 30
        assert auth.confidenceLevel == "LOW"  # fewer than 3 signals
        assert auth.cloneRiskProbability == 0.5

    def test_skipped_comparisons_do_not_raise_the_score(self):
        rest = dict(ResumeConsistency=0.5, RepositoryAuthenticity=0.5, BehavioralAuthenticity=0.5, OSSContribution=0.5)
        auth, flags = fuse_signals(SignalScores(**rest), {"codeSimilarityMax": None, "readmeSimilarityMax": None})
        assert auth.score100 == 50.0 and auth.cloneRiskProbability is None
        assert flags == []

    def test_values_are_clamped(self):
        auth, _ = fuse_signals(SignalScores(ResumeConsistency=2.0, CodeOriginality=-1.0, OSSContribution=1.0))
        assert 0 <= auth.probability <= 1 and auth.cloneRiskProbability == 1.0

    def test_red_flags(self):
        _, flags = fuse_signals(SignalScores(ResumeConsistency=0.2, CodeOriginality=0.1, ReadmeOriginality=0.9),
                                {"burstRisk": 0.9, "messageQuality": 0.9})
        assert "Less than half of claimed projects found on GitHub" in flags
        assert "High code similarity with external repositories detected" in flags
        assert any("burst" in f for f in flags)
        assert not any("README" in f or "commit messages" in f for f in flags)

    @pytest.mark.parametrize("values,level", [
        ([0.8, 0.8, 0.8], "HIGH"), ([0.5, 0.8, 0.9], "MEDIUM"), ([0.0, 0.5, 1.0], "LOW"), ([0.9, 0.9], "LOW"),
    ])
    def test_confidence(self, values, level):
        assert compute_confidence(values) == level


class TestProjectMatcher:
    async def test_no_projects_means_no_signal(self):
        out = await pm.match_projects_to_repos([], [{"name": "x"}])
        assert out.resumeConsistency is None and out.projectsClaimed == 0

    async def test_exact_and_fuzzy_before_embeddings(self):
        repos = [{"name": "shop-ease", "full_name": "me/shop-ease"}, {"name": "weather app dashboard"}]
        with patch.object(pm, "_embed_texts_bge", new=AsyncMock(side_effect=AssertionError("not needed"))):
            out = await pm.match_projects_to_repos(
                [{"name": "Shop Ease"}, {"name": "Weather App"}], repos)
        stages = {m.projectName: (m.matchStage, m.repoFullName) for m in out.matches}
        assert stages["Shop Ease"] == ("EXACT", "me/shop-ease")
        assert stages["Weather App"][0] == "FUZZY"
        assert out.resumeConsistency == 1.0

    async def test_embedding_match_and_miss(self):
        repos = [{"name": "alpha", "description": "chat server"}, {"name": "beta"}]
        # project vector close to repo 0 (cosine ~0.98), far from repo 1
        vectors = np.stack([_unit(1, 0.2), _unit(1, 0), _unit(0, 1)])
        with patch.object(pm, "_embed_texts_bge", new=AsyncMock(return_value=vectors)):
            out = await pm.match_projects_to_repos([{"name": "Realtime messenger", "description": "chat"}], repos)
        assert out.matches[0].matchStage == "EMBEDDING" and out.matches[0].repoName == "alpha"
        assert out.matches[0].matchStrength == "STRONG"

        far = np.stack([_unit(1, 0), _unit(0, 1), _unit(0, 1)])
        with patch.object(pm, "_embed_texts_bge", new=AsyncMock(return_value=far)):
            out = await pm.match_projects_to_repos([{"name": "Something else"}], repos)
        assert out.projectsMatched == 0 and out.projectsNotFound == 1 and out.resumeConsistency == 0.0

    async def test_embedding_failure_is_no_match(self):
        with patch.object(pm, "_embed_texts_bge", new=AsyncMock(side_effect=RuntimeError("no model"))):
            out = await pm.match_projects_to_repos([{"name": "Unrelated"}], [{"name": "zzz"}])
        assert out.projectsMatched == 0


class _Client:
    def __init__(self, readmes, similar):
        self.readmes, self.similar = readmes, similar

    async def get_repo_readme(self, owner, name):
        return self.readmes.get(name)

    async def search_similar_repos(self, query, limit=5):
        return self.similar


LONG = "x" * 150


class TestReadmeSimilarity:
    async def test_copied_readme(self):
        client = _Client({"mine": LONG, "theirs": LONG}, [{"owner": "o", "name": "theirs", "full_name": "o/theirs"}])
        vectors = np.stack([_unit(1, 0), _unit(1, 0.01)])
        with patch.object(pm, "_embed_texts_bge", new=AsyncMock(return_value=vectors)):
            out = await rs.analyse_readme_similarity([{"owner": {"login": "me"}, "name": "mine"}], client)
        assert out["readmeVerdict"] == "COPIED" and out["readmeMatchedRepo"] == "o/theirs"
        assert out["readmeOriginality"] < 0.1

    async def test_nothing_compared_is_not_available(self):
        short = _Client({"mine": "tiny"}, [])
        out = await rs.analyse_readme_similarity([{"owner": "me", "name": "mine"}], short)
        assert out["readmeVerdict"] == "UNKNOWN" and out["repoDetails"][0]["skipped"]
        assert out["readmeOriginality"] is None and out["readmeSimilarityMax"] is None
        alone = _Client({"mine": LONG}, [{"owner": "me", "name": "mine", "full_name": "me/mine"}])
        out = await rs.analyse_readme_similarity([{"owner": "me", "name": "mine", "full_name": "me/mine"}], alone)
        assert out["repoDetails"][0]["reason"] == "No external repos found for comparison"

    @pytest.mark.parametrize("sim,verdict", [(0.95, "COPIED"), (0.8, "SUSPICIOUS"), (0.5, "ORIGINAL")])
    def test_verdict_bands(self, sim, verdict):
        assert rs._verdict(sim) == verdict


class TestVerdictParser:
    def test_fenced_json(self):
        out = _parse_json('```json\n{"verdict": "COPIED", "reasoning": "same", "confidence": "0.9"}\n```')
        assert out == {"verdict": "COPIED", "reasoning": "same", "confidence": 0.9}

    @pytest.mark.parametrize("text", ["not json", '{"no_verdict": 1}', "[1, 2]", '{"verdict": "X", "confidence": "high"}'])
    def test_rejects(self, text):
        assert _parse_json(text) is None


async def test_worker_refuses_to_start_without_database():
    from app import worker
    with patch.object(worker, "ping_database", new=AsyncMock(return_value=False)), \
            patch.object(worker.task_queue, "start") as start:
        with pytest.raises(SystemExit):
            await worker.main()
    start.assert_not_called()


class _CodeClient:
    """One Python file per repo; the similar repo's tree is ``ref_tree``."""
    def __init__(self, ref_tree=None, rate_limited=False):
        self.ref_tree, self.rate_limited = ref_tree or [], rate_limited

    async def get_repo_info(self, owner, name):
        return None

    async def get_repo_tree(self, owner, name, branch="HEAD"):
        return [{"type": "blob", "path": "app.py", "size": 500}] if name == "mine" else self.ref_tree

    async def get_file_content(self, owner, name, path):
        return "value = compute(total)\n" * 30

    async def search_similar_repos(self, query, limit=5):
        return [{"owner": "o", "name": "theirs", "full_name": "o/theirs"}]


@pytest.mark.parametrize("client,compared", [
    (_CodeClient(rate_limited=True), False),
    (_CodeClient(ref_tree=[]), False),  # the similar repo couldn't be read
    (_CodeClient(ref_tree=[{"type": "blob", "path": "main.go", "size": 500}]), True),  # different layout
    (_CodeClient(ref_tree=[{"type": "blob", "path": "app.py", "size": 500}]), True),
])
async def test_code_originality_only_when_something_was_compared(client, compared):
    from app.services.github_services_v2.analysis import code_similarity as cs
    with patch.object(cs, "_embed_chunks", new=AsyncMock(return_value=np.stack([_unit(1, 0)]))):
        out = await cs.analyse_code_similarity([{"owner": "me", "name": "mine"}], client)
    assert (out["codeOriginality"] is not None) is compared
    assert (out["codeVerdict"] == "UNKNOWN") is not compared
