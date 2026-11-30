"""Bright Data LinkedIn read-only check: fetch one public /in/
profile per high-fit candidate during enrichment and record the
verified name/position/city as evidence.

Rules under test (see brightdata-linkedin-brief-2026-11-30.md):
- No key -> the check is skipped, enrichment keeps links-only
  evidence (never an error, never a skipped candidate).
- A fetched profile lands in enrich_notes["linkedin_verified"]
  (name + position + city + url); ai_score / ai_fit are untouched.
- A snapshot_id response is polled until the records arrive.
- 400 / 401 / timeout never raise; evidence stays links-only.
- Company pages (/company/...) and any non-/in/ link are never
  fetched; at most one profile is fetched per candidate.
"""

import json
from datetime import datetime

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import AcquisitionCandidate, CandidateStatus
from app.services import brightdata, enrichment
from app.services.enrichment import enrich_candidate, verify_linkedin_profile

_OPEN_SESSIONS = []


@pytest.fixture(autouse=True)
def close_test_sessions():
    yield
    while _OPEN_SESSIONS:
        _OPEN_SESSIONS.pop().close()


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    _OPEN_SESSIONS.append(session)
    return session


def _candidate(db, **kw):
    data = dict(
        company_name="Acme Office Ltd",
        website="",
        country="Germany",
        city="",
        source_query="customs",
        snippet="",
        score=8,
        status=CandidateStatus.PENDING,
        discovered_at=datetime.utcnow(),
        notes="来源：海关数据",
        ai_fit="likely_distributor",
        ai_score=85,
        ai_contact_email="ai@acme.example.com",
        ai_screened_at=datetime.utcnow(),
    )
    data.update(kw)
    row = AcquisitionCandidate(**data)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


class _FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def _notes(db, row):
    db.refresh(row)
    return json.loads(row.enrich_notes or "{}")


_PROFILE_URL = "https://www.linkedin.com/in/jane-doe"
_COMPANY_URL = "https://www.linkedin.com/company/acme-office"
_JOBS_URL = "https://www.linkedin.com/jobs/view/123456"


# ---------------------------------------------------------------------------
# fetch_profile: key handling and the sync path
# ---------------------------------------------------------------------------


def test_fetch_profile_no_key_skips_without_http(monkeypatch):
    monkeypatch.setattr(brightdata, "_resolve_key", lambda: "")
    calls = []

    def _post(*args, **kwargs):
        calls.append(1)
        raise AssertionError("must not call the API without a key")

    assert brightdata.fetch_profile(_PROFILE_URL, _post=_post) is None
    assert calls == []


def test_fetch_profile_success_extracts_name_position_city(monkeypatch):
    monkeypatch.setattr(brightdata, "_resolve_key", lambda: "test-key")
    seen = {}

    def _post(url, params=None, headers=None, json=None, timeout=None):
        seen["url"] = url
        seen["params"] = params
        seen["auth"] = headers.get("Authorization")
        seen["body"] = json
        return _FakeResponse(200, [{
            "name": "Jane Doe",
            "current_title": "Procurement Manager",
            "city": "Hamburg",
            "url": _PROFILE_URL,
        }])

    out = brightdata.fetch_profile(_PROFILE_URL, _post=_post)
    assert out == {
        "name": "Jane Doe",
        "position": "Procurement Manager",
        "city": "Hamburg",
        "url": _PROFILE_URL,
    }
    # format=json is mandatory (without it the API answers 400),
    # and the key travels as a Bearer token, never in the URL.
    assert seen["params"]["format"] == "json"
    assert seen["params"]["dataset_id"] == "gd_l1viktl72bvl7bjuj0"
    assert seen["auth"] == "Bearer test-key"
    assert seen["body"] == [{"url": _PROFILE_URL}]
    assert "test-key" not in seen["url"]


def test_fetch_profile_snapshot_id_is_polled(monkeypatch):
    monkeypatch.setattr(brightdata, "_resolve_key", lambda: "test-key")
    polls = []

    def _post(url, params=None, headers=None, json=None, timeout=None):
        return _FakeResponse(200, {"snapshot_id": "snap-1"})

    def _get(url, headers=None, timeout=None):
        polls.append(url)
        if len(polls) == 1:
            return _FakeResponse(200, {"status": "running"})
        return _FakeResponse(200, [{
            "name": "Jane Doe",
            "position": "Head of Purchasing",
            "city": "Berlin",
            "url": _PROFILE_URL,
        }])

    out = brightdata.fetch_profile(
        _PROFILE_URL, _post=_post, _get=_get, _sleep=lambda s: None
    )
    assert out is not None
    assert out["name"] == "Jane Doe"
    assert out["position"] == "Head of Purchasing"
    assert polls and polls[0].endswith("/datasets/v3/snapshot/snap-1")


def test_fetch_profile_http_errors_and_timeout_return_none(monkeypatch):
    monkeypatch.setattr(brightdata, "_resolve_key", lambda: "test-key")

    def _post_400(*args, **kwargs):
        return _FakeResponse(400, {"error": "bad request"})

    def _post_401(*args, **kwargs):
        return _FakeResponse(401, {"error": "unauthorized"})

    def _post_timeout(*args, **kwargs):
        raise httpx.TimeoutException("timed out")

    assert brightdata.fetch_profile(_PROFILE_URL, _post=_post_400) is None
    assert brightdata.fetch_profile(_PROFILE_URL, _post=_post_401) is None
    assert brightdata.fetch_profile(_PROFILE_URL, _post=_post_timeout) is None


def test_fetch_profile_rejects_company_and_non_profile_urls(monkeypatch):
    monkeypatch.setattr(brightdata, "_resolve_key", lambda: "test-key")
    calls = []

    def _post(*args, **kwargs):
        calls.append(1)
        return _FakeResponse(200, [{"name": "Should Not Fetch"}])

    assert brightdata.fetch_profile(_COMPANY_URL, _post=_post) is None
    assert brightdata.fetch_profile(_JOBS_URL, _post=_post) is None
    assert brightdata.fetch_profile(
        "https://example.com/in/jane-doe", _post=_post
    ) is None
    assert calls == []


# ---------------------------------------------------------------------------
# Enrichment integration: one profile, links-only fallback, no score change
# ---------------------------------------------------------------------------


def test_enrich_verified_profile_lands_in_notes():
    db = _db()
    row = _candidate(db)

    def _search(query):
        return [
            {"title": "Jane Doe | LinkedIn", "url": _PROFILE_URL},
            {"title": "Acme Office | LinkedIn", "url": _COMPANY_URL},
        ]

    def _fetch(url):
        assert url == _PROFILE_URL
        return {
            "name": "Jane Doe",
            "position": "Procurement Manager",
            "city": "Hamburg",
            "url": _PROFILE_URL,
        }

    result = enrich_candidate(
        db, row, provider=None, search_fn=_search, brightdata_fn=_fetch
    )
    assert result["enriched"] is True
    notes = _notes(db, row)
    verified = notes.get("linkedin_verified") or {}
    assert verified["name"] == "Jane Doe"
    assert verified["position"] == "Procurement Manager"
    assert verified["city"] == "Hamburg"
    assert verified["url"] == _PROFILE_URL
    # Evidence only: the screening verdict is untouched.
    db.refresh(row)
    assert row.ai_score == 85
    assert row.ai_fit == "likely_distributor"


def test_enrich_failed_fetch_keeps_links_only_evidence():
    db = _db()
    row = _candidate(db)

    def _search(query):
        return [
            {"title": "Jane Doe | LinkedIn", "url": _PROFILE_URL},
            {"title": "Acme Office | LinkedIn", "url": _COMPANY_URL},
        ]

    result = enrich_candidate(
        db, row, provider=None, search_fn=_search,
        brightdata_fn=lambda url: None,
    )
    assert result["enriched"] is True
    notes = _notes(db, row)
    assert "linkedin_verified" not in notes
    assert len(notes.get("linkedin_links") or []) == 2


def test_enrich_company_links_are_never_fetched():
    db = _db()
    row = _candidate(db)
    calls = []

    def _search(query):
        return [
            {"title": "Acme Office | LinkedIn", "url": _COMPANY_URL},
            {"title": "Acme jobs", "url": _JOBS_URL},
        ]

    def _fetch(url):
        calls.append(url)
        return {"name": "X", "position": "Y", "city": "Z", "url": url}

    result = enrich_candidate(
        db, row, provider=None, search_fn=_search, brightdata_fn=_fetch
    )
    assert result["enriched"] is True
    assert calls == []
    assert "linkedin_verified" not in _notes(db, row)


def test_enrich_fetches_at_most_one_profile_per_candidate():
    db = _db()
    row = _candidate(db)
    calls = []

    def _search(query):
        return [
            {"title": "Jane Doe", "url": _PROFILE_URL},
            {"title": "John Smith",
             "url": "https://www.linkedin.com/in/john-smith"},
            {"title": "Mary Roe",
             "url": "https://www.linkedin.com/in/mary-roe"},
        ]

    def _fetch(url):
        calls.append(url)
        return {"name": "Jane Doe", "position": "Buyer",
                "city": "Munich", "url": url}

    enrich_candidate(
        db, row, provider=None, search_fn=_search, brightdata_fn=_fetch
    )
    assert calls == [_PROFILE_URL]


def test_verify_linkedin_profile_picks_first_in_link_only():
    links = [
        {"title": "Acme", "url": _COMPANY_URL},
        {"title": "Jane", "url": _PROFILE_URL},
        {"title": "John", "url": "https://www.linkedin.com/in/john-smith"},
    ]
    calls = []
    out = verify_linkedin_profile(
        links, fetch_fn=lambda url: calls.append(url) or {"name": "Jane"}
    )
    assert out == {"name": "Jane"}
    assert calls == [_PROFILE_URL]
    assert verify_linkedin_profile([{"url": _COMPANY_URL}], fetch_fn=lambda u: {}) is None
    assert verify_linkedin_profile([], fetch_fn=lambda u: {}) is None


def test_enrich_without_key_keeps_links_only(monkeypatch):
    monkeypatch.setattr(brightdata, "_resolve_key", lambda: "")
    db = _db()
    row = _candidate(db)

    def _search(query):
        return [{"title": "Jane Doe | LinkedIn", "url": _PROFILE_URL}]

    result = enrich_candidate(db, row, provider=None, search_fn=_search)
    assert result["enriched"] is True
    notes = _notes(db, row)
    assert "linkedin_verified" not in notes
    assert len(notes.get("linkedin_links") or []) == 1
