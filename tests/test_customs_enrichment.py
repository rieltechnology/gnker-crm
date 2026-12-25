"""Customs enrichment pipeline: customs-list import, Hunter email enrichment,
LinkedIn public-search evidence, and verified-email carry-through on approve.

Rules under test (see customs-enrichment-brief-2026-11-30.md):
- A customs list only ever creates AcquisitionCandidate rows -- never a lead,
  company or opportunity.
- Enrichment runs only for screened, high-fit candidates; without a Hunter key
  it still works and marks every email "unverified".
- An unverified (guessed or crawled) email is never carried into a Person on
  approve; a Hunter-verified enriched email is, and it wins over the AI email.
- LinkedIn is public-search evidence only: the pipeline records public links
  and never logs in to LinkedIn.
"""

import json
from datetime import datetime

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import Base
from app.models import (
    AcquisitionCandidate,
    AcquisitionLead,
    CandidateStatus,
    Company,
    LeadStatus,
    Opportunity,
    OutreachSequence,
    Person,
)
from app.services import acquisition as acq_svc
from app.services import app_settings, enrichment, hunter
from app.services.candidate_mining import approve_candidate
from app.services.enrichment import (
    enrich_candidate,
    enrich_pending_candidates,
    is_high_fit,
)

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
        website="https://acme.example.com",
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


# ---------------------------------------------------------------------------
# Customs import parsing
# ---------------------------------------------------------------------------


def test_parse_customs_text_lines_comments_and_pipes():
    rows = acq_svc.parse_customs_text(
        "# comment\n"
        "Acme Office Ltd | Germany | https://acme.example.com\n"
        "Beta BV | Netherlands\n"
        "\n"
        "Gamma GmbH\n"
    )
    assert len(rows) == 3
    assert rows[0]["company_name"] == "Acme Office Ltd"
    assert rows[0]["country"] == "Germany"
    assert rows[0]["website"] == "https://acme.example.com"
    assert rows[1]["country"] == "Netherlands"
    assert rows[1]["website"] == ""
    assert rows[2]["country"] == ""


def test_parse_customs_payload_csv_json_and_empty():
    csv_rows = acq_svc.parse_customs_payload(
        "company_name,country,website\nAcme Office Ltd,Germany,https://acme.example.com\n"
    )
    assert len(csv_rows) == 1 and csv_rows[0]["company_name"] == "Acme Office Ltd"
    json_rows = acq_svc.parse_customs_payload(
        json.dumps(
            [
                {
                    "company_name": "Beta BV",
                    "country": "Netherlands",
                    "website": "https://beta.example.nl",
                }
            ]
        )
    )
    assert len(json_rows) == 1 and json_rows[0]["country"] == "Netherlands"
    assert acq_svc.parse_customs_payload("   ") == []
    with pytest.raises(ValueError):
        acq_svc.parse_customs_payload("[not valid json")


def test_customs_preview_flags_duplicates():
    db = _db()
    _candidate(db, company_name="Acme Office Ltd", website="https://acme.example.com")
    _candidate(db, company_name="Delta Srl", website="https://acme.example.com")
    db.add(Company(name="Echo AG", website="https://echo.example.de"))
    db.add(AcquisitionLead(company_name="Foxtrot GmbH", website=""))
    db.commit()
    rows = [
        {"company_name": "Acme Office Ltd", "country": "", "website": ""},
        {"company_name": "Other Name", "country": "", "website": "https://acme.example.com"},
        {"company_name": "Echo AG", "country": "", "website": ""},
        {"company_name": "Foxtrot GmbH", "country": "", "website": ""},
        {"company_name": "Fresh Co", "country": "France", "website": "https://fresh.example.fr"},
        {"company_name": "Fresh Co", "country": "France", "website": "https://fresh.example.fr"},
    ]
    preview = acq_svc.preview_customs_import(db, rows)
    assert preview[0]["status"] == "duplicate_candidate"  # same name
    assert preview[1]["status"] == "duplicate_candidate"  # same domain
    assert preview[2]["status"] == "duplicate_company"
    assert preview[3]["status"] == "duplicate_lead"
    assert preview[4]["status"] == "new"
    assert preview[5]["status"] == "duplicate_candidate"  # in-batch repeat


def test_customs_confirm_creates_candidates_only_and_is_idempotent():
    db = _db()
    rows = acq_svc.parse_customs_text(
        "Acme Office Ltd | Germany | https://acme.example.com\n"
        "Beta BV | Netherlands\n"
    )
    result = acq_svc.confirm_customs_import(db, rows)
    assert result["created"] == 2
    assert result["skipped_candidate"] == 0
    created = db.query(AcquisitionCandidate).all()
    assert len(created) == 2
    assert all(c.status == CandidateStatus.PENDING for c in created)
    assert all(c.source_query == "海关数据导入·海关数据" for c in created)
    assert db.query(AcquisitionLead).count() == 0
    assert db.query(Company).count() == 0
    assert db.query(Opportunity).count() == 0
    # Second run: everything is already in the queue, nothing new is created.
    again = acq_svc.confirm_customs_import(db, rows)
    assert again["created"] == 0
    assert again["skipped_candidate"] == 2
    assert db.query(AcquisitionCandidate).count() == 2


def test_customs_import_routes(client):
    payload = (
        "Acme Office Ltd | Germany | https://acme.example.com\n"
        "Beta BV | Netherlands\n"
    )
    preview = client.post(
        "/acquisition/import/customs/preview", data={"payload": payload}
    )
    assert preview.status_code == 200
    assert "进候选队列" in preview.text
    confirm = client.post(
        "/acquisition/import/customs/confirm", data={"payload": payload}
    )
    assert confirm.status_code == 200
    assert "进候选队列 2 家" in confirm.text


# ---------------------------------------------------------------------------
# Enrichment guards
# ---------------------------------------------------------------------------


def test_enrich_refuses_unscreened_candidate():
    db = _db()
    row = _candidate(db, ai_screened_at=None, ai_score=0, ai_fit="")
    result = enrich_candidate(db, row)
    assert result["enriched"] is False
    assert result["reason"] == "not-screened"
    assert row.enrich_status == ""
    assert row.enrich_email == ""


def test_enrich_refuses_not_high_fit_candidate():
    db = _db()
    row = _candidate(db, ai_fit="unclear", ai_score=50)
    assert is_high_fit(row) is False
    result = enrich_candidate(db, row)
    assert result["enriched"] is False
    assert result["reason"] == "not-high-fit"
    assert row.enrich_status == ""


def test_enrich_refuses_non_pending_candidate():
    db = _db()
    row = _candidate(db, status=CandidateStatus.APPROVED)
    result = enrich_candidate(db, row)
    assert result["enriched"] is False
    assert result["reason"] == "not-pending"


# ---------------------------------------------------------------------------
# Enrichment without a Hunter key (unverified mode)
# ---------------------------------------------------------------------------

_SITE_HTML = (
    "<html><body>Contact <a href='mailto:sales@acme.example.com'>sales</a> "
    "<a href='/contact'>Contact page</a> "
    "<a href='https://www.linkedin.com/company/acme-office'>LinkedIn</a></body></html>"
)
_CONTACT_HTML = (
    "<html><body>Reach us at info@acme.example.com "
    "<a href='https://www.linkedin.com/company/acme-office'>LinkedIn</a></body></html>"
)


def _patch_site(monkeypatch, homepage_html=_SITE_HTML, contact_html=_CONTACT_HTML):
    def fake_homepage(url):
        assert "linkedin.com" not in url
        return homepage_html, "contact sales"

    def fake_fetch(url):
        assert "linkedin.com" not in url
        return contact_html

    monkeypatch.setattr(enrichment.page_fetch, "fetch_homepage", fake_homepage)
    monkeypatch.setattr(enrichment.page_fetch, "fetch_html", fake_fetch)


def _patch_empty_site(monkeypatch):
    monkeypatch.setattr(
        enrichment.page_fetch, "fetch_homepage", lambda url: ("<html></html>", "")
    )
    monkeypatch.setattr(
        enrichment.page_fetch, "fetch_html", lambda url: "<html></html>"
    )


def _fake_search(query):
    assert "LinkedIn" in query
    return [
        {
            "title": "Acme Office Ltd | LinkedIn",
            "url": "https://www.linkedin.com/company/acme-office",
            "snippet": "",
        },
        {"title": "Other", "url": "https://example.com/other", "snippet": ""},
    ]


def test_enrich_without_hunter_key_marks_unverified(monkeypatch):
    db = _db()
    monkeypatch.setattr(hunter.settings, "hunter_api_key", "")
    _patch_site(monkeypatch)
    row = _candidate(db)
    result = enrich_candidate(db, row, provider=None, search_fn=_fake_search)
    assert result["enriched"] is True
    assert result["reason"] == "unverified"
    assert result["hunter_configured"] is False
    assert row.enrich_status == "unverified"
    assert row.enrich_email == "sales@acme.example.com"
    assert row.enrich_source == "site"
    assert row.enrich_verified_at is None
    notes = row.enrich_notes_parsed
    # LinkedIn: only public linkedin.com links are recorded, never fetched.
    urls = [entry["url"] for entry in notes["linkedin_links"]]
    assert "https://www.linkedin.com/company/acme-office" in urls
    assert "https://example.com/other" not in urls


# ---------------------------------------------------------------------------
# Enrichment with a Hunter stub
# ---------------------------------------------------------------------------


class _StubHunter:
    """Fake Hunter provider: canned finder / verifier answers."""

    def __init__(self, finder=None, verify=None, verify_raises=None):
        self.finder = finder
        self.verify = verify
        self.verify_raises = verify_raises
        self.verify_calls = []

    def is_configured(self):
        return True

    def find_email(self, domain, first_name=None, last_name=None):
        return self.finder

    def verify_email(self, email):
        self.verify_calls.append(email)
        if self.verify_raises is not None:
            raise self.verify_raises
        return self.verify


def test_enrich_hunter_stub_verified_ai_email(monkeypatch):
    db = _db()
    _patch_empty_site(monkeypatch)
    provider = _StubHunter(
        verify={"status": "valid", "result": "deliverable", "score": 95, "accept_all": False}
    )
    row = _candidate(db)
    result = enrich_candidate(db, row, provider=provider, search_fn=lambda q: [])
    assert result["enriched"] is True
    assert result["reason"] == "verified"
    assert row.enrich_status == "verified"
    assert row.enrich_email == "ai@acme.example.com"
    assert row.enrich_source == "ai"
    assert row.enrich_verified_at is not None
    assert row.enrich_notes_parsed["hunter_score"] == 95


def test_enrich_hunter_finder_when_site_has_no_email(monkeypatch):
    db = _db()
    _patch_empty_site(monkeypatch)
    provider = _StubHunter(
        finder={
            "email": "buyer@acme.example.com",
            "score": 90,
            "accept_all": False,
            "position": "Procurement Manager",
        },
        verify={"status": "valid", "result": "deliverable", "score": 90, "accept_all": False},
    )
    row = _candidate(db, ai_contact_email="")
    result = enrich_candidate(db, row, provider=provider, search_fn=lambda q: [])
    assert result["enriched"] is True
    assert result["reason"] == "verified"
    assert row.enrich_status == "verified"
    assert row.enrich_email == "buyer@acme.example.com"
    assert row.enrich_source == "hunter"
    assert row.enrich_verified_at is not None


def test_enrich_accept_all_flagged_separately(monkeypatch):
    db = _db()
    _patch_site(monkeypatch)
    provider = _StubHunter(
        verify={"status": "accept_all", "result": "risky", "score": 50, "accept_all": True}
    )
    row = _candidate(db)
    result = enrich_candidate(db, row, provider=provider, search_fn=lambda q: [])
    assert result["enriched"] is True
    assert result["reason"] == "accept_all"
    assert row.enrich_status == "accept_all"
    assert row.enrich_email == "sales@acme.example.com"
    # accept_all is flagged, never treated as verified.
    assert row.enrich_verified_at is None


def test_enrich_verifier_in_progress_means_unverified(monkeypatch):
    db = _db()
    _patch_site(monkeypatch)
    provider = _StubHunter(verify=None)  # Hunter 202 / still in progress
    row = _candidate(db)
    result = enrich_candidate(db, row, provider=provider, search_fn=lambda q: [])
    assert result["enriched"] is True
    assert result["reason"] == "unverified"
    assert row.enrich_status == "unverified"
    assert row.enrich_email == "sales@acme.example.com"
    assert row.enrich_verified_at is None


def test_enrich_hunter_failure_falls_back_to_unverified(monkeypatch):
    db = _db()
    _patch_site(monkeypatch)
    provider = _StubHunter(verify_raises=hunter.HunterError("Hunter 配额用完了"))
    row = _candidate(db)
    result = enrich_candidate(db, row, provider=provider, search_fn=lambda q: [])
    assert result["enriched"] is True
    assert result["reason"] == "unverified"
    assert row.enrich_status == "unverified"
    assert row.enrich_email == "sales@acme.example.com"
    assert "Hunter 配额用完了" in row.enrich_notes_parsed["hunter_error"]


def test_enrich_no_email_found(monkeypatch):
    db = _db()
    _patch_empty_site(monkeypatch)
    provider = _StubHunter(finder=None)
    # No website at all: no crawl, no role-pattern guesses, no AI email.
    row = _candidate(db, website="", ai_contact_email="")
    result = enrich_candidate(db, row, provider=provider, search_fn=lambda q: [])
    assert result["enriched"] is False
    assert result["reason"] == "no-email"
    assert row.enrich_status == "failed"


def test_enrich_keeps_prior_published_email_when_crawl_misses(monkeypatch):
    """A research-imported published email (source=site) must survive
    enrichment even when the site crawl finds nothing — it is
    evidence, not a guess, and must not be downgraded to a pattern."""
    db = _db()
    _patch_empty_site(monkeypatch)
    row = _candidate(
        db,
        ai_contact_email="",
        enrich_email="ana@acme.example.com",
        enrich_source="site",
        enrich_status="mx_ok",
    )
    result = enrich_candidate(db, row, provider=None, search_fn=lambda q: [])
    assert result["enriched"] is True
    assert row.enrich_email == "ana@acme.example.com"
    assert row.enrich_source == "site"
    assert row.enrich_status in ("mx_ok", "unverified")


def test_normalize_url_adds_scheme_to_bare_domains():
    from app.services.page_fetch import normalize_url

    assert normalize_url("technicontact.com") == "https://technicontact.com"
    assert normalize_url("www.example.com/x") == "https://www.example.com/x"
    assert normalize_url("https://example.com") == "https://example.com"
    assert normalize_url("http://example.com") == "http://example.com"
    assert normalize_url("") == ""


def test_enrich_pending_candidates_batch(monkeypatch):
    db = _db()
    _patch_site(monkeypatch)
    provider = _StubHunter(
        verify={"status": "valid", "result": "deliverable", "score": 95, "accept_all": False}
    )
    _candidate(db, company_name="Acme Office Ltd")
    _candidate(
        db, company_name="Beta BV", website="https://beta.example.nl", ai_contact_email=""
    )
    _candidate(db, company_name="Low Fit Co", ai_fit="unclear", ai_score=50)
    _candidate(db, company_name="Unscreened Co", ai_screened_at=None, ai_score=0, ai_fit="")
    stats = enrich_pending_candidates(
        db, limit=5, provider=provider, search_fn=lambda q: []
    )
    assert stats["total"] == 2
    assert stats["enriched"] == 2
    assert db.query(AcquisitionCandidate).filter(
        AcquisitionCandidate.enrich_status == "verified"
    ).count() == 2


# ---------------------------------------------------------------------------
# Approve carry-through
# ---------------------------------------------------------------------------


def _approved_lead(db, company_name):
    return (
        db.query(AcquisitionLead)
        .filter(AcquisitionLead.company_name == company_name)
        .first()
    )


def test_approve_carries_verified_enriched_email_first():
    db = _db()
    row = _candidate(
        db,
        ai_contact_email="ai@acme.example.com",
        enrich_email="verified@acme.example.com",
        enrich_status="verified",
        enrich_source="hunter",
    )
    result = approve_candidate(db, row)
    assert result["created"] == 1
    assert "富化邮箱（Hunter 已验证）verified@acme.example.com 已带入。" in row.notes
    lead = _approved_lead(db, "Acme Office Ltd")
    assert lead is not None
    assert lead.contact_email == "verified@acme.example.com"
    assert lead.person_id is not None
    person = db.query(Person).filter(Person.id == lead.person_id).first()
    assert person is not None
    assert person.email == "verified@acme.example.com"
    assert (
        db.query(OutreachSequence).filter(OutreachSequence.lead_id == lead.id).count()
        == 1
    )


def test_approve_ignores_unverified_enriched_email():
    db = _db()
    row = _candidate(
        db,
        ai_contact_email="",
        enrich_email="guessed@acme.example.com",
        enrich_status="unverified",
        enrich_source="pattern",
    )
    result = approve_candidate(db, row)
    assert result["created"] == 1
    lead = _approved_lead(db, "Acme Office Ltd")
    assert lead is not None
    assert lead.contact_email == ""
    assert lead.person_id is None
    assert (
        db.query(OutreachSequence).filter(OutreachSequence.lead_id == lead.id).count()
        == 0
    )


def test_approve_prefers_ai_email_over_unverified_enriched():
    db = _db()
    row = _candidate(
        db,
        ai_contact_email="ai@acme.example.com",
        enrich_email="guessed@acme.example.com",
        enrich_status="accept_all",
        enrich_source="site",
    )
    result = approve_candidate(db, row)
    assert result["created"] == 1
    lead = _approved_lead(db, "Acme Office Ltd")
    assert lead is not None
    assert lead.contact_email == "ai@acme.example.com"
    assert "联系邮箱 ai@acme.example.com 已带入。" in row.notes


# ---------------------------------------------------------------------------
# Hunter key setting (search-keys page) + enrichment cap setting
# ---------------------------------------------------------------------------


def _settings_value(key):
    """Read a stored app setting from the test DB (the client fixture's
    database), the way test_search_keys.py does it."""
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        return app_settings.get_setting(db, key)
    finally:
        db.close()


def test_hunter_key_save_masked_and_empty_keeps_value(client):
    response = client.post(
        "/settings/search-keys",
        data={"hunter_api_key": "test-hunter-key-1234"},
    )
    assert response.status_code in (200, 303)
    assert _settings_value("hunter_api_key") == "test-hunter-key-1234"
    page = client.get("/settings/search-keys")
    assert page.status_code == 200
    assert "••••••••1234" in page.text
    assert "test-hunter-key-1234" not in page.text
    # The Hunter card explains the free tier at a glance.
    assert "找 1 人 1 credit" in page.text
    assert "hunter.io" in page.text
    assert "Snov.io" in page.text
    # Empty submit keeps the stored value.
    client.post("/settings/search-keys", data={"hunter_api_key": ""})
    assert _settings_value("hunter_api_key") == "test-hunter-key-1234"
    from app.services.app_settings import mask_key

    assert mask_key("test-hunter-key-1234") == "••••••••1234"
    assert mask_key("") == ""


def test_acquisition_settings_shows_enrichment_cap_and_saves_it(client):
    page = client.get("/settings/acquisition")
    assert page.status_code == 200
    assert "每轮富化上限" in page.text
    response = client.post(
        "/settings/acquisition",
        data={"enrich_max_per_run": "3"},
    )
    assert response.status_code in (200, 303)
    assert _settings_value("candidate_enrichment_max_per_run") == "3"
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        assert enrichment.effective_enrichment_max_per_run(db) == 3
    finally:
        db.close()


def test_effective_enrichment_max_per_run_clamps_and_defaults():
    db = _db()
    assert enrichment.effective_enrichment_max_per_run(db) == 5
    app_settings.set_setting(db, "candidate_enrichment_max_per_run", "99")
    assert enrichment.effective_enrichment_max_per_run(db) == 20
    app_settings.set_setting(db, "candidate_enrichment_max_per_run", "abc")
    assert enrichment.effective_enrichment_max_per_run(db) == 5
    app_settings.set_setting(db, "candidate_enrichment_max_per_run", "0")
    assert enrichment.effective_enrichment_max_per_run(db) == 0


# ---------------------------------------------------------------------------
# Migration: single head is b8e4f2a6c913, columns round-trip
# ---------------------------------------------------------------------------


def test_migration_enrichment_columns_round_trip(tmp_path, monkeypatch):
    """The d2f7a91c4b03 migration: upgrade to head, single head, and a
    downgrade/upgrade round trip on a throwaway SQLite file."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    db_url = f"sqlite:///{tmp_path}/enrich-mig.sqlite3"
    monkeypatch.setenv("DATABASE_URL", db_url)
    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    assert ScriptDirectory.from_config(cfg).get_heads() == ["d0e2f3a4b507"]  # quote requests migration
    command.upgrade(cfg, "head")
    inspector = inspect(create_engine(db_url))
    cols = {c["name"] for c in inspector.get_columns("acquisition_candidates")}
    for name in (
        "enrich_email",
        "enrich_status",
        "enrich_source",
        "enrich_verified_at",
        "enrich_notes",
    ):
        assert name in cols
    command.downgrade(cfg, "dbbf58ed2646")
    cols = {
        c["name"]
        for c in inspect(create_engine(db_url)).get_columns("acquisition_candidates")
    }
    assert "enrich_email" not in cols
    command.upgrade(cfg, "head")
    cols = {
        c["name"]
        for c in inspect(create_engine(db_url)).get_columns("acquisition_candidates")
    }
    assert "enrich_email" in cols
