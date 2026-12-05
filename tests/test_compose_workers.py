"""docker-compose: RESUME_WORKERS stays with backend/.env unless the split-worker override is used."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _load(name):
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))["services"]


def test_default_compose_leaves_resume_workers_to_env_file():
    services = _load("docker-compose.yml")
    assert "RESUME_WORKERS" not in services["backend"].get("environment", {})
    assert "worker" not in services  # split mode only through the override file


def test_worker_override_makes_api_only_and_adds_the_worker():
    services = _load("docker-compose.worker.yml")
    assert services["backend"]["environment"]["RESUME_WORKERS"] == "0"
    worker = services["worker"]
    assert worker["command"] == ["python", "-m", "app.worker"]
    assert "resumes:/home/user/resumes" in worker["volumes"]
    assert "RESUME_WORKERS" not in worker.get("environment", {})
