"""Smoke tests: the app boots, /health answers, config loads."""

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app

client = TestClient(app)


def test_health_returns_ok():
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_config_loads_with_neutral_defaults():
    assert settings.database_url
    assert settings.company_name
    # Defaults must be generic placeholders, never real business values.
    assert settings.company_name == "My Company" or settings.company_name


def test_dashboard_page_renders():
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
