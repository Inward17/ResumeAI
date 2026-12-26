"""
Tests for resume routes — upload, candidates, helper functions.
"""
import pytest
from unittest.mock import patch, AsyncMock, MagicMock
from io import BytesIO
from datetime import datetime, timedelta

from tests.conftest import create_owned_job


# ============================================================================
# Helper function tests (pure, no mocking needed)
# ============================================================================
class TestExtractGithubUsername:
    def setup_method(self):
        from app.services.resume_pipeline import extract_github_username
        self.extract = extract_github_username

    def test_full_url(self):
        assert self.extract("https://github.com/janedoe") == "janedoe"

    def test_url_with_trailing_slash(self):
        assert self.extract("https://github.com/janedoe/") == "janedoe"

    def test_plain_username(self):
        assert self.extract("janedoe") == "janedoe"

    def test_empty(self):
        assert self.extract("") is None
        assert self.extract(None) is None

    def test_url_without_https(self):
        assert self.extract("github.com/janedoe") == "janedoe"


class TestExtractLinkedinUrl:
    def setup_method(self):
        from app.services.resume_pipeline import extract_linkedin_url
        self.extract = extract_linkedin_url

    def test_full_url(self):
        result = self.extract("https://linkedin.com/in/janedoe")
        assert result == "https://linkedin.com/in/janedoe"

    def test_without_protocol(self):
        result = self.extract("linkedin.com/in/janedoe")
        assert result == "https://linkedin.com/in/janedoe"

    def test_username_only(self):
        result = self.extract("janedoe")
        assert result == "https://linkedin.com/in/janedoe"

    def test_empty(self):
        assert self.extract("") is None
        assert self.extract(None) is None


# ============================================================================
# Upload route tests
# ============================================================================
class TestUploadResumes:
    async def test_upload_valid_file(self, client, mock_db, owned_job_id):
        """Valid PDF upload should be accepted."""
        files = [("files", ("resume.pdf", b"%PDF-1.4 fake", "application/pdf"))]
        resp = await client.post(f"/api/v1/jobs/{owned_job_id}/upload", files=files)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "accepted"
        assert len(data["saved"]) == 1
        assert "candidate_id" in data["saved"][0]

    async def test_files_are_saved_in_parallel_up_to_the_cap(self, client, owned_job_id, mock_db):
        import asyncio
        from app.routes import resume as resume_routes
        from app.services import upload_store
        running = peak = 0
        stored = []

        async def slow_save(name, content):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.01)
            stored.append((name, content))
            running -= 1

        files = [("files", (f"r{i}.txt", f"resume {i}".encode(), "text/plain")) for i in range(7)]
        with patch.object(upload_store, "save", slow_save):
            resp = await client.post(f"/api/v1/jobs/{owned_job_id}/upload", files=files)
        assert resp.status_code == 200
        saved = resp.json()["saved"]
        assert sorted(n for n, _ in stored) == sorted(s["stored_as"] for s in saved)
        # Each stored name keeps its own file's bytes
        assert all(c == f"resume {n.split('_r')[-1].split('.')[0]}".encode() for n, c in stored)
        assert 1 < peak <= resume_routes.UPLOAD_SAVE_CONCURRENCY
        assert await mock_db.tasks.count_documents({"job_id": owned_job_id}) == 7

    async def test_failed_save_removes_stored_files_and_refunds(self, client, owned_job_id, mock_db):
        from app.services import upload_store
        stored, deleted = [], []
        calls = 0

        async def flaky_save(name, content):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise RuntimeError("database write failed")
            stored.append(name)

        async def record_delete(name, directory):
            deleted.append(name)

        files = [("files", (f"r{i}.txt", b"resume", "text/plain")) for i in range(5)]
        with patch.object(upload_store, "save", flaky_save), patch.object(upload_store, "delete", record_delete):
            resp = await client.post(f"/api/v1/jobs/{owned_job_id}/upload", files=files)
        assert resp.status_code == 503
        assert len(stored) == 4 and set(stored) <= set(deleted)  # every save settled, every stored file removed
        assert await mock_db.tasks.count_documents({"job_id": owned_job_id}) == 0
        quota = await mock_db.usage_quotas.find_one({"kind": "resume_upload"})
        assert quota is None or quota["count"] == 0

    async def test_failed_queueing_removes_stored_files_and_refunds(self, client, owned_job_id, mock_db):
        from app.services import upload_store
        deleted = []

        async def record_delete(name, directory):
            deleted.append(name)

        async def failing_insert(collection, docs, *args, **kwargs):
            await collection.insert_one(dict(docs[0]))  # one got in before the failure
            raise RuntimeError("database write failed")

        files = [("files", (f"r{i}.txt", b"resume", "text/plain")) for i in range(3)]
        with patch.object(upload_store, "delete", record_delete), \
                patch.object(type(mock_db.tasks), "insert_many", failing_insert):
            resp = await client.post(f"/api/v1/jobs/{owned_job_id}/upload", files=files)
        assert resp.status_code == 503
        assert len(deleted) == 3
        assert await mock_db.tasks.count_documents({"job_id": owned_job_id}) == 0
        quota = await mock_db.usage_quotas.find_one({"kind": "resume_upload"})
        assert quota is None or quota["count"] == 0

    async def test_upload_txt_file(self, client, owned_job_id):
        files = [("files", ("resume.txt", b"Plain text resume content", "text/plain"))]
        resp = await client.post(f"/api/v1/jobs/{owned_job_id}/upload", files=files)
        assert resp.status_code == 200

    async def test_upload_unsupported_extension(self, client, owned_job_id):
        files = [("files", ("resume.xyz", b"content", "application/octet-stream"))]
        resp = await client.post(f"/api/v1/jobs/{owned_job_id}/upload", files=files)
        assert resp.status_code == 400

    async def test_upload_unsupported_file_is_left_out(self, client, mock_db, owned_job_id):
        """A bad file is reported; the valid files of the batch are still queued."""
        files = [
            ("files", ("good.pdf", b"%PDF-1.4", "application/pdf")),
            ("files", ("bad.xyz", b"content", "application/octet-stream")),
        ]
        resp = await client.post(f"/api/v1/jobs/{owned_job_id}/upload", files=files)
        assert resp.status_code == 200 and resp.json()["skipped"] == [{"filename": "bad.xyz", "reason": "Unsupported file type: xyz"}]
        assert await mock_db.tasks.count_documents({}) == 1

    async def test_upload_multiple_files(self, client, mock_db, owned_job_id):
        files = [
            ("files", ("resume1.pdf", b"%PDF-1.4", "application/pdf")),
            ("files", ("resume2.docx", b"PKdocx", "application/vnd.openxmlformats")),
        ]
        resp = await client.post(f"/api/v1/jobs/{owned_job_id}/upload", files=files)
        assert resp.status_code == 200
        assert len(resp.json()["saved"]) == 2
        assert await mock_db.tasks.count_documents({"job_id": owned_job_id, "status": "queued"}) == 2

    async def test_upload_large_batch_is_queued(self, client, mock_db, owned_job_id):
        """A full batch (MAX_FILES_PER_UPLOAD) in one request is all queued."""
        files = [("files", (f"resume{i}.txt", b"resume text", "text/plain")) for i in range(50)]
        resp = await client.post(f"/api/v1/jobs/{owned_job_id}/upload", files=files)
        assert resp.status_code == 200
        assert len(resp.json()["saved"]) == 50
        assert await mock_db.tasks.count_documents({"job_id": owned_job_id, "status": "queued"}) == 50

    async def test_upload_to_other_users_job_is_404(self, client, mock_db):
        other_job = await create_owned_job(mock_db, owner_uid="someone-else")
        files = [("files", ("resume.pdf", b"pdf", "application/pdf"))]
        resp = await client.post(f"/api/v1/jobs/{other_job}/upload", files=files)
        assert resp.status_code == 404
        assert await mock_db.tasks.count_documents({}) == 0


class TestJobTasks:
    async def test_task_progress_counts(self, client, mock_db, owned_job_id):
        now = datetime.utcnow().replace(microsecond=123000)
        for i, status in enumerate(["queued", "processing", "verifying", "done", "done", "failed", "verification_failed"]):
            await mock_db.tasks.insert_one({
                "task_id": f"t{i}", "job_id": owned_job_id, "status": status,
                "original_filename": f"r{i}.pdf", "created_at": now,
            })
        resp = await client.get(f"/api/v1/jobs/{owned_job_id}/tasks")
        assert resp.status_code == 200
        counts = resp.json()["counts"]
        assert counts == {"queued": 1, "processing": 2, "done": 3, "failed": 1, "total": 7}
        assert len(resp.json()["tasks"]) == 7

    async def test_progress_is_never_cached_by_the_browser(self, client, mock_db, owned_job_id):
        # Resume file names often carry the candidate's name
        await mock_db.tasks.insert_one({"task_id": "t1", "job_id": owned_job_id, "status": "queued",
                                        "original_filename": "r1.pdf", "created_at": datetime.utcnow()})
        r = await client.get(f"/api/v1/jobs/{owned_job_id}/tasks")
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store" and "etag" not in r.headers
        assert r.json()["counts"]["queued"] == 1

    async def test_waiting_letter_expiry_only_runs_when_one_waits(self, client, mock_db, owned_job_id):
        from app.services import cover_letter_service as cl
        url = f"/api/v1/jobs/{owned_job_id}/tasks"
        with patch.object(cl, "expire_waiting_letters", AsyncMock()) as expire:
            await client.get(url)
            expire.assert_not_called()
        old = datetime.utcnow() - timedelta(minutes=10)
        await mock_db.tasks.insert_one({"task_id": "l1", "job_id": owned_job_id, "status": cl.PENDING,
                                        "original_filename": "letter.txt", "created_at": old})
        body = (await client.get(url)).json()
        # Nothing in flight: the stranded letter is released and counted as unpaired
        assert body["unpaired_cover_letters"] == 1 and body["counts"]["done"] == 1

    async def test_tasks_empty_skips_blind_check_and_serializes_datetimes(self, client, mock_db, owned_job_id):
        from app import database
        from app.services import blind
        from pymongo import ASCENDING, DESCENDING

        index_keys = [(col, keys) for col, keys, _ in database._INDEXES]
        assert ("tasks", [("job_id", ASCENDING), ("status", ASCENDING), ("type", ASCENDING)]) in index_keys
        assert ("tasks", [("job_id", ASCENDING), ("type", ASCENDING), ("created_at", DESCENDING)]) in index_keys

        with patch.object(blind, "hidden_pairs", AsyncMock()) as hidden:
            r = await client.get(f"/api/v1/jobs/{owned_job_id}/tasks")
            assert r.status_code == 200
            hidden.assert_not_called()

        now = datetime.utcnow().replace(microsecond=123000)
        await mock_db.tasks.insert_one({
            "task_id": "t-iso", "job_id": owned_job_id, "status": "done",
            "original_filename": "cv.pdf", "created_at": now, "completed_at": now,
        })
        r = await client.get(f"/api/v1/jobs/{owned_job_id}/tasks")
        assert r.status_code == 200
        task_item = r.json()["tasks"][0]
        assert task_item["created_at"] == now.isoformat()
        assert task_item["completed_at"] == now.isoformat()


# ============================================================================
# Candidates route tests
# ============================================================================
class TestGetJobCandidates:
    async def test_no_candidates(self, client, owned_job_id):
        resp = await client.get(f"/api/v1/jobs/{owned_job_id}/candidates")
        assert resp.status_code == 200
        data = resp.json()
        assert data["job_id"] == owned_job_id
        assert data["candidates"] == []

    async def test_more_than_100_candidates_returned(self, client, mock_db, owned_job_id):
        """The list used to be silently capped at 100 applications."""
        for i in range(150):
            cid = f"bulk-{i}"
            await mock_db.candidates.insert_one({
                "candidate_id": cid,
                "parsed": {"personal_info": {"full_name": f"C{i}", "phone_number": f"+1 {i}"}},
            })
            await mock_db.applications.insert_one({
                "candidate_id": cid, "job_id": owned_job_id, "status": "Under Review",
                "application_date": datetime.utcnow(), "score_details": {},
            })
        resp = await client.get(f"/api/v1/jobs/{owned_job_id}/candidates")
        assert resp.status_code == 200
        candidates = resp.json()["candidates"]
        assert len(candidates) == 150
        assert candidates[0]["phone"].startswith("+1 ")

    async def test_other_users_job_is_404(self, client, mock_db):
        other_job = await create_owned_job(mock_db, owner_uid="someone-else")
        resp = await client.get(f"/api/v1/jobs/{other_job}/candidates")
        assert resp.status_code == 404

    async def test_with_candidates(self, client, mock_db, sample_parsed_resume, owned_job_id):
        """Insert application + candidate data, then query."""
        await mock_db.applications.delete_many({})
        await mock_db.candidates.delete_many({})
        candidate_id = "cand-001"

        # The route reads personal_info.name, so add that key
        parsed = dict(sample_parsed_resume)
        parsed["personal_info"] = dict(parsed["personal_info"])
        parsed["personal_info"]["name"] = parsed["personal_info"]["full_name"]

        # Insert candidate
        await mock_db.candidates.insert_one({
            "candidate_id": candidate_id,
            "parsed": parsed,
            "filename": "resume.pdf",
        })

        # Insert application
        await mock_db.applications.insert_one({
            "candidate_id": candidate_id,
            "job_id": owned_job_id,
            "status": "Under Review",
            "application_date": datetime.utcnow(),
            "score_details": {
                "overall_score": 80,
                "skills_match_score": 40,
                "experience_match_score": 25,
                "verification_bonus": 5,
            },
        })

        resp = await client.get(f"/api/v1/jobs/{owned_job_id}/candidates")
        assert resp.status_code == 200
        candidates = resp.json()["candidates"]
        assert len(candidates) == 1
        assert candidates[0]["name"] == "Jane Doe"
        assert candidates[0]["status"] == "Under Review"
        assert candidates[0]["score_details"]["overall_score"] == 80


# ============================================================================
# _create_application tests
# ============================================================================
class TestCreateApplication:
    async def test_real_skill_scoring_creates_application(self, mock_db, owned_job_id):
        """Runs the real (unmocked) skill-scoring pipeline. A signature mismatch here
        once made every application fail silently, so no candidate ever appeared."""
        from app.services.resume_pipeline import _create_application
        from bson import ObjectId
        await mock_db.jobs.update_one(
            {"_id": ObjectId(owned_job_id)},
            {"$set": {"required_skills": ["Python"], "preferred_skills": ["Docker"]}},
        )
        await mock_db.candidates.insert_one({
            "candidate_id": "real-score", "parsed": {"skills": "Python, Docker", "experience": ["Backend dev"]},
        })
        with patch("app.services.embedding_service.generate_embedding", return_value=[0.1] * 384):
            await _create_application(
                "real-score", owned_job_id,
                verification_data={"matchScore": {"overallCredibility": 60}},
            )
        app = await mock_db.applications.find_one({"candidate_id": "real-score"})
        assert app is not None
        scored = {s["skill"] for s in app["score_details"]["skill_matches"]}
        assert scored == {"Python", "Docker"}

    async def test_create_with_verification_data(self, mock_db):
        from app.services.resume_pipeline import _create_application
        from bson import ObjectId

        candidate_id = "cand-002"
        job_id = "a" * 24  # valid 24-char hex ObjectId

        # Insert candidate so db.candidates.find_one succeeds
        await mock_db.candidates.insert_one({
            "candidate_id": candidate_id,
            "parsed": {"skills": "Python", "experience": [], "projects": []},
        })
        # Insert job so db.jobs.find_one succeeds
        await mock_db.jobs.insert_one({
            "_id": ObjectId(job_id),
            "required_skills": ["Python"],
        })
        # Insert verification data
        await mock_db.verification_data.insert_one({
            "candidateId": candidate_id,
            "verificationStatus": {
                "github": "verified",
                "linkedin": "verified",
                "webCheck": "unverified",
            },
            "matchScore": {
                "overallCredibility": 85,
                "skillsMatch": 42,
                "experienceMatch": 28,
            },
        })

        mock_scoring = {"skill_scores": [], "jd_match_score": 5.0}
        with patch("app.routes.resume.db", mock_db), \
             patch("app.services.resume_pipeline.run_unified_skill_scoring",
                   new_callable=AsyncMock, return_value=mock_scoring):
            await _create_application(candidate_id, job_id)

        app_doc = await mock_db.applications.find_one({"candidate_id": candidate_id})
        assert app_doc is not None
        assert app_doc["job_id"] == job_id
        assert app_doc["score_details"]["verification_bonus"] == 10  # github + linkedin

    async def test_create_without_verification_data(self, mock_db):
        from app.services.resume_pipeline import _create_application
        from bson import ObjectId

        candidate_id = "cand-003"
        job_id = "b" * 24  # valid 24-char hex ObjectId

        # Insert candidate + job so queries succeed
        await mock_db.candidates.insert_one({
            "candidate_id": candidate_id,
            "parsed": {"skills": "", "experience": [], "projects": []},
        })
        await mock_db.jobs.insert_one({
            "_id": ObjectId(job_id),
            "required_skills": [],
        })

        mock_scoring = {"skill_scores": [], "jd_match_score": 0.0}
        with patch("app.routes.resume.db", mock_db), \
             patch("app.services.resume_pipeline.run_unified_skill_scoring",
                   new_callable=AsyncMock, return_value=mock_scoring):
            await _create_application(candidate_id, job_id)

        app_doc = await mock_db.applications.find_one({"candidate_id": candidate_id})
        assert app_doc is not None
        assert app_doc["score_details"]["verification_bonus"] == 0

