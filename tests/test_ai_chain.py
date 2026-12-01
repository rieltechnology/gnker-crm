"""AI chain tests: provider rotation across the five custom slots,
Agnes and DeepSeek.

The live APIs are never called: tests monkeypatch ``httpx.post``
with a fake that answers per URL (slot 1 / slot 2 / Agnes /
DeepSeek have distinct base URLs), or monkeypatch the chain entry
points directly. Keys come from the test DB (custom slots,
DeepSeek) or the env settings (Agnes).
"""

import json

import httpx
import pytest

from app.config import settings
from app.database import SessionLocal
from app.services import agnes, ai_chain, app_settings, candidate_ai, custom_ai, deepseek


AI_JSON = {
    "fit": "likely_distributor",
    "score": 88,
    "company_name": "Test Distributor Ltd",
    "country": "Testland",
    "contact_email": "sales@testco.example.com",
    "products_found": [{"model": "Logitech R500s", "price": "$10", "stock": "in stock"}],
    "b2b_signals": ["bulk pricing"],
    "evidence": [{"url": "https://testco.example.com", "quote": "We distribute."}],
    "risks": [],
    "reason": "ok",
}


class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


def _ok_resp(text="CHAIN DRAFT"):
    return _FakeResp(200, {"choices": [{"message": {"content": text}}]})


def _err_resp(status, message=""):
    return _FakeResp(status, {"error": {"message": message or f"error {status}"}})


@pytest.fixture(autouse=True)
def _clear_keys(monkeypatch):
    """No provider configured unless a test sets one."""
    monkeypatch.setattr(settings, "agnes_api_key", "")
    monkeypatch.setattr(settings, "agnes_api_base", "https://apihub.agnes-ai.com/v1")
    monkeypatch.setattr(settings, "agnes_model", "agnes-3.0-flash")
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    monkeypatch.setattr(settings, "deepseek_api_base", "https://api.deepseek.com/v1")
    monkeypatch.setattr(settings, "deepseek_model", "deepseek-chat")
    monkeypatch.setattr(settings, "custom_ai_api_key", "")
    monkeypatch.setattr(settings, "custom_ai_base_url", "")
    monkeypatch.setattr(settings, "custom_ai_model", "")
    for slot in (2, 3, 4, 5):
        monkeypatch.setattr(settings, f"custom_ai_{slot}_api_key", "")
        monkeypatch.setattr(settings, f"custom_ai_{slot}_base_url", "")
        monkeypatch.setattr(settings, f"custom_ai_{slot}_model", "")
    monkeypatch.setattr(settings, "candidate_ai_engine", "auto")
    ai_chain.last_provider = ""
    ai_chain.last_model = ""
    yield


def _set_slot(slot, key, base, model):
    """Configure one custom slot via the DB settings store."""
    db = SessionLocal()
    key_setting, base_setting, model_setting = custom_ai.slot_keys(slot)
    app_settings.set_setting(db, key_setting, key)
    app_settings.set_setting(db, base_setting, base)
    app_settings.set_setting(db, model_setting, model)
    db.close()


def _set_deepseek_key(key="test-deepseek-key"):
    db = SessionLocal()
    app_settings.set_setting(db, "deepseek_api_key", key)
    db.close()


def _enable_agnes(monkeypatch):
    monkeypatch.setattr(settings, "agnes_api_key", "test-agnes-key")


def _fake_post_by_url(monkeypatch, routes):
    """Route httpx.post by URL substring; record every call.

    ``routes`` maps a URL substring to a _FakeResp, an exception
    instance to raise, or a callable(url) returning one of those.
    Unmatched URLs raise AssertionError (a test must not call a
    provider it did not plan for).
    """
    calls = []

    def fake(url, headers=None, json=None, timeout=None):
        calls.append(url)
        for needle, answer in routes.items():
            if needle in url:
                if isinstance(answer, Exception):
                    raise answer
                if callable(answer):
                    return answer(url)
                return answer
        raise AssertionError(f"unexpected AI call to {url}")

    monkeypatch.setattr(httpx, "post", fake)
    return calls


# ---- Chain order + skipping ----

def test_chain_first_configured_wins(monkeypatch):
    _set_slot(1, "gemini-key", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3.5-flash-lite")
    calls = _fake_post_by_url(monkeypatch, {
        "generativelanguage.googleapis.com": _ok_resp("FROM GEMINI"),
    })
    text = ai_chain.complete([{"role": "user", "content": "hi"}])
    assert text == "FROM GEMINI"
    assert len(calls) == 1
    assert ai_chain.last_provider == "custom"
    assert ai_chain.last_model == "gemini-3.5-flash-lite"


def test_chain_skips_unconfigured_slots(monkeypatch):
    _set_slot(2, "groq-key", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b")
    calls = _fake_post_by_url(monkeypatch, {
        "api.groq.com": _ok_resp("FROM GROQ"),
    })
    text = ai_chain.complete([{"role": "user", "content": "hi"}])
    assert text == "FROM GROQ"
    assert len(calls) == 1
    assert "api.groq.com" in calls[0]
    assert ai_chain.last_provider == "custom_2"
    assert ai_chain.last_model == "openai/gpt-oss-120b"


def test_chain_skips_empty_middle_slots(monkeypatch):
    _set_slot(1, "k1", "https://one.example.com/v1", "model-1")
    _set_slot(4, "k4", "https://four.example.com/v1", "model-4")
    calls = _fake_post_by_url(monkeypatch, {
        "one.example.com": _err_resp(429, "slow down"),
        "four.example.com": _ok_resp("FROM SLOT 4"),
    })
    text = ai_chain.complete([{"role": "user", "content": "hi"}])
    assert text == "FROM SLOT 4"
    assert len(calls) == 2
    assert ai_chain.last_provider == "custom_4"


# ---- Fall-through rules ----

def test_chain_falls_through_on_429_then_success(monkeypatch):
    _set_slot(1, "k1", "https://one.example.com/v1", "model-1")
    _set_slot(2, "k2", "https://two.example.com/v1", "model-2")
    calls = _fake_post_by_url(monkeypatch, {
        "one.example.com": _err_resp(429, "rate limited"),
        "two.example.com": _ok_resp("FROM SLOT 2"),
    })
    text = ai_chain.complete([{"role": "user", "content": "hi"}])
    assert text == "FROM SLOT 2"
    assert len(calls) == 2
    assert ai_chain.last_provider == "custom_2"


def test_chain_falls_through_on_500_to_agnes(monkeypatch):
    _set_slot(1, "k1", "https://one.example.com/v1", "model-1")
    _enable_agnes(monkeypatch)
    calls = _fake_post_by_url(monkeypatch, {
        "one.example.com": _err_resp(500, "boom"),
        "apihub.agnes-ai.com": _ok_resp("FROM AGNES"),
    })
    text = ai_chain.complete([{"role": "user", "content": "hi"}])
    assert text == "FROM AGNES"
    assert ai_chain.last_provider == "agnes"


def test_chain_falls_through_on_network_error(monkeypatch):
    _set_slot(1, "k1", "https://one.example.com/v1", "model-1")
    _set_slot(2, "k2", "https://two.example.com/v1", "model-2")
    calls = _fake_post_by_url(monkeypatch, {
        "one.example.com": httpx.ConnectError("boom", request=None),
        "two.example.com": _ok_resp("FROM SLOT 2"),
    })
    text = ai_chain.complete([{"role": "user", "content": "hi"}])
    assert text == "FROM SLOT 2"
    assert len(calls) == 2


def test_chain_401_does_not_fall_through(monkeypatch):
    _set_slot(1, "bad-key", "https://one.example.com/v1", "model-1")
    _set_slot(2, "k2", "https://two.example.com/v1", "model-2")
    calls = _fake_post_by_url(monkeypatch, {
        "one.example.com": _err_resp(401, "bad key"),
        "two.example.com": _ok_resp("MUST NOT BE CALLED"),
    })
    with pytest.raises(ai_chain.AIChainError) as ei:
        ai_chain.complete([{"role": "user", "content": "hi"}])
    assert "401" in str(ei.value)
    assert len(calls) == 1
    assert "one.example.com" in calls[0]


def test_chain_400_does_not_fall_through(monkeypatch):
    _set_slot(1, "k1", "https://one.example.com/v1", "model-1")
    _enable_agnes(monkeypatch)
    calls = _fake_post_by_url(monkeypatch, {
        "one.example.com": _err_resp(400, "bad request"),
        "apihub.agnes-ai.com": _ok_resp("MUST NOT BE CALLED"),
    })
    with pytest.raises(ai_chain.AIChainError) as ei:
        ai_chain.complete([{"role": "user", "content": "hi"}])
    assert "400" in str(ei.value)
    assert len(calls) == 1


def test_chain_all_fail_surfaces_last_error(monkeypatch):
    _set_slot(1, "k1", "https://one.example.com/v1", "model-1")
    _enable_agnes(monkeypatch)
    _fake_post_by_url(monkeypatch, {
        "one.example.com": _err_resp(429, "slow down"),
        "apihub.agnes-ai.com": _err_resp(429, "free limit reached"),
    })
    with pytest.raises(ai_chain.AIChainError) as ei:
        ai_chain.complete([{"role": "user", "content": "hi"}])
    assert "Agnes" in str(ei.value)
    assert "429" in str(ei.value)
    assert "free limit reached" in str(ei.value)


def test_chain_each_provider_tried_at_most_once(monkeypatch):
    _set_slot(1, "k1", "https://one.example.com/v1", "model-1")
    _set_slot(2, "k2", "https://two.example.com/v1", "model-2")
    _enable_agnes(monkeypatch)
    calls = _fake_post_by_url(monkeypatch, {
        "one.example.com": _err_resp(429, "slow down"),
        "two.example.com": _err_resp(429, "slow down"),
        "apihub.agnes-ai.com": _err_resp(429, "slow down"),
    })
    with pytest.raises(ai_chain.AIChainError):
        ai_chain.complete([{"role": "user", "content": "hi"}])
    assert len(calls) == 3
    assert len(set(calls)) == 3


def test_chain_no_provider_configured(monkeypatch):
    with pytest.raises(ai_chain.AIChainError) as ei:
        ai_chain.complete([{"role": "user", "content": "hi"}])
    assert "未配置任何 AI" in str(ei.value)
    assert ai_chain.is_configured() is False


# ---- DeepSeek goes last, only when configured ----

def test_chain_deepseek_serves_when_only_it_is_configured(monkeypatch):
    _set_deepseek_key()
    calls = _fake_post_by_url(monkeypatch, {
        "api.deepseek.com": _ok_resp("FROM DEEPSEEK"),
    })
    text = ai_chain.complete([{"role": "user", "content": "hi"}])
    assert text == "FROM DEEPSEEK"
    assert ai_chain.last_provider == "deepseek"


def test_chain_deepseek_not_called_when_free_leg_succeeds(monkeypatch):
    _set_slot(1, "k1", "https://one.example.com/v1", "model-1")
    _set_deepseek_key()
    calls = _fake_post_by_url(monkeypatch, {
        "one.example.com": _ok_resp("FROM SLOT 1"),
        "api.deepseek.com": _ok_resp("MUST NOT BE CALLED"),
    })
    text = ai_chain.complete([{"role": "user", "content": "hi"}])
    assert text == "FROM SLOT 1"
    assert len(calls) == 1


def test_chain_agnes_before_deepseek(monkeypatch):
    _enable_agnes(monkeypatch)
    _set_deepseek_key()
    calls = _fake_post_by_url(monkeypatch, {
        "apihub.agnes-ai.com": _ok_resp("FROM AGNES"),
        "api.deepseek.com": _ok_resp("MUST NOT BE CALLED"),
    })
    text = ai_chain.complete([{"role": "user", "content": "hi"}])
    assert text == "FROM AGNES"
    assert len(calls) == 1


# ---- Slot resolvers ----

def test_custom_ai_slot_resolvers(monkeypatch):
    assert custom_ai.is_configured(slot=2) is False
    _set_slot(2, "groq-key", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b")
    assert custom_ai.is_configured(slot=2) is True
    assert custom_ai.is_configured(slot=1) is False
    assert custom_ai.resolve_key(slot=2) == "groq-key"
    assert custom_ai.resolve_base_url(slot=2) == "https://api.groq.com/openai/v1"
    assert custom_ai.resolve_model(slot=2) == "openai/gpt-oss-120b"
    # Slot 1 keeps its original defaults when unconfigured.
    assert custom_ai.resolve_base_url(slot=1) == "https://api.openai.com/v1"
    assert custom_ai.resolve_model(slot=1) == "gpt-4o-mini"


def test_custom_ai_slot_complete_posts_to_slot_base(monkeypatch):
    _set_slot(3, "k3", "https://three.example.com/v1/", "model-3")
    capture = {}

    def fake(url, headers=None, json=None, timeout=None):
        capture["url"] = url
        capture["headers"] = headers or {}
        capture["json"] = json or {}
        return _ok_resp("SLOT 3 OK")

    monkeypatch.setattr(httpx, "post", fake)
    text = custom_ai.complete([{"role": "user", "content": "hi"}], slot=3)
    assert text == "SLOT 3 OK"
    # Trailing slash on the base URL is stripped (no double slash).
    assert capture["url"] == "https://three.example.com/v1/chat/completions"
    assert capture["headers"]["Authorization"] == "Bearer k3"
    assert capture["json"]["model"] == "model-3"


# ---- Screening with engine=auto uses the chain ----

def test_screening_auto_uses_chain_and_records_serving_leg(monkeypatch):
    monkeypatch.setattr(
        candidate_ai, "gather_evidence",
        lambda website_url, search_url="", sleep_fn=None: {
            "pages": [{"url": website_url, "text": "We distribute Logitech remotes."}],
            "pages_checked": 1,
            "homepage_ok": True,
        },
    )
    seen = {}

    def fake_chain(messages, max_tokens=800, temperature=0.7, db=None):
        seen["max_tokens"] = max_tokens
        return json.dumps(AI_JSON), "custom_2", "openai/gpt-oss-120b"

    monkeypatch.setattr(ai_chain, "complete_with_provider", fake_chain)
    result = candidate_ai.screen_candidate(
        "https://testco.example.com", "Wholesale distributor.",
        sleep_fn=lambda s: None, engine="auto",
    )
    assert result["screened"] is True
    assert result["engine"] == "custom_2"
    assert result["score"] == 88
    assert seen["max_tokens"] == 1200


def test_screening_auto_records_agnes_when_it_serves(monkeypatch):
    monkeypatch.setattr(
        candidate_ai, "gather_evidence",
        lambda website_url, search_url="", sleep_fn=None: {
            "pages": [{"url": website_url, "text": "We distribute Logitech remotes."}],
            "pages_checked": 1,
            "homepage_ok": True,
        },
    )

    def fake_chain(messages, max_tokens=800, temperature=0.7, db=None):
        return json.dumps(AI_JSON), "agnes", "agnes-3.0-flash"

    monkeypatch.setattr(ai_chain, "complete_with_provider", fake_chain)
    result = candidate_ai.screen_candidate(
        "https://testco.example.com", sleep_fn=lambda s: None, engine="auto",
    )
    assert result["screened"] is True
    assert result["engine"] == "agnes"


def test_pick_engine_auto_and_unknown(monkeypatch):
    name, module = candidate_ai._pick_engine("auto")
    assert name == "auto"
    assert module is ai_chain
    # Unknown engine falls back to auto (the new default).
    assert candidate_ai._pick_engine("bogus")[0] == "auto"


def test_effective_screening_engine_defaults_to_auto(monkeypatch):
    db = SessionLocal()
    assert candidate_ai.effective_screening_engine(db) == "auto"
    app_settings.set_setting(db, "candidate_ai_engine", "agnes")
    assert candidate_ai.effective_screening_engine(db) == "agnes"
    db.close()
