"""SSRF boundary regression tests across outbound URL validators.

Covers portfolios.links.public_url, project_reviews.visit.screenshot_url_ok,
and integrations.valid_slack_webhook (Phase 4, R-08).
"""
import pytest

from app.services.integrations import valid_slack_webhook
from app.services.portfolios.links import public_url
from app.services.project_reviews.visit import screenshot_url_ok


@pytest.mark.parametrize("bad_url", [
    "http://127.0.0.1/admin",
    "http://169.254.169.254/latest/meta-data/",
    "http://[::1]/",
    "http://10.0.0.1/internal",
    "http://localhost/secret",
    "http://metadata.google.internal/computeMetadata/v1/",
    "http://service.local/api",
    "http://user:pass@example.com/",
    "https://example.com:8443/app",
    "file:///etc/passwd",
    "javascript:alert(1)",
    "gopher://127.0.0.1:6379/_INFO",
    "https://singlelabel/",
    "https://exämple.com/",
])
def test_public_url_rejects_ssrf_vectors(bad_url):
    assert public_url(bad_url) is None


def test_public_url_accepts_valid_public_host_and_drops_query():
    assert public_url("https://demo.example.com/app?secret=1#frag") == "https://demo.example.com/app"
    assert public_url("http://demo.example.com/app", https_only=True) is None


@pytest.mark.parametrize("bad_screenshot", [
    "http://storage.googleapis.com/firecrawl-scrape-media/a.png",
    "https://storage.googleapis.com/other-bucket/a.png",
    "https://storage.googleapis.com:443/firecrawl-scrape-media/a.png",
    "https://user@storage.googleapis.com/firecrawl-scrape-media/a.png",
    "https://evil.example.com/firecrawl-scrape-media/a.png",
    "https://169.254.169.254/latest/meta-data/",
    None,
    "",
])
def test_screenshot_url_ok_restricts_to_firecrawl_storage(bad_screenshot):
    assert screenshot_url_ok(bad_screenshot) is False


def test_screenshot_url_ok_accepts_firecrawl_hosts():
    assert screenshot_url_ok("https://storage.googleapis.com/firecrawl-scrape-media/shot.png") is True
    assert screenshot_url_ok("https://service.firecrawl.dev/storage/shot.png") is True


@pytest.mark.parametrize("bad_webhook", [
    "http://hooks.slack.com/services/T00/B00/XXX",
    "https://evil.example.com/services/T00/B00/XXX",
    "https://hooks.slack.com.evil.com/services/T00/B00/XXX",
    "https://hooks.slack.com:8443/services/T00/B00/XXX",
    "https://hooks.slack.com/other/path",
    "https://user:pass@hooks.slack.com/services/T00/B00/XXX",
    "https://127.0.0.1/services/T00/B00/XXX",
])
def test_valid_slack_webhook_rejects_ssrf_vectors(bad_webhook):
    assert valid_slack_webhook(bad_webhook) is False


def test_valid_slack_webhook_accepts_official_host():
    assert valid_slack_webhook("https://hooks.slack.com/services/T00000000/B00000000/XXXXXXXX") is True
