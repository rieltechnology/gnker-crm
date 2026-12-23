"""Acquisition settings page (/settings/acquisition) + the generic
OpenAI-compatible AI entry ("custom" engine) on /settings/search-keys.

All keys here are fake (test-*-key) — never a real key. All AI HTTP
calls are mocked httpx.post; no real network is used.
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.config import settings
from app.models import (
    AcquisitionLead,
    AppSetting,
    LeadStatus,
    MailAccount,
    OutreachSequence,
    OutreachTemplate,
    SequenceStatus,
)
from app.services import (

    acquisition as acq,
    agnes,
    app_settings,
    candidate_ai,
    candidate_mining as mining,
    custom_ai,
    deepseek,
)
from app.services.acquisition import TEMPLATE_DEFINITIONS

def _enable_outreach(db, now=None):
    """Guardrails (2026-12-17): sequences start paused and sending
    needs the outreach switch — tests that expect sends opt in."""
    from app.services import acquisition as acq
    from app.services import app_settings

    app_settings.set_setting(db, "outreach_enabled", "true")
    acq.start_sequences(db, now=now)



# ---------------------------------------------------------------------
# Helpers (same session pattern as test_search_keys.py)
# ---------------------------------------------------------------------

def _db():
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


def _clear_env(monkeypatch):
    """No env keys / default env values, so resolution depends only
    on the DB unless a test sets one explicitly."""
    monkeypatch.setattr(settings, "serper_api_key", "")
    monkeypatch.setattr(settings, "tavily_api_key", "")
    monkeypatch.setattr(settings, "brave_api_key", "")
    monkeypatch.setattr(settings, "google_search_api_key", "")
    monkeypatch.setattr(settings, "google_search_cx", "")
    monkeypatch.setattr(settings, "agnes_api_key", "")
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    monkeypatch.setattr(settings, "custom_ai_api_key", "")
    monkeypatch.setattr(settings, "custom_ai_base_url", "")
    monkeypatch.setattr(settings, "custom_ai_model", "")


def _enable_agnes(monkeypatch):
    monkeypatch.setattr(settings, "agnes_api_key", "test-agnes-key")


def _account(db, email="sales@mail.gnker.com"):
    from app.models.mail import MailProvider

    account = MailAccount(
        name="Outreach",
        provider=MailProvider.IMAP_SMTP,
        email=email,
        can_send=True,
        credentials_encrypted="x",
    )
    db.add(account)
    db.commit()
    return account


def _lead(db, **kw):
    data = {
        "company_name": "Test Buyer Ltd",
        "country": "Germany",
        "city": "Berlin",
        "website": "https://testbuyer.example.com",
        "lead_type": "distributor",
        "source": "distributor-research",
        "lead_score": 80,
        "status": LeadStatus.NEW,
        "contact_name": "Anna Test",
        "contact_email": "anna@testbuyer.example.com",
        "batch": "2026-11-29-01",
    }
    data.update(kw)
    lead = AcquisitionLead(**data)
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


def _fake_send_factory(calls, message_id=777):
    def fake_send(db, account, to_addrs, cc_addrs, subject, body_text, **_kw):
        calls.append(
            {
                "account": account.email,
                "to": list(to_addrs),
                "subject": subject,
                "body": body_text,
            }
        )
        return SimpleNamespace(id=message_id)

    return fake_send


def _templates(db):
    acq.ensure_templates(db)
    return {
        t.step: t
        for t in db.query(OutreachTemplate)
        .order_by(OutreachTemplate.step.asc())
        .all()
    }


def _full_form(**overrides):
    """A complete acquisition-settings POST body (as the browser
    sends it), with the shipped defaults prefilled."""
    db_templates = _templates(_db())
    data = {}
    for step, t in db_templates.items():
        data[f"subject_{step}"] = t.subject
        data[f"body_{step}"] = t.body
        if step != 1:
            data[f"delay_{step}"] = str(t.delay_days)
        if t.is_active:
            data[f"active_{step}"] = "on"
    data.update(
        {
            "from_email": "sales@mail.gnker.com",
            "mining_enabled": "on",
            "mining_interval_hours": "24",
            "mining_queries_per_run": "6",
            "mining_queries": mining.queries_as_text(mining.MINING_QUERIES),
            "ai_enabled": "on",
            "ai_engine": "agnes",
            "ai_max_per_run": "5",
        }
    )
    data.update(overrides)
    return data


CUSTOM_OK = {
    "choices": [
        {"message": {"content": '{"fit": "likely_distributor", "score": 88}'}}
    ]
}


# ---------------------------------------------------------------------
# app_settings typed helpers
# ---------------------------------------------------------------------

def test_get_bool_setting():
    db = _db()
    assert app_settings.get_bool_setting(db, "candidate_mining_enabled", True) is True
    assert app_settings.get_bool_setting(db, "candidate_mining_enabled", False) is False
    app_settings.set_setting(db, "candidate_mining_enabled", "false")
    assert app_settings.get_bool_setting(db, "candidate_mining_enabled", True) is False
    app_settings.set_setting(db, "candidate_mining_enabled", "0")
    assert app_settings.get_bool_setting(db, "candidate_mining_enabled", True) is False
    app_settings.set_setting(db, "candidate_mining_enabled", "yes")
    assert app_settings.get_bool_setting(db, "candidate_mining_enabled", False) is True
    app_settings.set_setting(db, "candidate_mining_enabled", "maybe")
    assert app_settings.get_bool_setting(db, "candidate_mining_enabled", True) is True
    assert app_settings.get_bool_setting(db, "candidate_mining_enabled", False) is False
    assert app_settings.get_bool_setting(None, "candidate_mining_enabled", True) is True


def test_get_int_setting():
    db = _db()
    assert app_settings.get_int_setting(db, "candidate_ai_max_per_run", 5) == 5
    app_settings.set_setting(db, "candidate_ai_max_per_run", "3")
    assert app_settings.get_int_setting(db, "candidate_ai_max_per_run", 5) == 3
    app_settings.set_setting(db, "candidate_ai_max_per_run", "99")
    assert (
        app_settings.get_int_setting(
            db, "candidate_ai_max_per_run", 5, min_value=0, max_value=20
        )
        == 20
    )
    app_settings.set_setting(db, "candidate_ai_max_per_run", "-5")
    assert (
        app_settings.get_int_setting(
            db, "candidate_ai_max_per_run", 5, min_value=0, max_value=20
        )
        == 0
    )
    app_settings.set_setting(db, "candidate_ai_max_per_run", "abc")
    assert app_settings.get_int_setting(db, "candidate_ai_max_per_run", 5) == 5
    assert app_settings.get_int_setting(None, "candidate_ai_max_per_run", 5) == 5


def test_get_json_setting():
    db = _db()
    assert app_settings.get_json_setting(db, "candidate_mining_queries") is None
    app_settings.set_setting(
        db, "candidate_mining_queries", '[["Brazil", "q1"], ["Japan", "q2"]]'
    )
    assert app_settings.get_json_setting(db, "candidate_mining_queries") == [
        ["Brazil", "q1"],
        ["Japan", "q2"],
    ]
    app_settings.set_setting(db, "candidate_mining_queries", "{not json")
    assert app_settings.get_json_setting(db, "candidate_mining_queries") is None


def test_delete_setting_and_has_setting():
    db = _db()
    assert app_settings.delete_setting(db, "acquisition_from_email") is False
    assert app_settings.has_setting(db, "acquisition_from_email") is False
    app_settings.set_setting(db, "acquisition_from_email", "x@example.com")
    assert app_settings.has_setting(db, "acquisition_from_email") is True
    assert app_settings.delete_setting(db, "acquisition_from_email") is True
    assert app_settings.has_setting(db, "acquisition_from_email") is False
    assert db.query(AppSetting).count() == 0


# ---------------------------------------------------------------------
# custom_ai client
# ---------------------------------------------------------------------

def test_custom_ai_resolve_db_beats_env(monkeypatch):
    db = _db()
    _clear_env(monkeypatch)
    monkeypatch.setattr(settings, "custom_ai_api_key", "env-key-1111")
    monkeypatch.setattr(settings, "custom_ai_base_url", "https://env.example.com/v1/")
    monkeypatch.setattr(settings, "custom_ai_model", "env-model")
    assert custom_ai.resolve_key(db) == "env-key-1111"
    assert custom_ai.resolve_base_url(db) == "https://env.example.com/v1"
    assert custom_ai.resolve_model(db) == "env-model"
    app_settings.set_setting(db, "custom_ai_api_key", "db-key-2222")
    app_settings.set_setting(db, "custom_ai_base_url", "https://db.example.com/v1/")
    app_settings.set_setting(db, "custom_ai_model", "db-model")
    assert custom_ai.resolve_key(db) == "db-key-2222"
    assert custom_ai.resolve_base_url(db) == "https://db.example.com/v1"
    assert custom_ai.resolve_model(db) == "db-model"


def test_custom_ai_defaults_when_nothing_configured(monkeypatch):
    _clear_env(monkeypatch)
    assert custom_ai.resolve_key() == ""
    assert custom_ai.resolve_base_url() == "https://api.openai.com/v1"
    assert custom_ai.resolve_model() == "gpt-4o-mini"
    assert custom_ai.is_configured() is False


def test_custom_ai_is_configured(monkeypatch):
    db = _db()
    _clear_env(monkeypatch)
    assert custom_ai.is_configured(db) is False
    app_settings.set_setting(db, "custom_ai_api_key", "test-custom-key-1234")
    assert custom_ai.is_configured(db) is True
    assert custom_ai.is_configured() is True  # own session reads the same DB


def test_custom_ai_complete_success(monkeypatch):
    db = _db()
    _clear_env(monkeypatch)
    app_settings.set_setting(db, "custom_ai_api_key", "test-custom-key-1234")
    app_settings.set_setting(db, "custom_ai_base_url", "https://custom.example.com/v1")
    app_settings.set_setting(db, "custom_ai_model", "test-model-x")

    def fake_post(url, json=None, headers=None, timeout=None):
        assert url == "https://custom.example.com/v1/chat/completions"
        assert headers["Authorization"] == "Bearer test-custom-key-1234"
        assert json["model"] == "test-model-x"
        assert json["messages"][0] == {"role": "user", "content": "hi"}
        return SimpleNamespace(status_code=200, json=lambda: CUSTOM_OK)

    monkeypatch.setattr(httpx, "post", fake_post)
    text = custom_ai.complete([{"role": "user", "content": "hi"}])
    assert text == '{"fit": "likely_distributor", "score": 88}'


def test_custom_ai_complete_uses_defaults(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setattr(settings, "custom_ai_api_key", "test-env-key-9999")

    def fake_post(url, json=None, headers=None, timeout=None):
        assert url == "https://api.openai.com/v1/chat/completions"
        assert headers["Authorization"] == "Bearer test-env-key-9999"
        assert json["model"] == "gpt-4o-mini"
        return SimpleNamespace(status_code=200, json=lambda: CUSTOM_OK)

    monkeypatch.setattr(httpx, "post", fake_post)
    assert custom_ai.complete([{"role": "user", "content": "hi"}]).startswith("{")


def test_custom_ai_complete_unconfigured(monkeypatch):
    _clear_env(monkeypatch)
    with pytest.raises(custom_ai.CustomAIError, match="未配置自定义 AI"):
        custom_ai.complete([{"role": "user", "content": "hi"}])


def test_custom_ai_complete_non_200(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setattr(settings, "custom_ai_api_key", "test-custom-key-1234")
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *a, **k: SimpleNamespace(
            status_code=401,
            json=lambda: {"error": {"message": "bad key"}},
        ),
    )
    with pytest.raises(custom_ai.CustomAIError, match="401"):
        custom_ai.complete([{"role": "user", "content": "hi"}])
    # The key itself never leaks into the error message.
    try:
        custom_ai.complete([{"role": "user", "content": "hi"}])
    except custom_ai.CustomAIError as e:
        assert "test-custom-key-1234" not in str(e)


def test_custom_ai_complete_http_error(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setattr(settings, "custom_ai_api_key", "test-custom-key-1234")

    def boom(*a, **k):
        raise httpx.ConnectError("connection refused", request=None)

    monkeypatch.setattr(httpx, "post", boom)
    with pytest.raises(custom_ai.CustomAIError, match="网络错误"):
        custom_ai.complete([{"role": "user", "content": "hi"}])


def test_custom_ai_complete_unparsable(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setattr(settings, "custom_ai_api_key", "test-custom-key-1234")
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *a, **k: SimpleNamespace(status_code=200, json=lambda: {"nope": True}),
    )
    with pytest.raises(custom_ai.CustomAIError, match="无法解析"):
        custom_ai.complete([{"role": "user", "content": "hi"}])


# ---------------------------------------------------------------------
# candidate_ai: custom engine wiring + effective settings
# ---------------------------------------------------------------------

def test_pick_engine_custom(monkeypatch):
    db = _db()
    _clear_env(monkeypatch)
    # No key anywhere: falls back to Agnes, like DeepSeek.
    name, module = candidate_ai._pick_engine("custom")
    assert name == "agnes"
    assert module is agnes
    app_settings.set_setting(db, "custom_ai_api_key", "test-custom-key-1234")
    name, module = candidate_ai._pick_engine("custom")
    assert name == "custom"
    assert module is custom_ai
    # Unknown engine still falls back to auto (the new default).
    assert candidate_ai._pick_engine("bogus")[0] == "auto"


def test_effective_screening_engine(monkeypatch):
    db = _db()
    _clear_env(monkeypatch)
    monkeypatch.setattr(settings, "candidate_ai_engine", "deepseek")
    assert candidate_ai.effective_screening_engine(db) == "deepseek"
    app_settings.set_setting(db, "candidate_ai_engine", "custom")
    assert candidate_ai.effective_screening_engine(db) == "custom"
    app_settings.set_setting(db, "candidate_ai_engine", "bogus")
    assert candidate_ai.effective_screening_engine(db) == "deepseek"
    monkeypatch.setattr(settings, "candidate_ai_engine", "bogus")
    assert candidate_ai.effective_screening_engine(db) == "auto"


def test_effective_screening_enabled_and_max(monkeypatch):
    db = _db()
    _clear_env(monkeypatch)
    monkeypatch.setattr(settings, "candidate_ai_screening_enabled", True)
    monkeypatch.setattr(settings, "candidate_ai_max_per_run", 5)
    assert candidate_ai.effective_screening_enabled(db) is True
    assert candidate_ai.effective_screening_max_per_run(db) == 5
    app_settings.set_setting(db, "candidate_ai_screening_enabled", "false")
    app_settings.set_setting(db, "candidate_ai_max_per_run", "2")
    assert candidate_ai.effective_screening_enabled(db) is False
    assert candidate_ai.effective_screening_max_per_run(db) == 2
    app_settings.set_setting(db, "candidate_ai_max_per_run", "99")
    assert candidate_ai.effective_screening_max_per_run(db) == 20
    app_settings.set_setting(db, "candidate_ai_max_per_run", "abc")
    assert candidate_ai.effective_screening_max_per_run(db) == 5


def test_screen_new_candidates_uses_db_engine(monkeypatch):
    from app.models import AcquisitionCandidate

    db = _db()
    _clear_env(monkeypatch)
    _enable_agnes(monkeypatch)
    app_settings.set_setting(db, "candidate_ai_engine", "custom")
    app_settings.set_setting(db, "custom_ai_api_key", "test-custom-key-1234")
    candidate = AcquisitionCandidate(
        company_name="Cand",
        website="https://cand.example.com",
        country="Brazil",
        status="pending",
        score=9,
    )
    db.add(candidate)
    db.commit()
    seen: dict = {}

    def fake_screen(website_url, search_snippet="", search_url="", sleep_fn=None, engine=None):
        seen["engine"] = engine
        return {
            "screened": True,
            "fit": "likely_distributor",
            "score": 77,
            "company_name": "Cand",
            "country": "Brazil",
            "contact_email": "",
            "products_found": [],
            "b2b_signals": [],
            "evidence": [],
            "risks": [],
            "reason": "ok",
            "analysis": {},
            "pages_checked": 2,
            "engine": engine or "agnes",
            "error": "",
        }

    monkeypatch.setattr(candidate_ai, "screen_candidate", fake_screen)
    stats = candidate_ai.screen_new_candidates(
        db, [candidate], sleep_fn=lambda s: None
    )
    assert stats["screened"] == 1
    assert seen["engine"] == "custom"
    db.refresh(candidate)
    assert candidate.ai_engine == "custom"


def test_screen_new_candidates_custom_counts_as_configured(monkeypatch):
    from app.models import AcquisitionCandidate

    db = _db()
    _clear_env(monkeypatch)
    # No Agnes, no DeepSeek — only the custom key.
    app_settings.set_setting(db, "custom_ai_api_key", "test-custom-key-1234")
    candidate = AcquisitionCandidate(
        company_name="Cand",
        website="https://cand.example.com",
        country="Brazil",
        status="pending",
        score=9,
    )
    db.add(candidate)
    db.commit()
    calls: list = []
    monkeypatch.setattr(
        candidate_ai, "screen_candidate",
        lambda *a, **k: calls.append(1) or {"screened": False, "error": "x", "pages_checked": 0},
    )
    stats = candidate_ai.screen_new_candidates(
        db, [candidate], sleep_fn=lambda s: None
    )
    assert stats["skipped"] is False  # custom key counts as configured
    assert stats["failed"] == 1


# ---------------------------------------------------------------------
# candidate_mining: effective settings + query list
# ---------------------------------------------------------------------

def test_effective_mining_settings(monkeypatch):
    db = _db()
    _clear_env(monkeypatch)
    monkeypatch.setattr(settings, "candidate_mining_enabled", True)
    monkeypatch.setattr(settings, "candidate_mining_interval_hours", 24)
    monkeypatch.setattr(settings, "candidate_mining_queries_per_run", 6)
    assert mining.effective_mining_enabled(db) is True
    assert mining.effective_mining_interval_hours(db) == 24
    assert mining.effective_mining_queries_per_run(db) == 6
    app_settings.set_setting(db, "candidate_mining_enabled", "false")
    app_settings.set_setting(db, "candidate_mining_interval_hours", "12")
    app_settings.set_setting(db, "candidate_mining_queries_per_run", "3")
    assert mining.effective_mining_enabled(db) is False
    assert mining.effective_mining_interval_hours(db) == 12
    assert mining.effective_mining_queries_per_run(db) == 3
    app_settings.set_setting(db, "candidate_mining_interval_hours", "abc")
    assert mining.effective_mining_interval_hours(db) == 24
    app_settings.set_setting(db, "candidate_mining_queries_per_run", "0")
    assert mining.effective_mining_queries_per_run(db) == 1


def test_effective_queries_db_wins_and_bad_json_falls_back(monkeypatch):
    db = _db()
    assert mining.effective_queries(db) == mining.MINING_QUERIES
    app_settings.set_setting(
        db, "candidate_mining_queries",
        json.dumps([["Japan", "q-japan"], ["Brazil", "q-brazil"]]),
    )
    assert mining.effective_queries(db) == [
        ("Japan", "q-japan"),
        ("Brazil", "q-brazil"),
    ]
    app_settings.set_setting(db, "candidate_mining_queries", "{broken")
    assert mining.effective_queries(db) == mining.MINING_QUERIES
    app_settings.set_setting(db, "candidate_mining_queries", "[]")
    assert mining.effective_queries(db) == mining.MINING_QUERIES


def test_parse_query_text_and_roundtrip():
    text = (
        "Japan | wireless presenter distributor Japan\n"
        "bad line without separator\n"
        "Brazil | \n"
        " | empty country\n"
        "Japan | wireless presenter distributor Japan\n"  # duplicate
        "France | Logitech reseller France\n"
    )
    parsed = mining.parse_query_text(text)
    assert parsed == [
        ("Japan", "wireless presenter distributor Japan"),
        ("France", "Logitech reseller France"),
    ]
    assert mining.parse_query_text("") is None
    assert mining.parse_query_text("no separators here") is None
    assert mining.queries_as_text(parsed) == (
        "Japan | wireless presenter distributor Japan\n"
        "France | Logitech reseller France"
    )
    assert mining.queries_as_text(mining.MINING_QUERIES).splitlines()[0] == (
        "Brazil | wireless presentation remote distributor Brazil"
    )


def test_next_queries_uses_given_list_and_wraps():
    # Asking for more than the list holds returns one full round of
    # that list (the established next_queries contract), and the
    # cursor wraps within the list actually used.
    mining.reset_query_cursor()
    short = [("A", "qa"), ("B", "qb")]
    assert mining.next_queries(5, short) == [("A", "qa"), ("B", "qb")]
    assert mining.next_queries(5, short) == [("A", "qa"), ("B", "qb")]
    mining.reset_query_cursor()
    assert mining.next_queries(1) == [mining.MINING_QUERIES[0]]
    mining.reset_query_cursor()


def test_mine_candidates_db_disabled_skips(monkeypatch):
    db = _db()
    _clear_env(monkeypatch)
    app_settings.set_setting(db, "candidate_mining_enabled", "false")

    class FakeProvider:
        def search(self, query):
            raise AssertionError("must not be called when disabled")

    stats = mining.mine_candidates(
        db, provider=FakeProvider(), sleep_fn=lambda s: None
    )
    assert stats["skipped"] is True
    assert stats["queries_run"] == 0


def test_mine_candidates_db_queries_per_run(monkeypatch):
    db = _db()
    _clear_env(monkeypatch)
    monkeypatch.setattr(settings, "candidate_ai_screening_enabled", False)
    app_settings.set_setting(db, "candidate_mining_queries_per_run", "1")

    class FakeProvider:
        def __init__(self):
            self.seen: list[str] = []

        def search(self, query):
            self.seen.append(query)
            return [
                {
                    "title": "Test Distributor Ltd",
                    "url": "https://www.testdistributor.example.com/remotes",
                    "snippet": "Wholesale distributor.",
                }
            ]

    provider = FakeProvider()
    mining.reset_query_cursor()
    stats = mining.mine_candidates(
        db, provider=provider, sleep_fn=lambda s: None
    )
    assert stats["queries_run"] == 1
    assert len(provider.seen) == 1
    assert stats["new_candidates"] == 1
    mining.reset_query_cursor()


def test_worker_mining_due_reads_db(monkeypatch):
    import app.worker as worker_module

    db = _db()
    _clear_env(monkeypatch)
    monkeypatch.setattr(settings, "candidate_mining_enabled", True)
    monkeypatch.setattr(settings, "candidate_mining_interval_hours", 24)
    worker_module._last_candidate_mining_at = None
    assert worker_module._candidate_mining_due(db) is True
    app_settings.set_setting(db, "candidate_mining_enabled", "false")
    assert worker_module._candidate_mining_due(db) is False
    app_settings.set_setting(db, "candidate_mining_enabled", "true")
    app_settings.set_setting(db, "candidate_mining_interval_hours", "1")
    worker_module._last_candidate_mining_at = 1000.0
    monkeypatch.setattr(worker_module.time, "monotonic", lambda: 1000.0 + 30 * 60)
    assert worker_module._candidate_mining_due(db) is False
    monkeypatch.setattr(worker_module.time, "monotonic", lambda: 1000.0 + 61 * 60)
    assert worker_module._candidate_mining_due(db) is True
    worker_module._last_candidate_mining_at = None


# ---------------------------------------------------------------------
# acquisition: sender override + run_outreach wiring
# ---------------------------------------------------------------------

def test_resolve_from_email(monkeypatch):
    db = _db()
    _clear_env(monkeypatch)
    monkeypatch.setattr(
        settings, "acquisition_from_email", "sales@mail.gnker.com"
    )
    assert acq.resolve_from_email(db) == "sales@mail.gnker.com"
    app_settings.set_setting(db, "acquisition_from_email", "dev2@mail.gnker.com")
    assert acq.resolve_from_email(db) == "dev2@mail.gnker.com"
    app_settings.delete_setting(db, "acquisition_from_email")
    assert acq.resolve_from_email(db) == "sales@mail.gnker.com"
    monkeypatch.setattr(settings, "acquisition_from_email", "")
    assert acq.resolve_from_email(db) == ""
    assert acq.resolve_from_email(None) == ""


def test_run_outreach_uses_edited_template_subject(client):
    db = _db()
    _account(db)
    lead = _lead(db)
    templates = _templates(db)
    templates[1].subject = "EDITED subject {{company_name}}"
    db.add(templates[1])
    db.commit()
    now = datetime(2026, 11, 30, 10, 0, 0)  # Monday: inside recipient send window
    acq.start_sequence(db, lead, now=now)
    _enable_outreach(db, now)
    calls: list[dict] = []
    stats = acq.run_outreach(db, now=now, send_fn=_fake_send_factory(calls))
    assert stats["sent"] == 1
    assert calls[0]["subject"] == "EDITED subject Test Buyer Ltd"


def test_run_outreach_disabled_step2_completes_after_step1(client):
    db = _db()
    _account(db)
    lead = _lead(db)
    templates = _templates(db)
    templates[2].is_active = False
    db.add(templates[2])
    db.commit()
    now = datetime(2026, 11, 30, 10, 0, 0)  # Monday: inside recipient send window
    acq.start_sequence(db, lead, now=now)
    _enable_outreach(db, now)
    calls: list[dict] = []
    fake = _fake_send_factory(calls)
    assert acq.run_outreach(db, now=now, send_fn=fake)["sent"] == 1
    seq = db.query(OutreachSequence).one()
    assert seq.status == SequenceStatus.COMPLETED  # no step 2, no skip to step 3
    assert seq.next_send_at is None
    assert len(calls) == 1


def test_run_outreach_uses_sender_override(client):
    db = _db()
    _account(db, email="sales@mail.gnker.com")
    _account(db, email="dev2@mail.gnker.com")
    lead = _lead(db)
    app_settings.set_setting(db, "acquisition_from_email", "dev2@mail.gnker.com")
    now = datetime(2026, 11, 30, 10, 0, 0)  # Monday: inside recipient send window
    acq.start_sequence(db, lead, now=now)
    _enable_outreach(db, now)
    calls: list[dict] = []
    stats = acq.run_outreach(db, now=now, send_fn=_fake_send_factory(calls))
    assert stats["sent"] == 1
    assert calls[0]["account"] == "dev2@mail.gnker.com"


def test_run_outreach_sender_override_without_account_sends_nothing(client):
    db = _db()
    _account(db, email="sales@mail.gnker.com")
    lead = _lead(db)
    app_settings.set_setting(db, "acquisition_from_email", "ghost@mail.gnker.com")
    acq.start_sequence(db, lead)
    _enable_outreach(db)
    calls: list[dict] = []
    stats = acq.run_outreach(db, send_fn=_fake_send_factory(calls))
    assert stats["sent"] == 0
    assert stats["no_account"] == 1
    assert calls == []


# ---------------------------------------------------------------------
# /settings/acquisition page
# ---------------------------------------------------------------------

def test_acquisition_page_admin_only(client):
    resp = client.get("/settings/acquisition")
    assert resp.status_code == 200
    assert "获客设置" in resp.text
    assert "三封开发信模板" in resp.text
    assert "发件邮箱" in resp.text
    assert "挖矿设置" in resp.text
    assert "AI 预审" in resp.text
    assert "Wholesale inquiry: wireless presentation remotes" in resp.text
    assert "sales@mail.gnker.com" in resp.text
    assert "Brazil | wireless presentation remote distributor Brazil" in resp.text
    assert "获客设置" in resp.text  # nav item
    member = _member_client()
    assert member.get("/settings/acquisition").status_code == 403
    assert member.post("/settings/acquisition", data={}).status_code == 403
    assert member.post(
        "/settings/acquisition/reset-template", data={"step": "2"}
    ).status_code == 403


def test_acquisition_page_shows_engine_options_and_key_hints(client, monkeypatch):
    _clear_env(monkeypatch)
    resp = client.get("/settings/acquisition")
    assert resp.status_code == 200
    assert "自动轮换（免费优先）" in resp.text
    assert "Agnes（免费）" in resp.text
    assert "DeepSeek（付费）" in resp.text
    assert "自定义 AI 1（OpenAI 兼容）" in resp.text
    assert "/settings/search-keys" in resp.text
    assert "DeepSeek 未配置 key" in resp.text
    assert "自定义 AI 未配置 key" in resp.text


def test_acquisition_save_full(client, monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setattr(settings, "acquisition_from_email", "sales@mail.gnker.com")
    monkeypatch.setattr(settings, "candidate_mining_enabled", True)
    monkeypatch.setattr(settings, "candidate_mining_interval_hours", 24)
    monkeypatch.setattr(settings, "candidate_mining_queries_per_run", 6)
    monkeypatch.setattr(settings, "candidate_ai_screening_enabled", True)
    monkeypatch.setattr(settings, "candidate_ai_engine", "agnes")
    monkeypatch.setattr(settings, "candidate_ai_max_per_run", 5)
    data = _full_form(
        subject_2="New step2 subject",
        delay_2="5",
        delay_3="9",
        from_email="dev2@mail.gnker.com",
        mining_interval_hours="12",
        mining_queries_per_run="3",
        mining_queries="Japan | wireless presenter distributor Japan\nFrance | Logitech reseller France",
        ai_engine="custom",
        ai_max_per_run="2",
    )
    del data["active_3"]  # uncheck: disable step 3
    resp = client.post("/settings/acquisition", data=data, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings/acquisition?saved=1"
    db = _db()
    templates = _templates(db)
    assert templates[2].subject == "New step2 subject"
    assert templates[2].delay_days == 5
    assert templates[3].delay_days == 9
    assert templates[3].is_active is False
    assert app_settings.get_setting(db, "acquisition_from_email") == "dev2@mail.gnker.com"
    assert mining.effective_mining_interval_hours(db) == 12
    assert mining.effective_mining_queries_per_run(db) == 3
    assert mining.effective_queries(db) == [
        ("Japan", "wireless presenter distributor Japan"),
        ("France", "Logitech reseller France"),
    ]
    assert candidate_ai.effective_screening_engine(db) == "custom"
    assert candidate_ai.effective_screening_max_per_run(db) == 2
    # Untouched fields were saved as no-op overrides only when they
    # differ from env; equal values leave no row behind.
    assert app_settings.get_setting(db, "candidate_ai_engine") == "custom"


def test_acquisition_save_empty_subject_keeps_old(client):
    data = _full_form(subject_2="", body_2="")
    resp = client.post("/settings/acquisition", data=data, follow_redirects=False)
    assert resp.status_code == 303
    db = _db()
    templates = _templates(db)
    assert templates[2].subject == TEMPLATE_DEFINITIONS[1]["subject"]
    assert templates[2].body == TEMPLATE_DEFINITIONS[1]["body"]


def test_acquisition_save_invalid_delay_kept(client):
    data = _full_form(delay_2="abc", delay_3="999")
    resp = client.post("/settings/acquisition", data=data, follow_redirects=False)
    assert resp.status_code == 303
    assert "kept=delay_2,delay_3" in resp.headers["location"]
    db = _db()
    templates = _templates(db)
    assert templates[2].delay_days == 4
    assert templates[3].delay_days == 7
    # The note renders on the follow-up GET.
    resp = client.get("/settings/acquisition?saved=1&kept=delay_2,delay_3")
    assert "第 2 封间隔" in resp.text
    assert "第 3 封间隔" in resp.text


def test_acquisition_save_invalid_sender_kept(client, monkeypatch):
    monkeypatch.setattr(settings, "acquisition_from_email", "sales@mail.gnker.com")
    data = _full_form(from_email="not-an-email")
    resp = client.post("/settings/acquisition", data=data, follow_redirects=False)
    assert resp.status_code == 303
    assert "kept=from_email" in resp.headers["location"]
    db = _db()
    assert acq.resolve_from_email(db) == "sales@mail.gnker.com"


def test_acquisition_save_empty_sender_clears_override(client, monkeypatch):
    db = _db()
    monkeypatch.setattr(settings, "acquisition_from_email", "sales@mail.gnker.com")
    app_settings.set_setting(db, "acquisition_from_email", "dev2@mail.gnker.com")
    data = _full_form(from_email="")
    resp = client.post("/settings/acquisition", data=data, follow_redirects=False)
    assert resp.status_code == 303
    assert app_settings.get_setting(db, "acquisition_from_email") == ""
    assert acq.resolve_from_email(db) == "sales@mail.gnker.com"


def test_acquisition_save_queries_empty_resets_to_default(client):
    db = _db()
    app_settings.set_setting(
        db, "candidate_mining_queries",
        json.dumps([["Japan", "q-japan"]]),
    )
    data = _full_form(mining_queries="")
    resp = client.post("/settings/acquisition", data=data, follow_redirects=False)
    assert resp.status_code == 303
    assert app_settings.get_setting(db, "candidate_mining_queries") == ""
    assert mining.effective_queries(db) == mining.MINING_QUERIES


def test_acquisition_save_queries_garbage_kept(client):
    data = _full_form(mining_queries="no separators at all\nnor here")
    resp = client.post("/settings/acquisition", data=data, follow_redirects=False)
    assert resp.status_code == 303
    assert "kept=mining_queries" in resp.headers["location"]
    db = _db()
    assert mining.effective_queries(db) == mining.MINING_QUERIES


def test_acquisition_save_invalid_engine_kept(client):
    data = _full_form(ai_engine="bogus-engine")
    resp = client.post("/settings/acquisition", data=data, follow_redirects=False)
    assert resp.status_code == 303
    assert "kept=ai_engine" in resp.headers["location"]
    db = _db()
    assert candidate_ai.effective_screening_engine(db) == "auto"


def test_acquisition_reset_template(client):
    db = _db()
    templates = _templates(db)
    templates[2].subject = "Messed up subject"
    templates[2].body = "Messed up body"
    templates[2].delay_days = 99
    templates[2].is_active = False
    db.add(templates[2])
    db.commit()
    resp = client.post(
        "/settings/acquisition/reset-template",
        data={"step": "2"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings/acquisition?saved=1"
    templates = _templates(db)
    assert templates[2].subject == TEMPLATE_DEFINITIONS[1]["subject"]
    assert templates[2].body == TEMPLATE_DEFINITIONS[1]["body"]
    assert templates[2].delay_days == 4
    assert templates[2].is_active is True
    # Other steps untouched.
    assert templates[1].subject == TEMPLATE_DEFINITIONS[0]["subject"]


def test_acquisition_reset_template_bad_step_is_noop(client):
    resp = client.post(
        "/settings/acquisition/reset-template",
        data={"step": "99"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    resp = client.post(
        "/settings/acquisition/reset-template",
        data={"step": "abc"},
        follow_redirects=False,
    )
    assert resp.status_code == 303


# ---------------------------------------------------------------------
# /settings/search-keys: custom AI card
# ---------------------------------------------------------------------

def test_search_keys_shows_custom_ai_card(client, monkeypatch):
    _clear_env(monkeypatch)
    resp = client.get("/settings/search-keys")
    assert resp.status_code == 200
    assert "自定义 AI（OpenAI 兼容）" in resp.text
    assert "https://api.openai.com/v1" in resp.text
    assert "gpt-4o-mini" in resp.text
    # DeepSeek card untouched.
    assert "DeepSeek key" in resp.text


def test_search_keys_custom_ai_save_and_mask(client, monkeypatch):
    _clear_env(monkeypatch)
    resp = client.post(
        "/settings/search-keys/custom-ai",
        data={
            "custom_ai_api_key": "test-custom-key-1234",
            "custom_ai_base_url": "https://custom.example.com/v1",
            "custom_ai_model": "test-model-x",
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "已保存" in resp.text
    db = _db()
    assert app_settings.get_setting(db, "custom_ai_api_key") == "test-custom-key-1234"
    assert app_settings.get_setting(db, "custom_ai_base_url") == "https://custom.example.com/v1"
    assert app_settings.get_setting(db, "custom_ai_model") == "test-model-x"
    resp = client.get("/settings/search-keys")
    assert "test-custom-key-1234" not in resp.text
    assert "test-custom-key" not in resp.text
    assert "••••••••1234" in resp.text
    assert "https://custom.example.com/v1" in resp.text
    assert "test-model-x" in resp.text


def test_search_keys_custom_ai_empty_key_keeps_old(client, monkeypatch):
    db = _db()
    _clear_env(monkeypatch)
    app_settings.set_setting(db, "custom_ai_api_key", "keep-me-key-9999")
    resp = client.post(
        "/settings/search-keys/custom-ai",
        data={
            "custom_ai_api_key": "",
            "custom_ai_base_url": "https://api.openai.com/v1",
            "custom_ai_model": "gpt-4o-mini",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert app_settings.get_setting(db, "custom_ai_api_key") == "keep-me-key-9999"


def test_search_keys_custom_ai_empty_base_and_model_reset_to_default(client, monkeypatch):
    db = _db()
    _clear_env(monkeypatch)
    app_settings.set_setting(db, "custom_ai_base_url", "https://custom.example.com/v1")
    app_settings.set_setting(db, "custom_ai_model", "test-model-x")
    resp = client.post(
        "/settings/search-keys/custom-ai",
        data={
            "custom_ai_api_key": "",
            "custom_ai_base_url": "",
            "custom_ai_model": "",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert app_settings.get_setting(db, "custom_ai_base_url") == ""
    assert app_settings.get_setting(db, "custom_ai_model") == ""
    resp = client.get("/settings/search-keys")
    assert "https://api.openai.com/v1" in resp.text
    assert "gpt-4o-mini" in resp.text


def test_search_keys_custom_ai_invalid_base_url_kept(client, monkeypatch):
    db = _db()
    _clear_env(monkeypatch)
    app_settings.set_setting(db, "custom_ai_base_url", "https://custom.example.com/v1")
    resp = client.post(
        "/settings/search-keys/custom-ai",
        data={
            "custom_ai_api_key": "",
            "custom_ai_base_url": "not-a-url",
            "custom_ai_model": "gpt-4o-mini",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "kept=custom_ai_base_url" in resp.headers["location"]
    assert (
        app_settings.get_setting(db, "custom_ai_base_url")
        == "https://custom.example.com/v1"
    )
    resp = client.get("/settings/search-keys?saved=1&kept=custom_ai_base_url")
    assert "自定义 AI 地址" in resp.text


def test_search_keys_custom_ai_admin_only(client):
    member = _member_client()
    assert member.post(
        "/settings/search-keys/custom-ai", data={}
    ).status_code == 403
