"""Editable scoring weights: the maths, who may change them, and that a job is always scored by one set of rules."""
import copy
from unittest.mock import AsyncMock, patch

import pytest
from bson import ObjectId

from app.services import resume_pipeline, scoring
from app.services.embedding_service import EmbeddingUnavailable
from app.services.skill_matching.evidence_scorer import SECTION_WEIGHTS, score_skill
from tests.conftest import TEST_USER_UID

CUSTOM = {"role_match": {"github": 0, "experience": 60, "projects": 30, "skills": 10},
          "credibility": {"github": 20, "linkedin": 30, "web": 50}}
VERIFICATION = {"candidateId": "c1", "verificationStatus": {"github": "verified", "linkedin": "verified"},
                "githubData": {"success": True, "score": 90},
                "webSearchData": {"results": [{"experience": {"average_score": 40}}, {"education": {"average_score": 20}}]},
                "matchScore": {"skillsMatch": 90, "linkedinMatch": 60, "experienceMatch": 40, "overallCredibility": 66.0,
                               "sourcesUsed": ["github", "linkedin", "webCheck"]}}


@pytest.fixture()
async def org_id(mock_db, client):
    return (await client.get("/api/org")).json()["id"]


@pytest.fixture(autouse=True)
def _embeddings():
    """Every text gets the same vector pointing away from skills, so only literal mentions count."""
    vector = lambda text: [1.0, 0.0] if text.startswith("candidate with") else [0.0, 1.0]
    with patch("app.services.embedding_service.generate_embedding", side_effect=vector) as gen, \
         patch("app.routes.scoring_routes.generate_embedding", gen):
        yield gen


async def add_job(db, org_id, **extra):
    return str((await db.jobs.insert_one({"job_title": "Engineer", "org_id": org_id, "owner_uid": TEST_USER_UID, "is_active": True,
                                          "required_skills": ["Python"], "preferred_skills": [], **extra})).inserted_id)


async def add_candidate(db, job_id, cid="c1", verification=VERIFICATION, **parsed):
    await db.candidates.insert_one({"candidate_id": cid, "parsed": {"experience": ["Engineer at X, wrote Python"], "skills": "Go", **parsed}})
    if verification:
        await db.verification_data.insert_one({**copy.deepcopy(verification), "candidateId": cid})
    return await resume_pipeline._create_application(cid, job_id)


async def details(db, job_id, cid="c1"):
    return (await db.applications.find_one({"job_id": job_id, "candidate_id": cid}))["score_details"]


async def rescore(client, job_id):
    total, after = 0, None
    while True:
        r = await client.post(f"/api/jobs/{job_id}/rescore", params={"after": after} if after else {})
        assert r.status_code == 200, r.text
        total += r.json()["rescored"]
        after = r.json()["next"]
        if not after:
            return total


# ── The maths ────────────────────────────────────────────────────────────

def test_defaults_are_todays_weights():
    assert {k: v / 100 for k, v in scoring.DEFAULTS["role_match"].items()} == SECTION_WEIGHTS
    assert scoring.ScoringWeights(**scoring.DEFAULTS).model_dump() == scoring.DEFAULTS
    assert scoring.weigh_match_score(VERIFICATION, scoring.DEFAULTS["credibility"]) == VERIFICATION["matchScore"]


def test_credibility():
    default = scoring.DEFAULTS["credibility"]
    assert scoring.credibility({"github": 90, "linkedin": 60, "webCheck": 30}, default) == (66.0, ["github", "linkedin", "webCheck"])
    assert scoring.credibility({"github": 90, "linkedin": None}, default) == (90.0, ["github"])
    assert scoring.credibility({}, default) == (None, [])
    # Checked but worth nothing here: not available, never 0
    assert scoring.credibility({"github": 90}, {"github": 0, "linkedin": 50, "web": 50}) == (None, [])


def test_credibility_is_reweighed_from_the_stored_checks():
    out = scoring.weigh_match_score(VERIFICATION, CUSTOM["credibility"])
    assert out["overallCredibility"] == 90 * .2 + 60 * .3 + 30 * .5 and out["experienceMatch"] == 40
    assert scoring.weigh_match_score(None, CUSTOM["credibility"]) == {}
    # A result from before the sources were stored keeps its score
    assert scoring.weigh_match_score({"matchScore": {"overallCredibility": 70}}, CUSTOM["credibility"]) == {"overallCredibility": 70}


async def test_a_section_with_no_weight_is_ignored():
    embeddings = {"github": [0.0, 1.0], "experience": [0.0, 1.0]}
    texts = {"github": "Python", "experience": "Java"}
    weights = {"github": 0.0, "experience": 1.0, "projects": 0.0, "skills": 0.0}
    assert (await score_skill("Python", embeddings, texts, weights))["score"] == 0
    assert (await score_skill("Python", embeddings, texts))["score"] > 3
    # Nothing that counts is in the resume
    assert (await score_skill("Python", {"github": [0.0, 1.0]}, texts, weights))["score"] == 0


# ── Settings ─────────────────────────────────────────────────────────────

async def test_save_and_read(client, mock_db, org_id):
    first = (await client.get("/api/org/scoring")).json()
    assert first["weights"] == first["defaults"] == scoring.DEFAULTS and first["can_manage"] and first["jobs"] == []
    assert (await client.put("/api/org/scoring", json=CUSTOM)).status_code == 200
    assert (await client.get("/api/org/scoring")).json()["weights"] == CUSTOM
    event = await mock_db.audit_events.find_one({"action": "scoring.updated"})
    assert event["details"] == {"from": scoring.DEFAULTS, "to": CUSTOM}


@pytest.mark.parametrize("change", [
    {"github": 10}, {"github": -10, "experience": 70}, {"github": 0.5, "experience": 59.5}, {"extra": 0}, {"github": None}])
async def test_bad_weights_are_refused(client, mock_db, org_id, change):
    body = copy.deepcopy(CUSTOM)
    body["role_match"].update(change)
    assert (await client.put("/api/org/scoring", json=body)).status_code == 422
    assert await scoring.for_org(org_id) == scoring.DEFAULTS


async def test_only_owners_and_admins(client, mock_db, org_id):
    job_id = await add_job(mock_db, org_id)
    await client.put("/api/org/scoring", json=CUSTOM)
    await mock_db.org_members.update_one({"org_id": org_id}, {"$set": {"role": "member"}})
    seen = (await client.get("/api/org/scoring")).json()
    assert seen["weights"] == CUSTOM and not seen["can_manage"] and seen["jobs"] == []
    assert (await client.put("/api/org/scoring", json=scoring.DEFAULTS)).status_code == 403
    assert (await client.post(f"/api/jobs/{job_id}/rescore")).status_code == 403


async def test_api_keys_are_refused(client, mock_db, org_id, test_user):
    test_user.provider, test_user.org_id = "api_key", org_id
    job_id = await add_job(mock_db, org_id)
    for call in (client.get("/api/org/scoring"), client.put("/api/org/scoring", json=CUSTOM), client.post(f"/api/jobs/{job_id}/rescore")):
        assert (await call).status_code == 403


async def test_another_workspaces_job(client, mock_db, org_id):
    job_id = await add_job(mock_db, str(ObjectId()), owner_uid="someone-else")
    assert (await client.post(f"/api/jobs/{job_id}/rescore")).status_code == 404


# ── One set of rules per job ─────────────────────────────────────────────

async def test_new_jobs_take_the_weights_and_existing_jobs_keep_theirs(client, mock_db, org_id):
    old = await add_job(mock_db, org_id)
    await add_candidate(mock_db, old)
    await client.put("/api/org/scoring", json=CUSTOM)
    await add_candidate(mock_db, old, "c2")  # uploaded after the change, same job
    assert (await details(mock_db, old))["overall_score"] == (await details(mock_db, old, "c2"))["overall_score"] == 66.0
    assert (await details(mock_db, old, "c2"))["weights"] == scoring.DEFAULTS

    with patch("app.routes.job_routes._jd_embedding", AsyncMock(return_value=[])):
        new = (await client.post("/api/jobs", json={"job_title": "T", "job_description": "D", "required_skills": ["Python"]})).json()["id"]
    await add_candidate(mock_db, new, "c3")
    assert (await details(mock_db, new, "c3"))["overall_score"] == 51.0


async def test_rescore(client, mock_db, org_id):
    job_id = await add_job(mock_db, org_id)
    for i in range(23):  # more than two batches
        await add_candidate(mock_db, job_id, f"c{i}")
    await mock_db.applications.update_one({"candidate_id": "c0"}, {"$unset": {"score_details.weights": ""}})  # from before this setting
    await mock_db.applications.update_one({"candidate_id": "c1"}, {"$set": {"status": "Offer", "recruiter_notes": "keep"}})
    before = await details(mock_db, job_id)
    jobs = (await client.put("/api/org/scoring", json=CUSTOM)).json()["jobs"]
    assert [(j["id"], j["candidates"], j["outdated"]) for j in jobs] == [(job_id, 23, 23)]

    assert await rescore(client, job_id) == 23
    after = await details(mock_db, job_id)
    assert after["weights"] == CUSTOM and after["overall_score"] == 51.0 and after["jd_match_score"] != before["jd_match_score"]
    app = await mock_db.applications.find_one({"candidate_id": "c1"})
    assert app["status"] == "Offer" and app["recruiter_notes"] == "keep"
    assert (await client.get("/api/org/scoring")).json()["jobs"] == []
    assert await rescore(client, job_id) == 0
    assert await mock_db.audit_events.count_documents({"action": "job.rescored"}) == 1

    # Back to the defaults gives back the first scores
    await client.put("/api/org/scoring", json=scoring.DEFAULTS)
    await rescore(client, job_id)
    assert await details(mock_db, job_id) == before


async def test_rescore_keeps_not_checked_and_skips_anonymised(client, mock_db, org_id):
    job_id = await add_job(mock_db, org_id)
    await mock_db.candidates.insert_one({"candidate_id": "c1", "parsed": {"experience": ["Python"]}})
    await resume_pipeline._create_application("c1", job_id, not_checked=True)
    gone = {"job_id": job_id, "candidate_id": "c2", "anonymized_at": 1, "score_details": {"overall_score": 5}}
    await mock_db.applications.insert_one(dict(gone))
    await client.put("/api/org/scoring", json=CUSTOM)
    assert await rescore(client, job_id) == 1
    assert (await details(mock_db, job_id))["score_source"] == "not_checked"
    assert (await details(mock_db, job_id, "c2")) == {"overall_score": 5}


async def test_rescore_stops_when_the_model_is_down(client, mock_db, org_id, _embeddings):
    job_id = await add_job(mock_db, org_id)
    await add_candidate(mock_db, job_id)
    before = await details(mock_db, job_id)
    await client.put("/api/org/scoring", json=CUSTOM)
    _embeddings.side_effect = EmbeddingUnavailable("down")
    assert (await client.post(f"/api/jobs/{job_id}/rescore")).status_code == 503
    assert await details(mock_db, job_id) == before
    assert "scoring" not in await mock_db.jobs.find_one({"_id": ObjectId(job_id)})


async def test_a_score_finished_during_a_rescore_uses_the_new_weights(mock_db, org_id):
    job_id = await add_job(mock_db, org_id)
    real = resume_pipeline.run_unified_skill_scoring

    async def job_changes_meanwhile(**kw):
        await mock_db.jobs.update_one({"_id": ObjectId(job_id)}, {"$set": {"scoring": CUSTOM}})
        return await real(**kw)

    with patch("app.services.resume_pipeline.run_unified_skill_scoring", job_changes_meanwhile):
        await add_candidate(mock_db, job_id)
    assert (await details(mock_db, job_id))["weights"] == CUSTOM


async def test_a_rescore_never_replaces_a_newer_result(client, mock_db, org_id):
    job_id = await add_job(mock_db, org_id)
    await add_candidate(mock_db, job_id)
    await client.put("/api/org/scoring", json=CUSTOM)
    real = resume_pipeline.run_unified_skill_scoring

    async def upload_finishes_meanwhile(**kw):
        await mock_db.applications.update_one({"job_id": job_id}, {"$set": {"score_details": {"overall_score": 99, "weights": CUSTOM}}})
        return await real(**kw)

    with patch("app.services.resume_pipeline.run_unified_skill_scoring", upload_finishes_meanwhile):
        assert await rescore(client, job_id) == 0
    assert (await details(mock_db, job_id))["overall_score"] == 99


async def test_a_rescore_overtaken_by_a_verify_run_and_other_weights_keeps_the_newer_result(client, mock_db, org_id):
    """While one re-score runs, the job moves to other weights and a Verify run finishes under them."""
    job_id = await add_job(mock_db, org_id)
    await add_candidate(mock_db, job_id)
    await client.put("/api/org/scoring", json=CUSTOM)
    other = {**CUSTOM, "credibility": {"github": 100, "linkedin": 0, "web": 0}}
    newer, real = {"overall_score": 99, "weights": other}, resume_pipeline.run_unified_skill_scoring

    async def overtaken(**kw):
        await mock_db.jobs.update_one({"_id": ObjectId(job_id)}, {"$set": {"scoring": other}})
        await mock_db.applications.update_one({"job_id": job_id}, {"$set": {"score_details": newer}})
        return await real(**kw)

    with patch("app.services.resume_pipeline.run_unified_skill_scoring", overtaken):
        await client.post(f"/api/jobs/{job_id}/rescore")
    assert await details(mock_db, job_id) == newer


async def test_weights_that_keep_changing_do_not_loop_for_ever(mock_db, org_id):
    job_id = await add_job(mock_db, org_id)
    real, runs = resume_pipeline.run_unified_skill_scoring, []

    async def changes_every_time(**kw):
        runs.append(1)
        github = len(runs)
        await mock_db.jobs.update_one({"_id": ObjectId(job_id)}, {"$set": {"scoring": {
            **CUSTOM, "credibility": {"github": github, "linkedin": 0, "web": 100 - github}}}})
        return await real(**kw)

    with patch("app.services.resume_pipeline.run_unified_skill_scoring", changes_every_time):
        await add_candidate(mock_db, job_id)
    assert len(runs) == 3


async def test_an_outage_never_scores_custom_weights_with_the_keyword_matcher(client, mock_db, org_id, _embeddings):
    """Python is only in the skills list, which counts for nothing here."""
    only_experience = {**CUSTOM, "role_match": {"github": 0, "experience": 100, "projects": 0, "skills": 0}}
    await client.put("/api/org/scoring", json=only_experience)
    job_id = await add_job(mock_db, org_id, scoring=only_experience)
    working = _embeddings.side_effect
    _embeddings.side_effect = EmbeddingUnavailable("down")
    out = await add_candidate(mock_db, job_id, skills="Python", experience=["Cook"])
    assert out["jd_match_score"] is None and "Re-score" in out["score_note"] and out["missing_required_skills"] == []

    # Down again just after a re-score began: reported as failed, the stored score stays
    def fails_after_the_check(text):
        if text != "ready":
            raise EmbeddingUnavailable("down")
        return working(text)
    _embeddings.side_effect = fails_after_the_check
    r = (await client.post(f"/api/jobs/{job_id}/rescore")).json()
    assert (r["rescored"], r["failed"]) == (0, 1) and await details(mock_db, job_id) == out
    _embeddings.side_effect = working
    assert await rescore(client, job_id) == 1
    assert (await details(mock_db, job_id))["jd_match_score"] == 0


async def test_the_keyword_matcher_does_not_undo_custom_weights(mock_db, org_id):
    only_experience = {**CUSTOM, "role_match": {"github": 0, "experience": 100, "projects": 0, "skills": 0}}
    job_id = await add_job(mock_db, org_id, scoring=only_experience)
    out = await add_candidate(mock_db, job_id, skills="Python", experience=["Cook"])
    assert out["jd_match_score"] == 0 and out["missing_required_skills"] == ["Python"]


async def test_sample_job_is_refused(client, mock_db, org_id):
    job_id = await add_job(mock_db, org_id, is_sample=True)
    assert (await client.post(f"/api/jobs/{job_id}/rescore")).status_code == 400


async def test_no_counted_evidence_is_not_available_never_zero(client, mock_db, org_id):
    weights = {**CUSTOM, "role_match": {"github": 100, "experience": 0, "projects": 0, "skills": 0}}
    job_id = await add_job(mock_db, org_id, scoring=weights)
    out = await add_candidate(mock_db, job_id, verification=None, skills="Python")
    assert out["jd_match_score"] is None and out["missing_required_skills"] == [] and out["skill_matches"] == []
    assert "isn't available" in out["score_note"]


async def test_unscored_during_an_outage_is_still_found_after_going_back_to_the_defaults(client, mock_db, org_id, _embeddings):
    job_id = await add_job(mock_db, org_id, scoring=CUSTOM)
    working = _embeddings.side_effect
    _embeddings.side_effect = EmbeddingUnavailable("down")
    assert (await add_candidate(mock_db, job_id))["jd_match_score"] is None
    _embeddings.side_effect = working
    jobs = (await client.get("/api/org/scoring")).json()["jobs"]  # the workspace is on the defaults
    assert [(j["id"], j["outdated"]) for j in jobs] == [(job_id, 1)]
    assert await rescore(client, job_id) == 1
    after = await details(mock_db, job_id)
    assert after["jd_match_score"] is not None and after["weights"] == scoring.DEFAULTS
    assert (await client.get("/api/org/scoring")).json()["jobs"] == []


async def test_a_resume_replaced_during_scoring_is_not_scored_on_the_old_ones_checks(mock_db, org_id):
    """Weights change while a resume is scored, and a replacement upload lands before the retry reads the application."""
    job_id = await add_job(mock_db, org_id)
    old = {**copy.deepcopy(VERIFICATION), "resumeVersion": "v1"}
    await mock_db.candidates.insert_one({"candidate_id": "c1", "parsed": {"experience": ["Engineer at X, wrote Python"], "skills": "Go"}})
    await mock_db.verification_data.insert_one(dict(old))
    real, saved = resume_pipeline.run_unified_skill_scoring, mock_db.jobs.find_one
    first = {"parsed": {"experience": ["Engineer at X, wrote Python"], "skills": "Go"}, "resume_version": "v1"}
    second = {**first, "resume_version": "v2"}

    async def job_changes_meanwhile(**kw):
        await mock_db.jobs.update_one({"_id": ObjectId(job_id)}, {"$set": {"scoring": CUSTOM}})
        return await real(**kw)

    async def replaced_after_the_first_write(query, *args, **kw):
        if args == ({"scoring": 1},):  # read right after the score is saved
            await mock_db.applications.update_one({"job_id": job_id}, {"$set": {"resume": second}})
        return await saved(query, *args, **kw)

    with patch("app.services.resume_pipeline.run_unified_skill_scoring", job_changes_meanwhile), \
         patch.object(mock_db.jobs, "find_one", replaced_after_the_first_write):
        await resume_pipeline._create_application("c1", job_id, old, resume=first)
    now = await details(mock_db, job_id)
    assert now["weights"] == CUSTOM and now["score_source"] == "unverified"
