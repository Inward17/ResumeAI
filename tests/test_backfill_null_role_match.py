"""Backfill for issue #93: unscored role matches stored as 0 become None; real zeros stay."""
from bson import ObjectId

from scripts.backfill_null_role_match import backfill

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
