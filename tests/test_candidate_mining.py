"""Candidate mining (phase 2, free route): provider parsing, dedup,
scoring, review flow, worker isolation, migration.

All buyer data here is fake (example.com / test companies) — the real
buyer lists are never written into code or tests.
"""

from datetime import datetime
from types import SimpleNamespace

import pytest

import httpx

from app.config import settings
from app.models import (
    AcquisitionCandidate,
    AcquisitionLead,
    CandidateStatus,
    Company,
    LeadStatus,
    OutreachSequence,
)
from app.models.opportunity import OpportunityStage
from app.services import candidate_mining as mining
from app.services.candidate_mining import (
    BraveProvider,
    DuckDuckGoProvider,
    GoogleProvider,
    ProviderError,
    SerperProvider,
)


# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------

def _db():
    """A throwaway session on the test database (same pattern as
    test_acquisition.py: every session is tracked and closed by the
    autouse fixture below)."""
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


@pytest.fixture(autouse=True)
def reset_rotation():
    mining.reset_query_cursor()
    yield
    mining.reset_query_cursor()


def _candidate(db, **kw):
    data = {
        "company_name": "Test Candidate Ltd",
        "website": "https://candidate.example.com",
        "country": "Brazil",
        "city": "",
        "source_query": "wireless presentation remote distributor Brazil",
        "snippet": "Wholesale distributor of presentation remotes.",
        "score": 8,
        "status": CandidateStatus.PENDING,
        "discovered_at": datetime.utcnow(),
        "notes": "来源：https://candidate.example.com/remotes",
    }
    data.update(kw)
    candidate = AcquisitionCandidate(**data)
    db.add(candidate)
    db.commit()
    db.refresh(candidate)
    return candidate


class _FakeProvider:
    """A search provider returning canned results per query."""

    def __init__(self, by_query):
        self.by_query = by_query
        self.calls: list[str] = []

    def search(self, query):
        self.calls.append(query)
        out = self.by_query.get(query)
        if isinstance(out, Exception):
            raise out
        return [dict(r) for r in (out or [])]


def _result(url, title="Test Distributor Ltd | Office Supplies",
            snippet="Wholesale distributor of presentation remotes."):
    return {"title": title, "url": url, "snippet": snippet}


# ---------------------------------------------------------------------
# Domain helpers, blocklist, scoring, naming
# ---------------------------------------------------------------------

def test_normalize_domain():
    assert mining.normalize_domain("https://WWW.Example.COM/path/") == "example.com"
    assert mining.normalize_domain("example.com") == "example.com"
    assert mining.normalize_domain("www.example.com") == "example.com"
    assert mining.normalize_domain("https://sub.example.com/") == "sub.example.com"
    assert mining.normalize_domain("") == ""
    assert mining.normalize_domain("not a url at all") == "not a url at all"


def test_is_blocked_domain():
    for host in (
        "amazon.com",
        "amazon.co.uk",
        "www.amazon.de",
        "ebay.com",
        "aliexpress.com",
        "alibaba.com",
        "logitech.com",
        "facebook.com",
        "linkedin.com",
        "youtube.com",
        "google.com",
        "duckduckgo.com",
        "gnker.com",
        "x.com",
        "made-in-china.com",
    ):
        assert mining.is_blocked_domain(host), host
    for host in (
        "testdistributor.example.com",
        "office-land.example.com",
        "amazonas-office.example.com",
        "example.com",
    ):
        assert not mining.is_blocked_domain(host), host
    assert mining.is_blocked_domain("")


def test_score_result():
    high = mining.score_result(
        "Test Distributor Ltd",
        "Wholesale distributor of Logitech presentation remotes, B2B supply.",
    )
    low = mining.score_result("Some Shop", "Buy gadgets online.")
    assert high > low
    assert high >= 3 + 3 + 2 + 2 + 2  # distributor + wholesale + b2b + logitech + presentation remote
    assert low == 0


def test_company_name_from_title():
    assert mining.company_name_from_title(
        "Example Distributor Ltd | Office & IT Supplies", "exampledist.example.com"
    ) == "Example Distributor Ltd"
    assert mining.company_name_from_title(
        "Fakeco Trading - IT Distributor", "fakeco.example.com"
    ) == "Fakeco Trading"
    # A product-named title falls back to the domain.
    assert mining.company_name_from_title(
        "Logitech R500s - Best Prices", "bestshop.example.com"
    ) == "Bestshop"
    assert mining.company_name_from_title("", "office-land.example.com") == "Office Land"


# ---------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------

DDG_HTML = """
<html><body>
<div class="result results_links results_links_deep web-result">
<div class="links_main links_deep result__body">
<h2 class="result__title"><a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.testdistributor.example.com%2Fremotes&amp;rut=abc">Test Distributor Ltd | Office Supplies</a></h2>
<a class="result__snippet" href="https://www.testdistributor.example.com/remotes">Leading wholesale distributor of presentation remotes.</a>
</div></div>
<div class="result results_links results_links_deep web-result">
<div class="links_main links_deep result__body">
<h2 class="result__title"><a rel="nofollow" class="result__a" href="https://plain.example.com/shop">Plain Shop - Electronics</a></h2>
<a class="result__snippet" href="https://plain.example.com/shop">Retailer of office electronics.</a>
</div></div>
</body></html>
"""


def test_parse_ddg_html_extracts_uddg_links_and_snippets():
    results = mining.parse_ddg_html(DDG_HTML)
    assert len(results) == 2
    assert results[0]["url"] == "https://www.testdistributor.example.com/remotes"
    assert results[0]["title"] == "Test Distributor Ltd | Office Supplies"
    assert results[0]["snippet"] == "Leading wholesale distributor of presentation remotes."
    assert results[1]["url"] == "https://plain.example.com/shop"
    assert results[1]["title"] == "Plain Shop - Electronics"


def test_parse_ddg_html_empty_and_garbage():
    assert mining.parse_ddg_html("") == []
    assert mining.parse_ddg_html("<html><body>no results here</body></html>") == []


def test_ddg_provider_parses_page(monkeypatch):
    def fake_get(url, params=None, headers=None, timeout=None):
        assert "duckduckgo.com" in url
        assert params["q"] == "wireless presentation remote distributor Brazil"
        return SimpleNamespace(status_code=200, text=DDG_HTML)

    monkeypatch.setattr(httpx, "get", fake_get)
    results = DuckDuckGoProvider().search(
        "wireless presentation remote distributor Brazil"
    )
    assert len(results) == 2
    assert results[0]["url"].startswith("https://www.testdistributor.example.com")


def test_ddg_provider_non_200_raises(monkeypatch):
    monkeypatch.setattr(
        httpx, "get", lambda *a, **k: SimpleNamespace(status_code=429, text="")
    )
    with pytest.raises(ProviderError, match="429"):
        DuckDuckGoProvider().search("wireless presentation remote distributor Brazil")


def test_ddg_provider_http_error_raises(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("connection refused", request=None)

    monkeypatch.setattr(httpx, "get", boom)
    with pytest.raises(ProviderError):
        DuckDuckGoProvider().search("wireless presentation remote distributor Brazil")


def test_brave_provider_parses_json(monkeypatch):
    payload = {
        "results": [
            {
                "title": "Brave Distributor",
                "url": "https://brave-dist.example.com",
                "description": "B2B supplier of presentation remotes.",
            }
        ]
    }

    def fake_get(url, params=None, headers=None, timeout=None):
        assert "api.search.brave.com" in url
        assert headers["X-Subscription-Token"] == "test-brave-key"
        return SimpleNamespace(status_code=200, json=lambda: payload)

    monkeypatch.setattr(httpx, "get", fake_get)
    results = BraveProvider("test-brave-key").search("wireless presenter distributor")
    assert len(results) == 1
    assert results[0]["url"] == "https://brave-dist.example.com"
    assert results[0]["snippet"] == "B2B supplier of presentation remotes."


def test_brave_provider_non_200_raises(monkeypatch):
    monkeypatch.setattr(
        httpx, "get", lambda *a, **k: SimpleNamespace(status_code=403, json=lambda: {})
    )
    with pytest.raises(ProviderError, match="403"):
        BraveProvider("bad-key").search("x")


def test_get_provider_prefers_brave_when_key_set(monkeypatch):
    monkeypatch.setattr(settings, "brave_api_key", "")
    assert isinstance(mining.get_provider(), DuckDuckGoProvider)
    monkeypatch.setattr(settings, "brave_api_key", "some-key")
    provider = mining.get_provider()
    assert isinstance(provider, BraveProvider)
    assert provider.api_key == "some-key"


GOOGLE_PAYLOAD = {
    "items": [
        {
            "title": "Google Distributor Ltd",
            "link": "https://google-dist.example.com",
            "snippet": "Wholesale distributor of presentation remotes.",
        },
        {
            "title": "No Link Result",
            "snippet": "This one has no link and must be skipped.",
        },
    ]
}


def test_google_provider_maps_items(monkeypatch):
    def fake_get(url, params=None, headers=None, timeout=None):
        assert "www.googleapis.com/customsearch/v1" in url
        assert params["key"] == "test-google-key"
        assert params["cx"] == "test-cx"
        assert params["q"] == "wireless presenter distributor"
        assert params["num"] == 10
        return SimpleNamespace(status_code=200, json=lambda: GOOGLE_PAYLOAD)

    monkeypatch.setattr(httpx, "get", fake_get)
    results = GoogleProvider("test-google-key", "test-cx").search(
        "wireless presenter distributor"
    )
    assert len(results) == 1
    assert results[0]["title"] == "Google Distributor Ltd"
    assert results[0]["href"] == "https://google-dist.example.com"
    assert results[0]["url"] == "https://google-dist.example.com"
    assert results[0]["snippet"] == "Wholesale distributor of presentation remotes."


def test_google_provider_empty_items_returns_empty(monkeypatch):
    monkeypatch.setattr(
        httpx,
        "get",
        lambda *a, **k: SimpleNamespace(status_code=200, json=lambda: {"items": []}),
    )
    assert GoogleProvider("k", "cx").search("x") == []
    monkeypatch.setattr(
        httpx,
        "get",
        lambda *a, **k: SimpleNamespace(status_code=200, json=lambda: {}),
    )
    assert GoogleProvider("k", "cx").search("x") == []


def test_google_provider_non_200_raises(monkeypatch):
    monkeypatch.setattr(
        httpx, "get", lambda *a, **k: SimpleNamespace(status_code=403, json=lambda: {})
    )
    with pytest.raises(ProviderError, match="403"):
        GoogleProvider("bad-key", "cx").search("x")


def test_google_provider_http_error_raises(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("connection refused", request=None)

    monkeypatch.setattr(httpx, "get", boom)
    with pytest.raises(ProviderError):
        GoogleProvider("k", "cx").search("x")


def test_get_provider_priority_google_brave_ddg(monkeypatch):
    # Brave beats Google, Google beats DuckDuckGo. (Google used to
    # beat Brave; the order changed when Serper became the default
    # and Google's API died — Google is kept only as a branch, see
    # GoogleProvider.)
    monkeypatch.setattr(settings, "serper_api_key", "")
    monkeypatch.setattr(settings, "google_search_api_key", "g-key")
    monkeypatch.setattr(settings, "google_search_cx", "g-cx")
    monkeypatch.setattr(settings, "brave_api_key", "b-key")
    provider = mining.get_provider()
    assert isinstance(provider, BraveProvider)
    assert provider.api_key == "b-key"
    # Missing Brave key falls back to Google (key + cx).
    monkeypatch.setattr(settings, "brave_api_key", "")
    provider = mining.get_provider()
    assert isinstance(provider, GoogleProvider)
    assert provider.api_key == "g-key"
    assert provider.cx == "g-cx"
    # Missing cx falls back to DuckDuckGo.
    monkeypatch.setattr(settings, "google_search_cx", "")
    assert isinstance(mining.get_provider(), DuckDuckGoProvider)
    # Missing key falls back to DuckDuckGo as well.
    monkeypatch.setattr(settings, "google_search_cx", "g-cx")
    monkeypatch.setattr(settings, "google_search_api_key", "")
    assert isinstance(mining.get_provider(), DuckDuckGoProvider)


SERPER_PAYLOAD = {
    "organic": [
        {
            "title": "Serper Distributor Ltd",
            "link": "https://serper-dist.example.com",
            "snippet": "Wholesale distributor of presentation remotes.",
            "position": 1,
        },
        {
            "title": "No Link Result",
            "snippet": "This one has no link and must be skipped.",
        },
    ]
}


def test_serper_provider_maps_organic(monkeypatch):
    def fake_post(url, json=None, headers=None, timeout=None):
        assert "google.serper.dev/search" in url
        assert headers["X-API-KEY"] == "test-serper-key"
        assert json["q"] == "wireless presenter distributor"
        assert json["num"] == 10
        return SimpleNamespace(status_code=200, json=lambda: SERPER_PAYLOAD)

    monkeypatch.setattr(httpx, "post", fake_post)
    results = SerperProvider("test-serper-key").search(
        "wireless presenter distributor"
    )
    assert len(results) == 1
    assert results[0]["title"] == "Serper Distributor Ltd"
    assert results[0]["href"] == "https://serper-dist.example.com"
    assert results[0]["url"] == "https://serper-dist.example.com"
    assert results[0]["snippet"] == "Wholesale distributor of presentation remotes."


def test_serper_provider_empty_organic_returns_empty(monkeypatch):
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *a, **k: SimpleNamespace(
            status_code=200, json=lambda: {"organic": []}
        ),
    )
    assert SerperProvider("k").search("x") == []
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *a, **k: SimpleNamespace(status_code=200, json=lambda: {}),
    )
    assert SerperProvider("k").search("x") == []


def test_serper_provider_non_200_raises(monkeypatch):
    monkeypatch.setattr(
        httpx, "post", lambda *a, **k: SimpleNamespace(status_code=403, json=lambda: {})
    )
    with pytest.raises(ProviderError, match="403"):
        SerperProvider("bad-key").search("x")


def test_serper_provider_http_error_raises(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("connection refused", request=None)

    monkeypatch.setattr(httpx, "post", boom)
    with pytest.raises(ProviderError):
        SerperProvider("k").search("x")


def test_get_provider_priority_serper_brave_google_ddg(monkeypatch):
    # Serper beats Brave, Brave beats Google, Google beats DuckDuckGo.
    monkeypatch.setattr(settings, "serper_api_key", "s-key")
    monkeypatch.setattr(settings, "brave_api_key", "b-key")
    monkeypatch.setattr(settings, "google_search_api_key", "g-key")
    monkeypatch.setattr(settings, "google_search_cx", "g-cx")
    provider = mining.get_provider()
    assert isinstance(provider, SerperProvider)
    assert provider.api_key == "s-key"
    # Missing Serper key falls back to Brave.
    monkeypatch.setattr(settings, "serper_api_key", "")
    provider = mining.get_provider()
    assert isinstance(provider, BraveProvider)
    # Missing Brave key falls back to Google (key + cx).
    monkeypatch.setattr(settings, "brave_api_key", "")
    provider = mining.get_provider()
    assert isinstance(provider, GoogleProvider)
    # Missing Google cx falls back to DuckDuckGo.
    monkeypatch.setattr(settings, "google_search_cx", "")
    assert isinstance(mining.get_provider(), DuckDuckGoProvider)


# ---------------------------------------------------------------------
# Query rotation
# ---------------------------------------------------------------------

def test_next_queries_rotates_and_wraps():
    first = mining.next_queries(6)
    assert len(first) == 6
    assert all(isinstance(q, tuple) and len(q) == 2 for q in first)
    assert first[0][0] == "Brazil"  # rotation starts at the top
    second = mining.next_queries(6)
    assert second[0] != first[0]
    assert not set(first) & set(second)
    # Asking for more than the list returns one full round, wrapping.
    total = len(mining.MINING_QUERIES)
    rest = mining.next_queries(100)
    assert len(rest) == total
    assert rest[0] == mining.MINING_QUERIES[12]
    assert rest[10] == mining.MINING_QUERIES[22]
    assert rest[11] == mining.MINING_QUERIES[0]
    # After a full round the cursor is back where the round started.
    assert mining.next_queries(1)[0] == mining.MINING_QUERIES[12]
    # And a reset starts at the top again.
    mining.reset_query_cursor()
    assert mining.next_queries(1)[0] == first[0]


def test_mining_queries_cover_uncovered_countries():
    countries = {country for country, _ in mining.MINING_QUERIES}
    for expected in (
        "Brazil", "Sweden", "Norway", "Austria", "Switzerland", "Ireland",
        "Romania", "Israel", "Saudi Arabia", "Qatar", "Japan", "South Korea",
        "Taiwan", "Hong Kong", "Tanzania", "Zambia", "Senegal",
        "Côte d'Ivoire", "Angola", "Botswana", "Namibia", "Cameroon", "Turkey",
    ):
        assert expected in countries
    assert len(mining.MINING_QUERIES) == len(countries)  # no duplicates


# ---------------------------------------------------------------------
# Mining run
# ---------------------------------------------------------------------

def test_mine_candidates_inserts_pending():
    db = _db()
    provider = _FakeProvider(
        {
            "wireless presentation remote distributor Brazil": [
                _result("https://www.testdistributor.example.com/remotes"),
                _result("https://plain.example.com/shop", "Plain Shop",
                        "Retailer of office electronics."),
            ],
        }
    )
    stats = mining.mine_candidates(
        db,
        provider=provider,
        queries=[("Brazil", "wireless presentation remote distributor Brazil")],
        sleep_fn=lambda s: None,
    )
    assert stats["skipped"] is False
    assert stats["queries_run"] == 1
    assert stats["results"] == 2
    assert stats["new_candidates"] == 2
    rows = db.query(AcquisitionCandidate).order_by(AcquisitionCandidate.score.desc()).all()
    assert len(rows) == 2
    assert rows[0].company_name == "Test Distributor Ltd"
    assert rows[0].website == "https://testdistributor.example.com"
    assert rows[0].country == "Brazil"
    assert rows[0].status == CandidateStatus.PENDING
    assert rows[0].score > rows[1].score  # distributor signals outscore a plain retailer
    assert rows[0].source_query == "wireless presentation remote distributor Brazil"
    assert "testdistributor.example.com/remotes" in rows[0].notes
    assert rows[0].discovered_at is not None


def test_mine_candidates_dedups_within_run_and_across_sources():
    db = _db()
    db.add(Company(name="Existing Corp", website="https://existing.example.com"))
    lead = AcquisitionLead(
        company_name="Old Lead Ltd",
        website="https://oldlead.example.com",
        status=LeadStatus.NEW,
    )
    db.add(lead)
    _candidate(db, website="https://seen.example.com")
    db.commit()
    provider = _FakeProvider(
        {
            "q1": [
                _result("https://www.testdistributor.example.com/remotes"),
                _result("https://testdistributor.example.com/other"),  # same domain, same run
                _result("https://existing.example.com/page"),  # CRM company
                _result("https://oldlead.example.com/"),  # imported lead
                _result("https://seen.example.com/"),  # existing candidate
                _result("https://www.amazon.com/dp/x", "Amazon", "Buy it here."),  # blocked
                _result("https://logitech.com/products", "Logitech", "Official store."),  # blocked
            ],
        }
    )
    stats = mining.mine_candidates(
        db, provider=provider, queries=[("Brazil", "q1")], sleep_fn=lambda s: None
    )
    assert stats["new_candidates"] == 1
    assert db.query(AcquisitionCandidate).count() == 2  # the seeded one + the new one


def test_mine_candidates_all_queries_fail_is_skipped():
    db = _db()
    provider = _FakeProvider(
        {"q1": ProviderError("DuckDuckGo 返回 HTTP 429")}
    )
    stats = mining.mine_candidates(
        db, provider=provider, queries=[("Brazil", "q1")], sleep_fn=lambda s: None
    )
    assert stats["skipped"] is True
    assert stats["queries_run"] == 0
    assert stats["errors"]
    assert db.query(AcquisitionCandidate).count() == 0


def test_mine_candidates_partial_failure_continues():
    db = _db()
    provider = _FakeProvider(
        {
            "q1": ProviderError("boom"),
            "q2": [_result("https://www.testdistributor.example.com/remotes")],
        }
    )
    stats = mining.mine_candidates(
        db,
        provider=provider,
        queries=[("Brazil", "q1"), ("Sweden", "q2")],
        sleep_fn=lambda s: None,
    )
    assert stats["skipped"] is False
    assert stats["queries_run"] == 1
    assert stats["new_candidates"] == 1
    assert len(stats["errors"]) == 1


def test_mine_candidates_disabled(monkeypatch):
    db = _db()
    monkeypatch.setattr(settings, "candidate_mining_enabled", False)
    provider = _FakeProvider(
        {"q1": [_result("https://www.testdistributor.example.com/remotes")]}
    )
    stats = mining.mine_candidates(
        db, provider=provider, queries=[("Brazil", "q1")], sleep_fn=lambda s: None
    )
    assert stats["skipped"] is True
    assert provider.calls == []
    assert db.query(AcquisitionCandidate).count() == 0


def test_mine_candidates_sleeps_between_queries_only():
    db = _db()
    sleeps: list[float] = []
    provider = _FakeProvider({"q1": [], "q2": [], "q3": []})
    mining.mine_candidates(
        db,
        provider=provider,
        queries=[("Brazil", "q1"), ("Sweden", "q2"), ("Norway", "q3")],
        sleep_fn=sleeps.append,
    )
    assert sleeps == [5, 5]  # between queries, not after the last one


# ---------------------------------------------------------------------
# Review: approve / reject
# ---------------------------------------------------------------------

def test_approve_candidate_creates_lead_company_opportunity():
    db = _db()
    candidate = _candidate(db)
    result = mining.approve_candidate(db, candidate)
    assert result["created"] == 1
    assert candidate.status == CandidateStatus.IMPORTED
    assert candidate.reviewed_at is not None
    assert "已导入为线索" in candidate.notes
    lead = db.query(AcquisitionLead).filter(
        AcquisitionLead.company_name == "Test Candidate Ltd"
    ).first()
    assert lead is not None
    assert lead.status == LeadStatus.NEW
    assert lead.source == "search-mining"
    assert lead.lead_score == 8
    assert lead.company_id is not None
    assert lead.opportunity_id is not None
    assert lead.contact_email == ""  # candidates carry no email
    company = db.query(Company).filter(Company.id == lead.company_id).first()
    assert company is not None
    assert company.website == "https://candidate.example.com"
    # No sequence starts without a contact email.
    assert (
        db.query(OutreachSequence).filter(OutreachSequence.lead_id == lead.id).count()
        == 0
    )
    from app.models import Opportunity

    opp = db.query(Opportunity).filter(Opportunity.id == lead.opportunity_id).first()
    assert opp.stage == OpportunityStage.INQUIRY


def test_approve_candidate_carries_ai_contact_email():
    db = _db()
    candidate = _candidate(db, ai_contact_email="Buyer@Candidate.Example.com")
    result = mining.approve_candidate(db, candidate)
    assert result["created"] == 1
    assert candidate.status == CandidateStatus.IMPORTED
    assert "buyer@candidate.example.com 已带入" in candidate.notes
    lead = db.query(AcquisitionLead).filter(
        AcquisitionLead.company_name == "Test Candidate Ltd"
    ).first()
    assert lead is not None
    # Normalised to lowercase; the Person is created and the 3-step
    # sequence starts at once.
    assert lead.contact_email == "buyer@candidate.example.com"
    assert lead.person_id is not None
    from app.models import Person

    person = db.query(Person).filter(Person.id == lead.person_id).first()
    assert person is not None
    assert person.company_id == lead.company_id
    assert person.email == "buyer@candidate.example.com"
    assert (
        db.query(OutreachSequence).filter(OutreachSequence.lead_id == lead.id).count()
        == 1
    )


def test_approve_candidate_ignores_invalid_ai_contact_email():
    db = _db()
    candidate = _candidate(db, ai_contact_email="not-an-email")
    result = mining.approve_candidate(db, candidate)
    assert result["created"] == 1
    lead = db.query(AcquisitionLead).filter(
        AcquisitionLead.company_name == "Test Candidate Ltd"
    ).first()
    assert lead is not None
    assert lead.contact_email == ""
    assert lead.person_id is None
    assert (
        db.query(OutreachSequence).filter(OutreachSequence.lead_id == lead.id).count()
        == 0
    )


def test_approve_candidate_idempotent():
    db = _db()
    candidate = _candidate(db)
    first = mining.approve_candidate(db, candidate)
    assert first["created"] == 1
    second = mining.approve_candidate(db, candidate)
    assert second.get("already") is True
    assert second["created"] == 0
    assert (
        db.query(AcquisitionLead)
        .filter(AcquisitionLead.company_name == "Test Candidate Ltd")
        .count()
        == 1
    )


def test_approve_candidate_marks_rejected_when_already_in_crm():
    db = _db()
    db.add(Company(name="Test Candidate Ltd", website="https://candidate.example.com"))
    db.commit()
    candidate = _candidate(db)
    result = mining.approve_candidate(db, candidate)
    assert result["created"] == 0
    assert candidate.status == CandidateStatus.REJECTED
    assert "已存在于 CRM" in candidate.notes
    assert (
        db.query(AcquisitionLead)
        .filter(AcquisitionLead.company_name == "Test Candidate Ltd")
        .count()
        == 0
    )


def test_reject_candidate():
    db = _db()
    candidate = _candidate(db)
    mining.reject_candidate(db, candidate)
    assert candidate.status == CandidateStatus.REJECTED
    assert candidate.reviewed_at is not None
    # Second reject is a no-op.
    mining.reject_candidate(db, candidate)
    assert candidate.status == CandidateStatus.REJECTED


# ---------------------------------------------------------------------
# Router: review page + approve/reject
# ---------------------------------------------------------------------

def test_candidates_page_renders(client):
    db = _db()
    _candidate(db)
    resp = client.get("/acquisition/candidates")
    assert resp.status_code == 200
    assert "待审候选" in resp.text
    assert "Test Candidate Ltd" in resp.text
    assert "candidate.example.com" in resp.text
    assert "通过" in resp.text
    assert "丢弃" in resp.text


def test_candidates_page_status_filter(client):
    db = _db()
    _candidate(db, company_name="Pending Co", website="https://pending.example.com")
    _candidate(
        db,
        company_name="Rejected Co",
        website="https://rejected.example.com",
        status=CandidateStatus.REJECTED,
    )
    resp = client.get("/acquisition/candidates?status=rejected")
    assert resp.status_code == 200
    assert "Rejected Co" in resp.text
    assert "Pending Co" not in resp.text


def test_candidates_approve_route(client):
    db = _db()
    candidate = _candidate(db)
    resp = client.post(
        f"/acquisition/candidates/{candidate.id}/approve", follow_redirects=False
    )
    assert resp.status_code == 303
    db.refresh(candidate)
    assert candidate.status == CandidateStatus.IMPORTED
    assert (
        db.query(AcquisitionLead)
        .filter(AcquisitionLead.company_name == "Test Candidate Ltd")
        .count()
        == 1
    )


def test_candidates_reject_route(client):
    db = _db()
    candidate = _candidate(db)
    resp = client.post(
        f"/acquisition/candidates/{candidate.id}/reject", follow_redirects=False
    )
    assert resp.status_code == 303
    db.refresh(candidate)
    assert candidate.status == CandidateStatus.REJECTED


def test_dashboard_shows_pending_candidates(client):
    db = _db()
    _candidate(db)
    resp = client.get("/acquisition")
    assert resp.status_code == 200
    assert "待审候选" in resp.text
    assert "待审候选（1）" in resp.text


# ---------------------------------------------------------------------
# Worker isolation
# ---------------------------------------------------------------------

def test_worker_due_check_respects_enabled_flag(monkeypatch):
    import app.worker as worker_module

    monkeypatch.setattr(worker_module, "_last_candidate_mining_at", None)
    monkeypatch.setattr(settings, "candidate_mining_enabled", False)
    assert worker_module._candidate_mining_due() is False
    monkeypatch.setattr(settings, "candidate_mining_enabled", True)
    assert worker_module._candidate_mining_due() is True
    monkeypatch.setattr(worker_module, "_last_candidate_mining_at", 1000000.0)
    monkeypatch.setattr(settings, "candidate_mining_interval_hours", 24)
    # Just ran (monotonic now is far below 24h after the fake stamp
    # only when the stamp is recent; use a stamp of "now" instead).
    import time as _time

    monkeypatch.setattr(worker_module, "_last_candidate_mining_at", _time.monotonic())
    assert worker_module._candidate_mining_due() is False


# ---------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------

def test_migration_creates_candidates_table(tmp_path, monkeypatch):
    """Upgrade to head, single head, and a downgrade/upgrade round trip
    on a throwaway SQLite file. Head is now b8e4f2a6c913 (presenter spec fields)."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect

    db_url = f"sqlite:///{tmp_path}/cand-mig.sqlite3"
    monkeypatch.setenv("DATABASE_URL", db_url)
    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    assert ScriptDirectory.from_config(cfg).get_heads() == ["c9d8e7f6a501"]  # messenger channel migration
    command.upgrade(cfg, "head")
    inspector = inspect(create_engine(db_url))
    assert "acquisition_candidates" in inspector.get_table_names()
    assert "app_settings" in inspector.get_table_names()
    command.downgrade(cfg, "9321fffbe795")
    names = inspect(create_engine(db_url)).get_table_names()
    assert "acquisition_candidates" not in names
    assert "app_settings" not in names
    assert "acquisition_leads" in names
    command.upgrade(cfg, "head")
    assert "acquisition_candidates" in inspect(create_engine(db_url)).get_table_names()
    assert "app_settings" in inspect(create_engine(db_url)).get_table_names()
