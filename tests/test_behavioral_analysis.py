"""Unit tests for github_services_v2.analysis.behavioral_analysis (Issue #216)."""
from unittest.mock import AsyncMock, MagicMock

from app.services.github_services_v2.analysis.behavioral_analysis import (
    _detect_oss_contributions,
    _extract_commit_stats,
    analyse_behavior,
    compute_behavioral_authenticity,
    compute_burst_risk,
    compute_commit_consistency,
    compute_file_diversity,
    compute_message_quality,
    compute_oss_score,
)


def test_pure_behavioral_formulas_boundaries():
    assert compute_commit_consistency(0, 0) == 0.0
    assert compute_commit_consistency(10, 5) == 1.0
    assert compute_commit_consistency(10, 1) == 0.2

    assert compute_burst_risk(0, 0) == 0.0
    assert compute_burst_risk(8, 10) == 0.8

    assert compute_message_quality(0, 0, 0.0) == 0.0
    assert compute_message_quality(10, 10, 40.0) == 1.0

    assert compute_file_diversity(0, 0) == 0.0
    assert compute_file_diversity(1, 10) == 0.0
    assert compute_file_diversity(5, 10) == 1.0
    assert 0.0 < compute_file_diversity(3, 10) < 1.0

    assert compute_behavioral_authenticity(1.0, 0.0, 1.0, 1.0) == 1.0
    assert compute_behavioral_authenticity(0.0, 1.0, 0.0, 0.0) == 0.0

    assert compute_oss_score(0) == 0.0
    assert compute_oss_score(2) == 0.5
    assert compute_oss_score(3) == 1.0


def test_extract_commit_stats_empty_and_malformed_dates():
    assert _extract_commit_stats([])["total_commits"] == 0
    commits = [
        {"commit": {"author": {"date": "2026-01-01T10:00:00Z"}, "message": "Add login flow"}},
        {"commit": {"author": {"date": "not-a-date"}, "message": "Add login flow"}},
        {"commit": {"author": {"date": "2026-01-02T12:00:00Z"}, "message": "Fix retry backoff"}, "files": [{"filename": "a.py"}, {"filename": "b.py"}]},
    ]
    stats = _extract_commit_stats(commits)
    assert stats["total_commits"] == 3
    assert stats["unique_days"] == 2
    assert stats["commits_in_top_2_days"] == 2
    assert stats["unique_messages"] == 2
    assert stats["unique_files_touched"] == 2


async def test_analyse_behavior_enriches_commits_and_detects_oss():
    client = MagicMock()
    client.get_repo_commits_all_branches = AsyncMock(return_value=[
        {"sha": "abc123", "commit": {"author": {"date": "2026-02-01T10:00:00Z"}, "message": "Implement feature A with tests"}},
        {"sha": "", "commit": {"author": {"date": "2026-02-03T10:00:00Z"}, "message": "Refactor service helpers"}},
    ])
    client.get_commit_detail = AsyncMock(return_value={"files": [{"filename": "app.py"}, {"filename": "tests.py"}]})
    client.get_repo_info = AsyncMock(return_value={"parent": {"owner": {"login": "upstream-org"}, "name": "lib"}})
    client.get_repo_commits = AsyncMock(return_value=[{"sha": "ext1"}])

    repos = [{"owner": {"login": "dev"}, "name": "my-app"}]
    all_repos = [
        {"owner": {"login": "dev"}, "name": "lib-fork", "fork": True, "pushed_at": "2026-02-05T00:00:00Z"},
        {"owner": {"login": "other-org"}, "name": "tool", "fork": False, "pushed_at": "2026-02-04T00:00:00Z"},
    ]
    result = await analyse_behavior(repos, "dev", all_repos, client)
    assert result.commitConsistency == 1.0
    assert result.fileDiversity == 1.0
    assert result.ossContributionScore == 0.5
    assert result.ossDetails["external_contributions"] == 2
    assert result.ossDetails["distinct_external_orgs"] == 2


async def test_detect_oss_skips_self_owned_parent_and_duplicates():
    client = MagicMock()
    client.get_repo_info = AsyncMock(return_value={"parent": {"owner": {"login": "dev"}, "name": "self"}})
    client.get_repo_commits = AsyncMock(return_value=[])
    all_repos = [
        {"owner": {"login": "dev"}, "name": "self-fork", "fork": True, "pushed_at": "2026-02-02"},
        {"owner": {"login": "org1"}, "name": "dup", "fork": False, "pushed_at": "2026-02-01"},
        {"owner": {"login": "org1"}, "name": "dup", "fork": False, "pushed_at": "2026-02-01"},
    ]
    oss = await _detect_oss_contributions("dev", all_repos, client)
    assert oss == {"external_contributions": 0, "distinct_external_orgs": 0, "external_org_list": []}
    assert client.get_repo_commits.await_count == 1
