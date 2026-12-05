"""Backfill for issue #93: unscored role matches stored as 0 become None; real zeros stay."""
import argparse

import pytest
from bson import ObjectId

from scripts.backfill_null_role_match import _positive_int, backfill

ZERO_SKILLS = [{"skill": "Python", "score": 0, "found": False, "match_location": "not_found"}]


async def _setup(db):
    job_a = (await db.jobs.insert_one({"org_id": "org-a", "required_skills": []})).inserted_id
    job_b = (await db.jobs.insert_one({"org_id": "org-b", "required_skills": ["Python"]})).inserted_id
    rows = {
        "unscored_a": (job_a, {"jd_match_score": 0.0, "skill_matches": []}),
        "unscored_int": (job_a, {"jd_match_score": 0, "skill_matches": []}),
        "unscored_b": (job_b, {"jd_match_score": 0.0, "skill_matches": []}),
        "unscored_gone": (ObjectId(), {"jd_match_score": 0.0, "skill_matches": []}),
        "real_zero": (job_b, {"jd_match_score": 0.0, "skill_matches": ZERO_SKILLS}),
        "real_score": (job_b, {"jd_match_score": 7.5, "skill_matches": [{"skill": "Python", "score": 7.5}]}),
        "already_none": (job_a, {"jd_match_score": None, "skill_matches": []}),
        "old_format": (job_b, {"jd_match_score": 0.0}),
    }
    for name, (job, details) in rows.items():
        await db.applications.insert_one({"_id": name, "job_id": str(job), "score_details": details})


async def _scores(db):
    return {a["_id"]: a["score_details"]["jd_match_score"] async for a in db.applications.find({})}


async def test_dry_run_counts_and_changes_nothing(mock_db):
    await _setup(mock_db)
    before = await _scores(mock_db)
    lines = []
    result = await backfill(mock_db, log=lines.append)
    assert await _scores(mock_db) == before
    assert result["matched"] == 4 and result["updated"] == 0 and result["old_format"] == 1
    assert result["per_workspace"] == {"org-a": 2, "org-b": 1, "(job deleted)": 1}
    assert any("Dry run" in line for line in lines)


async def test_apply_only_touches_unscored_and_is_idempotent(mock_db):
    await _setup(mock_db)
    result = await backfill(mock_db, apply=True, batch_size=2, log=lambda _: None)
    assert result["updated"] == 4
    scores = await _scores(mock_db)
    assert all(scores[k] is None for k in ("unscored_a", "unscored_int", "unscored_b", "unscored_gone"))
    assert scores["real_zero"] == 0.0 and scores["real_score"] == 7.5 and scores["old_format"] == 0.0
    again = await backfill(mock_db, apply=True, log=lambda _: None)
    assert again["matched"] == 0 and again["updated"] == 0


async def test_logs_ids_not_candidate_data(mock_db):
    await _setup(mock_db)
    await mock_db.applications.update_one({"_id": "unscored_a"}, {"$set": {"name": "Jane Example"}})
    lines = []
    await backfill(mock_db, apply=True, log=lines.append)
    assert "Jane Example" not in "\n".join(lines) and "unscored_a" in "\n".join(lines)


class _Recorder:
    """Wraps db.applications: records reads/writes in order; can re-score a row just before a write."""

    def __init__(self, db, rescore=None):
        self._db, self.events, self._rescore = db, [], rescore
        self.applications = self

    def __getattr__(self, name):
        if name in ("find", "update_many"):
            return object.__getattribute__(self, "_" + name)
        if name == "count_documents":
            return self._db.applications.count_documents
        return getattr(self._db, name)

    def _find(self, *args, **kwargs):
        cursor = self._db.applications.find(*args, **kwargs)
        rec = self

        class _Cursor:
            def batch_size(self, n):
                cursor.batch_size(n)
                return self

            async def __aiter__(self):
                async for doc in cursor:
                    rec.events.append("read")
                    yield doc

        return _Cursor()

    async def _update_many(self, filt, update):
        self.events.append("write")
        if self._rescore:
            await self._db.applications.update_one(
                {"_id": self._rescore}, {"$set": {"score_details.skill_matches": ZERO_SKILLS}})
            self._rescore = None
        return await self._db.applications.update_many(filt, update)


async def test_streams_scan_writes_before_reading_everything(mock_db):
    await _setup(mock_db)
    rec = _Recorder(mock_db)
    result = await backfill(rec, apply=True, batch_size=2, log=lambda _: None)
    assert result["updated"] == 4
    # 4 matches, batch 2: the first write comes after 2 reads, not after all 4
    assert rec.events == ["read", "read", "write", "read", "read", "write"]


async def test_reports_attempted_vs_updated_when_row_changed_since_read(mock_db):
    await _setup(mock_db)
    lines = []
    rec = _Recorder(mock_db, rescore="unscored_a")
    result = await backfill(rec, apply=True, log=lines.append)
    assert result["matched"] == 4 and result["updated"] == 3
    text = "\n".join(lines)
    assert "attempted 4, updated 3, skipped 1" in text
    assert "attempted ids:" in text and "Done: 3 of 4" in text
    assert (await _scores(mock_db))["unscored_a"] == 0.0


async def test_rejects_non_positive_batch_size(mock_db):
    for bad in (0, -1):
        with pytest.raises(ValueError):
            await backfill(mock_db, batch_size=bad)
        with pytest.raises(argparse.ArgumentTypeError):
            _positive_int(str(bad))
