"""Locust load-test suite for ResumeAI backend endpoints.

Run headless against an isolated local test server:
    locust -f tests/load/locustfile.py --headless -H http://127.0.0.1:8011 -u 50 -r 10 -t 30s --only-summary
"""
import os
import threading
import uuid

from locust import HttpUser, between, task

_lock = threading.Lock()
_state = {"read_job_id": None, "upload_job_id": None}

SAMPLE_RESUME = (
    b"Jane Doe\n"
    b"Senior Backend Engineer\n"
    b"Skills: Python, FastAPI, MongoDB, Docker, Redis\n"
    b"Experience: 6 years building distributed APIs.\n"
)


def _auth_headers() -> dict:
    headers = {}
    token = os.getenv("LOADTEST_AUTH_TOKEN", "")
    api_key = os.getenv("LOADTEST_API_KEY", "")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if api_key:
        headers["X-API-Key"] = api_key
    return headers


def _ensure_jobs(client):
    if _state["read_job_id"] and _state["upload_job_id"]:
        return _state["read_job_id"], _state["upload_job_id"]
    with _lock:
        if _state["read_job_id"] and _state["upload_job_id"]:
            return _state["read_job_id"], _state["upload_job_id"]
        headers = _auth_headers()
        r_sample = client.post("/api/onboarding/sample", headers=headers, name="setup_sample_job")
        if r_sample.status_code in (200, 201):
            body = r_sample.json()
            _state["read_job_id"] = body.get("job_id") or (body.get("job") or {}).get("job_id")

        r_job = client.post(
            "/api/jobs",
            headers=headers,
            json={
                "job_title": "Locust Load Test Engineer",
                "job_description": "Build scalable Python, FastAPI, and MongoDB services.",
                "required_skills": ["Python", "FastAPI", "MongoDB"],
                "preferred_skills": ["Docker", "Redis"],
            },
            name="setup_upload_job",
        )
        if r_job.status_code in (200, 201):
            body = r_job.json()
            _state["upload_job_id"] = body.get("job_id") or body.get("id") or body.get("_id")

        if not _state["read_job_id"]:
            _state["read_job_id"] = _state["upload_job_id"]
        return _state["read_job_id"], _state["upload_job_id"]


class RecruiterUser(HttpUser):
    weight = 5
    wait_time = between(0.15, 0.35)

    def on_start(self):
        self.headers = _auth_headers()
        self.read_job_id, self.upload_job_id = _ensure_jobs(self.client)

    @task(2)
    def health(self):
        self.client.get("/health", name="GET /health")

    @task(2)
    def list_jobs(self):
        self.client.get("/api/jobs", headers=self.headers, name="GET /api/jobs")

    @task(3)
    def list_candidates(self):
        self.client.get(
            f"/api/v1/jobs/{self.read_job_id}/candidates",
            headers=self.headers,
            name="GET /api/v1/jobs/{id}/candidates",
        )

    @task(3)
    def poll_tasks(self):
        self.client.get(
            f"/api/v1/jobs/{self.upload_job_id}/tasks",
            headers=self.headers,
            name="GET /api/v1/jobs/{id}/tasks",
        )

    @task(2)
    def reports_overview(self):
        self.client.get("/api/reports/overview", headers=self.headers, name="GET /api/reports/overview")


class UploadUser(HttpUser):
    weight = 1
    wait_time = between(0.25, 0.5)

    def on_start(self):
        self.headers = _auth_headers()
        self.read_job_id, self.upload_job_id = _ensure_jobs(self.client)

    @task(2)
    def upload_and_poll(self):
        fname = f"locust_{uuid.uuid4().hex[:8]}.txt"
        with self.client.post(
            f"/api/v1/jobs/{self.upload_job_id}/upload",
            headers=self.headers,
            files={"files": (fname, SAMPLE_RESUME, "text/plain")},
            name="POST /api/v1/jobs/{id}/upload",
            catch_response=True,
        ) as resp:
            if resp.status_code not in (200, 202):
                resp.failure(f"Unexpected status {resp.status_code}")
        self.client.get(
            f"/api/v1/jobs/{self.upload_job_id}/tasks",
            headers=self.headers,
            name="GET /api/v1/jobs/{id}/tasks",
        )
