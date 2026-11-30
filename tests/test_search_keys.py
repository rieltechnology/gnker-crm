"""Workbench search-source API keys: DB key/value store, masking,
provider resolution order (DB beats env), runtime failover, and the
/settings/search-keys page (admin only).

All keys here are fake (test-*-key) — never a real key.
"""

from types import SimpleNamespace

import httpx
import pytest

from app.config import settings
from app.models import AppSetting
from app.services import app_settings, candidate_mining as mining
from app.services.candidate_mining import (
    BraveProvider,
    DuckDuckGoProvider,
    GoogleProvider,
    SerperProvider,
)


# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------

def _db():
    """A throwaway session on the test database (same pattern as
    test_candidate_mining.py: every session is tracked and closed by
    the autouse fixture below)."""
    from app.database import SessionLocal

    session = SessionLocal()
    _OPEN_SESSIONS.append(session)
    return session


_OPEN_SESSIONS: list = []


@pytest.fixture(autouse=True)
def close_test_sessions():
    yield
    for session in _OPEN_SESSIONS:
        try:
            session.close()
        except Exception:
            pass
    _OPEN_SESSIONS.clear()


def _clear_env_keys(monkeypatch):
    """No env keys at all, so resolution depends only on the DB."""
    monkeypatch.setattr(settings, "serper_api_key", "")
    monkeypatch.setattr(settings, "brave_api_key", "")
    monkeypatch.setattr(settings, "google_search_api_key", "")
    monkeypatch.setattr(settings, "google_search_cx", "")


def _member_client():
    """TestClient logged in as a non-admin member."""
    from fastapi.testclient import TestClient

    from app.database import SessionLocal
    from app.main import app
    from app.models import User, UserRole
    from app.services.passwords import hash_password
    from app.services.sessions import COOKIE_NAME, make_session_cookie

    db = SessionLocal()
    member = User(
        email="member@example.com",
        password_hash=hash_password("member-password"),
        display_name="Member",
        role=UserRole.MEMBER,
        is_active=True,
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    db.close()
    c = TestClient(app, raise_server_exceptions=False)
    c.cookies.set(COOKIE_NAME, make_session_cookie(member.id))
    return c


SERPER_OK = {
    "organic": [
        {
            "title": "Serper Distributor Ltd",
            "link": "https://serper-dist.example.com",
            "snippet": "Wholesale distributor of presentation remotes.",
            "position": 1,
        }
    ]
}

BRAVE_OK = {
    "web": {
        "results": [
            {
                "title": "Brave Distributor Ltd",
                "url": "https://brave-dist.example.com",
                "description": "Wholesale distributor of presentation remotes.",
            }
        ]
    }
}


# ---------------------------------------------------------------------
# app_settings service
# ---------------------------------------------------------------------

def test_get_setting_missing_returns_empty():
    db = _db()
    assert app_settings.get_setting(db, "serper_api_key") == ""
    assert app_settings.get_setting(None, "serper_api_key") == ""


def test_set_setting_roundtrip_and_update():
    db = _db()
    row = app_settings.set_setting(db, "serper_api_key", "  test-key-1 ")
    assert row.value == "test-key-1"  # stripped on save
    assert row.updated_at is not None
    assert app_settings.get_setting(db, "serper_api_key") == "test-key-1"
    app_settings.set_setting(db, "serper_api_key", "test-key-2")
    assert app_settings.get_setting(db, "serper_api_key") == "test-key-2"
    assert db.query(AppSetting).count() == 1  # update, not a second row


def test_mask_key():
    assert app_settings.mask_key("") == ""
    assert app_settings.mask_key("ab") == "••••••••"
    assert app_settings.mask_key("abcd") == "••••••••"
    assert app_settings.mask_key("abcdefgh") == "••••••••efgh"
    masked = app_settings.mask_key("my-secret-serper-key-1234")
    assert "my-secret-serper-key" not in masked
    assert masked.endswith("1234")


# ---------------------------------------------------------------------
# Provider resolution: DB beats env, order, dedup
# ---------------------------------------------------------------------

def test_resolve_providers_db_beats_env(monkeypatch):
    db = _db()
    _clear_env_keys(monkeypatch)
    monkeypatch.setattr(settings, "serper_api_key", "env-serper-key")
    monkeypatch.setattr(settings, "brave_api_key", "env-brave-key")
    app_settings.set_setting(db, "serper_api_key", "db-serper-key")
    app_settings.set_setting(db, "brave_api_key", "db-brave-key")
    chain = mining.resolve_providers(db)
    assert len(chain) == 5
    assert isinstance(chain[0], SerperProvider)
    assert chain[0].api_key == "db-serper-key"
    assert chain[0].label == "serper#1 (DB)"
    assert isinstance(chain[1], SerperProvider)
    assert chain[1].api_key == "env-serper-key"
    assert chain[1].label == "serper (env)"
    assert isinstance(chain[2], BraveProvider)
    assert chain[2].api_key == "db-brave-key"
    assert chain[2].label == "brave (DB)"
    assert isinstance(chain[3], BraveProvider)
    assert chain[3].api_key == "env-brave-key"
    assert chain[3].label == "brave (env)"
    assert isinstance(chain[4], DuckDuckGoProvider)


def test_resolve_providers_second_key_in_order(monkeypatch):
    db = _db()
    _clear_env_keys(monkeypatch)
    app_settings.set_setting(db, "serper_api_key", "db-1")
    app_settings.set_setting(db, "serper_api_key_2", "db-2")
    chain = mining.resolve_providers(db)
    assert [p.label for p in chain] == [
        "serper#1 (DB)",
        "serper#2 (DB)",
        "duckduckgo",
    ]


def test_resolve_providers_dedupes_same_key(monkeypatch):
    db = _db()
    _clear_env_keys(monkeypatch)
    monkeypatch.setattr(settings, "serper_api_key", "same-key")
    app_settings.set_setting(db, "serper_api_key", "same-key")
    app_settings.set_setting(db, "serper_api_key_2", "same-key")
    chain = mining.resolve_providers(db)
    serpers = [p for p in chain if isinstance(p, SerperProvider)]
    assert len(serpers) == 1
    assert serpers[0].label == "serper#1 (DB)"


def test_resolve_providers_google_branch_and_ddg(monkeypatch):
    db = _db()
    _clear_env_keys(monkeypatch)
    monkeypatch.setattr(settings, "google_search_api_key", "g-key")
    monkeypatch.setattr(settings, "google_search_cx", "g-cx")
    chain = mining.resolve_providers(db)
    assert isinstance(chain[0], GoogleProvider)
    assert isinstance(chain[1], DuckDuckGoProvider)
    assert len(chain) == 2


def test_resolve_providers_no_keys_is_ddg_only(monkeypatch):
    db = _db()
    _clear_env_keys(monkeypatch)
    chain = mining.resolve_providers(db)
    assert len(chain) == 1
    assert isinstance(chain[0], DuckDuckGoProvider)
    assert isinstance(mining.get_provider(db), DuckDuckGoProvider)


def test_get_provider_without_db_is_env_only(monkeypatch):
    _clear_env_keys(monkeypatch)
    assert isinstance(mining.get_provider(), DuckDuckGoProvider)
    monkeypatch.setattr(settings, "brave_api_key", "env-brave-key")
    provider = mining.get_provider()
    assert isinstance(provider, BraveProvider)
    assert provider.api_key == "env-brave-key"


def test_active_source_display(monkeypatch):
    db = _db()
    _clear_env_keys(monkeypatch)
    assert mining.active_source_display(db) == "DuckDuckGo（无 key，最后兜底）"
    app_settings.set_setting(db, "brave_api_key", "b-key")
    assert mining.active_source_display(db) == "Brave（工作台）"
    app_settings.set_setting(db, "serper_api_key_2", "s2-key")
    assert mining.active_source_display(db) == "Serper（备用 key，工作台）"
    app_settings.set_setting(db, "serper_api_key", "s1-key")
    assert mining.active_source_display(db) == "Serper（主 key，工作台）"


# ---------------------------------------------------------------------
# Runtime failover inside mine_candidates
# ---------------------------------------------------------------------

def test_mine_candidates_fails_over_to_second_serper_key(monkeypatch):
    db = _db()
    _clear_env_keys(monkeypatch)
    app_settings.set_setting(db, "serper_api_key", "db-serper-1")
    app_settings.set_setting(db, "serper_api_key_2", "db-serper-2")

    def fake_post(url, json=None, headers=None, timeout=None):
        key = (headers or {}).get("X-API-KEY", "")
        if key == "db-serper-1":
            return SimpleNamespace(status_code=403, json=lambda: {})
        assert key == "db-serper-2"
        return SimpleNamespace(status_code=200, json=lambda: SERPER_OK)

    monkeypatch.setattr(httpx, "post", fake_post)
    stats = mining.mine_candidates(
        db,
        queries=[("Brazil", "wireless presentation remote distributor Brazil")],
        sleep_fn=lambda s: None,
    )
    assert stats["skipped"] is False
    assert stats["new_candidates"] == 1
    assert stats["provider"] == "serper#2 (DB)"
    assert len(stats["provider_failures"]) == 1
    assert stats["provider_failures"][0].startswith("serper#1 (DB):")
    blob = " ".join(stats["provider_failures"]) + " ".join(stats["errors"])
    assert "db-serper-1" not in blob
    assert "db-serper-2" not in blob


def test_mine_candidates_fails_over_to_brave(monkeypatch):
    db = _db()
    _clear_env_keys(monkeypatch)
    app_settings.set_setting(db, "serper_api_key", "db-serper-1")
    app_settings.set_setting(db, "brave_api_key", "db-brave-1")
    monkeypatch.setattr(
        httpx, "post",
        lambda *a, **k: SimpleNamespace(status_code=403, json=lambda: {}),
    )

    def fake_get(url, params=None, headers=None, timeout=None):
        assert "api.search.brave.com" in url
        assert headers["X-Subscription-Token"] == "db-brave-1"
        return SimpleNamespace(status_code=200, json=lambda: BRAVE_OK)

    monkeypatch.setattr(httpx, "get", fake_get)
    stats = mining.mine_candidates(
        db,
        queries=[("Brazil", "wireless presentation remote distributor Brazil")],
        sleep_fn=lambda s: None,
    )
    assert stats["skipped"] is False
    assert stats["new_candidates"] == 1
    assert stats["provider"] == "brave (DB)"
    assert len(stats["provider_failures"]) == 1
    assert stats["provider_failures"][0].startswith("serper#1 (DB):")
    blob = " ".join(stats["provider_failures"]) + " ".join(stats["errors"])
    assert "db-serper-1" not in blob
    assert "db-brave-1" not in blob


def test_mine_candidates_all_providers_fail_keeps_run_alive(monkeypatch):
    db = _db()
    _clear_env_keys(monkeypatch)
    app_settings.set_setting(db, "serper_api_key", "db-serper-1")
    app_settings.set_setting(db, "serper_api_key_2", "db-serper-2")
    app_settings.set_setting(db, "brave_api_key", "db-brave-1")
    monkeypatch.setattr(
        httpx, "post",
        lambda *a, **k: SimpleNamespace(status_code=403, json=lambda: {}),
    )
    monkeypatch.setattr(
        httpx, "get",
        lambda *a, **k: SimpleNamespace(status_code=403, json=lambda: {}),
    )
    stats = mining.mine_candidates(
        db,
        queries=[("Brazil", "q1")],
        sleep_fn=lambda s: None,
    )
    assert stats["skipped"] is True
    assert stats["queries_run"] == 0
    assert stats["new_candidates"] == 0
    # Every provider in the chain was tried once and recorded.
    assert len(stats["provider_failures"]) == 4
    assert stats["provider_failures"][0].startswith("serper#1 (DB):")
    assert stats["provider_failures"][1].startswith("serper#2 (DB):")
    assert stats["provider_failures"][2].startswith("brave (DB):")
    assert stats["provider_failures"][3].startswith("duckduckgo:")
    blob = " ".join(stats["provider_failures"]) + " ".join(stats["errors"])
    for secret in ("db-serper-1", "db-serper-2", "db-brave-1"):
        assert secret not in blob


# ---------------------------------------------------------------------
# Settings page: /settings/search-keys (admin only)
# ---------------------------------------------------------------------

def test_search_keys_page_admin_only(client, monkeypatch):
    _clear_env_keys(monkeypatch)
    resp = client.get("/settings/search-keys")
    assert resp.status_code == 200
    assert "搜索源密钥" in resp.text
    assert "当前生效的搜索源" in resp.text
    assert "DuckDuckGo" in resp.text  # nothing configured yet
    member = _member_client()
    assert member.get("/settings/search-keys").status_code == 403
    assert member.post("/settings/search-keys", data={}).status_code == 403


def test_search_keys_page_masks_stored_key(client, monkeypatch):
    db = _db()
    _clear_env_keys(monkeypatch)
    app_settings.set_setting(db, "serper_api_key", "my-secret-serper-key-1234")
    resp = client.get("/settings/search-keys")
    assert resp.status_code == 200
    assert "my-secret-serper-key-1234" not in resp.text
    assert "my-secret-serper-key" not in resp.text
    assert "••••••••1234" in resp.text
    assert "Serper（主 key，工作台）" in resp.text


def test_search_keys_save_empty_keeps_value(client, monkeypatch):
    db = _db()
    _clear_env_keys(monkeypatch)
    app_settings.set_setting(db, "serper_api_key", "keep-me-key-9999")
    resp = client.post(
        "/settings/search-keys",
        data={
            "serper_api_key": "",
            "serper_api_key_2": "",
            "brave_api_key": "",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings/search-keys?saved=1"
    assert app_settings.get_setting(db, "serper_api_key") == "keep-me-key-9999"


def test_search_keys_save_new_value_overwrites(client, monkeypatch):
    db = _db()
    _clear_env_keys(monkeypatch)
    app_settings.set_setting(db, "serper_api_key", "old-key-1111")
    resp = client.post(
        "/settings/search-keys",
        data={
            "serper_api_key": "new-key-2222",
            "serper_api_key_2": "  backup-key-3333  ",
            "brave_api_key": "",
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "已保存" in resp.text
    assert app_settings.get_setting(db, "serper_api_key") == "new-key-2222"
    assert app_settings.get_setting(db, "serper_api_key_2") == "backup-key-3333"
    assert "Serper（主 key，工作台）" in resp.text
    assert "new-key-2222" not in resp.text
    assert "••••••••2222" in resp.text
