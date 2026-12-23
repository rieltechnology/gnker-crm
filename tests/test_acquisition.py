"""Acquisition module: import dedup, sequences, reply detection, dashboard.

All buyer data here is fake (example.com / test companies) — the real
buyer list is never written into code or tests.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.models import (
    AcquisitionLead,
    Company,
    LeadStatus,
    MailAccount,
    Message,
    Note,
    Opportunity,
    OutreachSequence,
    OutreachTemplate,
    Person,
    SequenceStatus,
)
from app.models.opportunity import OpportunityStage
from app.models.mail import MessageDirection
from app.services import acquisition as acq


def _enable_outreach(db, now=None):
    """Guardrails (2026-12-17): sequences start paused and sending
    needs the outreach switch — tests that expect sends opt in."""
    from app.services import app_settings

    app_settings.set_setting(db, "outreach_enabled", "true")
    acq.start_sequences(db, now=now)


# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------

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
    """A send_mail replacement: records the call, returns a fake Message."""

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


# ---------------------------------------------------------------------
# Import parsing
# ---------------------------------------------------------------------

def test_parse_import_json_normalizes_rows():
    rows = acq.parse_import_text(
        '[{"company_name": "  Acme GmbH ", "country": "Germany", '
        '"contact_email": "SALES@Acme.example.com", "lead_score": "75", '
        '"lead_type": "distributor"}, {"country": "France"}]'
    )
    assert len(rows) == 1  # the row without a company name is dropped
    row = rows[0]
    assert row["company_name"] == "Acme GmbH"
    assert row["contact_email"] == "sales@acme.example.com"
    assert row["lead_score"] == 75
    assert row["lead_type"] == "distributor"


def test_parse_import_csv_accepts_chinese_headers():
    rows = acq.parse_import_text(
        "公司,国家,城市,官网,类型,来源,分数,联系人,邮箱,备注\n"
        "测试公司,日本,东京,https://test.example.jp,零售商,customs-data,60,田中,tanaka@test.example.jp,备注一\n"
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["company_name"] == "测试公司"
    assert row["country"] == "日本"
    assert row["source"] == "customs-data"
    assert row["lead_score"] == 60
    assert row["contact_email"] == "tanaka@test.example.jp"


def test_parse_import_bad_json_raises():
    with pytest.raises(ValueError, match="JSON"):
        acq.parse_import_text('[{"company_name": "x",}]')


def test_parse_import_empty_returns_empty():
    assert acq.parse_import_text("") == []
    assert acq.parse_import_text("   ") == []


# ---------------------------------------------------------------------
# Preview dedup
# ---------------------------------------------------------------------

def test_preview_flags_existing_company_by_name_and_domain(client):
    db_session = _db()
    db_session.add(Company(name="Existing Corp", website="https://existing.example.com"))
    db_session.commit()
    rows = acq.parse_import_text(
        '[{"company_name": "existing corp", "website": ""}, '
        '{"company_name": "Brand New", "website": "https://existing.example.com"}, '
        '{"company_name": "Fresh Co", "website": "https://fresh.example.com"}]'
    )
    preview = acq.preview_import(db_session, rows)
    assert preview[0]["status"] == "duplicate_company"
    assert preview[1]["status"] == "duplicate_company"  # same website domain
    assert preview[2]["status"] == "new"


def test_preview_flags_duplicate_lead_and_within_batch(client):
    db_session = _db()
    _lead(db_session, company_name="Already There")
    rows = acq.parse_import_text(
        '[{"company_name": "Already There"}, '
        '{"company_name": "Twice Co"}, {"company_name": "Twice Co"}]'
    )
    preview = acq.preview_import(db_session, rows)
    assert preview[0]["status"] == "duplicate_lead"
    assert preview[1]["status"] == "new"
    assert preview[2]["status"] == "duplicate_lead"


def _db():
    """A throwaway session on the test database.

    Every session opened here is tracked and closed by the
    `close_test_sessions` fixture below — an unclosed session keeps
    its SQLite connection checked out, and the conftest teardown
    (drop_all) then fails with "database is locked".
    """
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


# ---------------------------------------------------------------------
# Confirm import
# ---------------------------------------------------------------------

def test_confirm_import_creates_lead_company_person_opportunity_and_sequence(client):
    db_session = _db()
    rows = acq.parse_import_text(
        '[{"company_name": "New Buyer GmbH", "country": "Germany", '
        '"website": "https://newbuyer.example.com", "lead_type": "distributor", '
        '"source": "customs-data", "lead_score": 70, '
        '"contact_name": "Max", "contact_email": "max@newbuyer.example.com"}]'
    )
    result = acq.confirm_import(db_session, rows, "2026-11-29-01")
    assert result == {
        "created": 1,
        "skipped_company": 0,
        "skipped_lead": 0,
        "batch": "2026-11-29-01",
    }
    lead = db_session.query(AcquisitionLead).one()
    assert lead.status == LeadStatus.NEW
    assert lead.batch == "2026-11-29-01"
    company = db_session.query(Company).one()
    assert company.name == "New Buyer GmbH"
    assert company.source == "customs-data"
    assert lead.company_id == company.id
    person = db_session.query(Person).one()
    assert person.email == "max@newbuyer.example.com"
    assert lead.person_id == person.id
    opp = db_session.query(Opportunity).one()
    assert opp.stage == OpportunityStage.INQUIRY
    assert opp.company_id == company.id
    assert opp.person_id == person.id
    assert "customs-data" in opp.notes
    seq = db_session.query(OutreachSequence).one()
    assert seq.lead_id == lead.id
    # Guardrail (2026-12-17): import creates the sequence paused;
    # sending needs an explicit start + the outreach switch.
    assert seq.status == SequenceStatus.PAUSED
    assert seq.current_step == 1
    assert seq.next_send_at is None


def test_confirm_import_without_email_creates_no_sequence(client):
    db_session = _db()
    rows = acq.parse_import_text(
        '[{"company_name": "No Email Co", "country": "France"}]'
    )
    result = acq.confirm_import(db_session, rows, "2026-11-29-01")
    assert result["created"] == 1
    assert db_session.query(OutreachSequence).count() == 0
    assert db_session.query(Person).count() == 0  # no contact at all
    assert db_session.query(Opportunity).count() == 1


def test_confirm_import_is_idempotent(client):
    db_session = _db()
    rows = acq.parse_import_text(
        '[{"company_name": "Once Co", "contact_email": "a@once.example.com"}]'
    )
    first = acq.confirm_import(db_session, rows, "2026-11-29-01")
    second = acq.confirm_import(db_session, rows, "2026-11-29-01")
    assert first["created"] == 1
    assert second["created"] == 0
    assert second["skipped_company"] == 1
    assert db_session.query(AcquisitionLead).count() == 1
    assert db_session.query(Company).count() == 1
    assert db_session.query(Opportunity).count() == 1
    assert db_session.query(OutreachSequence).count() == 1


# ---------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------

def test_ensure_templates_seeds_three_steps_and_is_idempotent(client):
    db_session = _db()
    templates = acq.ensure_templates(db_session)
    assert [t.step for t in templates] == [1, 2, 3]
    assert [t.delay_days for t in templates] == [0, 4, 7]
    assert len({t.subject for t in templates}) == 3
    assert all("{{company_name}}" in t.body or "{{contact_name}}" in t.body for t in templates)
    assert all("GNKER" in t.body for t in templates)
    # No prices in the outreach copy — quotations are per-order.
    assert all("$" not in t.body and "discount" not in t.body.lower() for t in templates)
    again = acq.ensure_templates(db_session)
    assert len(again) == 3
    assert db_session.query(OutreachTemplate).count() == 3


def test_render_template_substitutes_placeholders_and_falls_back(client):
    db_session = _db()
    acq.ensure_templates(db_session)
    template = db_session.query(OutreachTemplate).filter_by(step=1).one()
    lead = _lead(db_session, company_name="Beta Ltd", contact_name="Bob")
    subject, body = acq.render_template(template, lead)
    assert "Beta Ltd" not in subject  # step 1 subject has no company placeholder
    assert "Bob" in body
    lead2 = _lead(
        db_session,
        company_name="Gamma Ltd",
        contact_name="",
        contact_email="g@gamma.example.com",
    )
    _, body2 = acq.render_template(template, lead2)
    assert "Hi there," in body2
    assert "{{" not in body2


# ---------------------------------------------------------------------
# Outreach sending
# ---------------------------------------------------------------------

def test_run_outreach_sends_step1_and_advances(client):
    db_session = _db()
    _account(db_session)
    lead = _lead(db_session)
    now = datetime(2026, 11, 30, 10, 0, 0)  # Monday: inside recipient send window
    acq.start_sequence(db_session, lead, now=now)
    _enable_outreach(db_session, now)
    calls: list[dict] = []
    stats = acq.run_outreach(db_session, now=now, send_fn=_fake_send_factory(calls))
    assert stats["sent"] == 1
    assert len(calls) == 1
    call = calls[0]
    assert call["account"] == "sales@mail.gnker.com"
    assert call["to"] == ["anna@testbuyer.example.com"]
    assert "unsubscribe" in call["body"].lower()
    assert "GNKER" in call["body"]
    seq = db_session.query(OutreachSequence).one()
    assert seq.current_step == 2
    assert seq.next_send_at == now + timedelta(days=4)
    assert seq.status == SequenceStatus.ACTIVE
    lead = db_session.query(AcquisitionLead).one()
    assert lead.status == LeadStatus.CONTACTED


def test_run_outreach_completes_after_step3_and_never_sends_a_fourth(client):
    db_session = _db()
    _account(db_session)
    lead = _lead(db_session)
    now = datetime(2026, 11, 30, 10, 0, 0)  # Monday: inside recipient send window
    acq.start_sequence(db_session, lead, now=now)
    _enable_outreach(db_session, now)
    calls: list[dict] = []
    fake = _fake_send_factory(calls)
    assert acq.run_outreach(db_session, now=now, send_fn=fake)["sent"] == 1
    now += timedelta(days=4)
    assert acq.run_outreach(db_session, now=now, send_fn=fake)["sent"] == 1
    now += timedelta(days=7)
    assert acq.run_outreach(db_session, now=now, send_fn=fake)["sent"] == 1
    seq = db_session.query(OutreachSequence).one()
    assert seq.status == SequenceStatus.COMPLETED
    assert seq.completed_at is not None
    assert seq.next_send_at is None
    # A 4th run sends nothing — the sequence is done.
    now += timedelta(days=30)
    assert acq.run_outreach(db_session, now=now, send_fn=fake)["sent"] == 0
    assert len(calls) == 3


def test_run_outreach_without_account_sends_nothing(client):
    db_session = _db()
    lead = _lead(db_session)
    acq.start_sequence(db_session, lead)
    _enable_outreach(db_session)
    calls: list[dict] = []
    stats = acq.run_outreach(db_session, send_fn=_fake_send_factory(calls))
    assert stats["no_account"] == 1
    assert calls == []
    seq = db_session.query(OutreachSequence).one()
    assert seq.status == SequenceStatus.ACTIVE  # retries on the next run


def test_run_outreach_failed_send_is_recorded_and_retried(client):
    db_session = _db()
    _account(db_session)
    lead = _lead(db_session)
    now = datetime(2026, 11, 30, 10, 0, 0)  # Monday, recipient window
    acq.start_sequence(db_session, lead, now=now)
    _enable_outreach(db_session, now)

    def boom(db, account, to_addrs, cc_addrs, subject, body_text, **_kw):
        raise RuntimeError("SMTP refused")

    stats = acq.run_outreach(db_session, now=now, send_fn=boom)
    assert stats["failed"] == 1
    from app.models import OutreachSend

    send = db_session.query(OutreachSend).one()
    assert send.status == "failed"
    assert "SMTP refused" in send.error
    seq = db_session.query(OutreachSequence).one()
    assert seq.status == SequenceStatus.ACTIVE
    assert seq.current_step == 1  # still on step 1, retried next run


def test_run_outreach_skips_leads_without_email(client):
    db_session = _db()
    _account(db_session)
    lead = _lead(db_session, contact_email="")
    # start_sequence refuses without an email, so build one by hand to
    # simulate a lead whose email was removed after the sequence began.
    seq = OutreachSequence(
        lead_id=lead.id,
        status=SequenceStatus.ACTIVE,
        current_step=1,
        next_send_at=datetime.utcnow() - timedelta(hours=1),
        started_at=datetime.utcnow() - timedelta(days=1),
    )
    db_session.add(seq)
    db_session.commit()
    # Guardrail (2026-12-17): sending needs the outreach switch on.
    from app.services import app_settings

    app_settings.set_setting(db_session, "outreach_enabled", "true")
    calls: list[dict] = []
    stats = acq.run_outreach(db_session, send_fn=_fake_send_factory(calls))
    assert stats["skipped_no_email"] == 1
    assert calls == []
    assert db_session.query(OutreachSequence).one().status == SequenceStatus.PAUSED


# ---------------------------------------------------------------------
# Reply detection
# ---------------------------------------------------------------------

def test_detect_replies_stops_sequence_and_confirms_opportunity(client):
    db_session = _db()
    account = _account(db_session)
    lead = _lead(db_session)
    seq = acq.start_sequence(db_session, lead)
    _enable_outreach(db_session)
    started = seq.started_at
    # Buyer replies after the sequence started.
    reply = Message(
        account_id=account.id,
        provider_id="INBOX:100",
        direction=MessageDirection.INCOMING,
        subject="Re: Wireless presentation remotes",
        sender="anna@testbuyer.example.com",
        recipients="sales@mail.gnker.com",
        folder="INBOX",
        received_at=started + timedelta(hours=2),
    )
    db_session.add(reply)
    # Confirm-import would have linked the opportunity; link it here.
    company = Company(name="Test Buyer Ltd", website="https://testbuyer.example.com")
    db_session.add(company)
    db_session.flush()
    opp = Opportunity(
        company_id=company.id, title="开发信：Test Buyer Ltd",
        stage=OpportunityStage.INQUIRY,
    )
    db_session.add(opp)
    db_session.flush()
    lead.company_id = company.id
    lead.opportunity_id = opp.id
    db_session.commit()

    marked = acq.detect_replies(db_session)
    assert marked == [lead.id]
    assert db_session.query(OutreachSequence).one().status == SequenceStatus.REPLIED
    assert db_session.query(AcquisitionLead).one().status == LeadStatus.REPLIED
    assert db_session.query(Opportunity).one().stage == OpportunityStage.CONFIRMED
    note = db_session.query(Note).one()
    assert "已回复" in note.content
    assert note.company_id == company.id
    # Re-run is a no-op.
    assert acq.detect_replies(db_session) == []
    assert db_session.query(Note).count() == 1


def test_detect_replies_ignores_mail_from_before_the_sequence(client):
    db_session = _db()
    account = _account(db_session)
    lead = _lead(db_session)
    seq = acq.start_sequence(db_session, lead)
    _enable_outreach(db_session)
    old = Message(
        account_id=account.id,
        provider_id="INBOX:99",
        direction=MessageDirection.INCOMING,
        subject="Old mail",
        sender="anna@testbuyer.example.com",
        recipients="sales@mail.gnker.com",
        folder="INBOX",
        received_at=seq.started_at - timedelta(days=30),
    )
    db_session.add(old)
    db_session.commit()
    assert acq.detect_replies(db_session) == []
    assert db_session.query(OutreachSequence).one().status == SequenceStatus.ACTIVE


def test_detect_replies_ignores_other_senders(client):
    db_session = _db()
    account = _account(db_session)
    lead = _lead(db_session)
    seq = acq.start_sequence(db_session, lead)
    _enable_outreach(db_session)
    other = Message(
        account_id=account.id,
        provider_id="INBOX:101",
        direction=MessageDirection.INCOMING,
        subject="Hello",
        sender="someone-else@example.com",
        recipients="sales@mail.gnker.com",
        folder="INBOX",
        received_at=seq.started_at + timedelta(hours=1),
    )
    db_session.add(other)
    db_session.commit()
    assert acq.detect_replies(db_session) == []
    assert db_session.query(OutreachSequence).one().status == SequenceStatus.ACTIVE


# ---------------------------------------------------------------------
# Unsubscribe
# ---------------------------------------------------------------------

def test_unsubscribe_token_round_trip():
    token = acq.unsubscribe_token(42)
    assert acq.verify_unsubscribe_token(42, token)
    assert not acq.verify_unsubscribe_token(42, "deadbeef")
    assert not acq.verify_unsubscribe_token(43, token)


def test_unsubscribe_page_marks_lead_dead_and_pauses_sequence(client):
    from fastapi.testclient import TestClient

    from app.main import app

    db_session = _db()
    lead = _lead(db_session)
    acq.start_sequence(db_session, lead)
    _enable_outreach(db_session)
    token = acq.unsubscribe_token(lead.id)
    anon = TestClient(app, raise_server_exceptions=False)
    resp = anon.get(f"/acquisition/unsubscribe?lead_id={lead.id}&sig={token}")
    assert resp.status_code == 200
    assert "unsubscribed" in resp.text.lower()
    # The route wrote through its own session — expire this session's
    # cached copy before asserting.
    db_session.expire_all()
    assert db_session.query(AcquisitionLead).one().status == LeadStatus.DEAD
    seq = db_session.query(OutreachSequence).one()
    assert seq.status == SequenceStatus.PAUSED
    assert seq.next_send_at is None


def test_unsubscribe_page_rejects_bad_signature(client):
    from fastapi.testclient import TestClient

    from app.main import app

    db_session = _db()
    lead = _lead(db_session)
    anon = TestClient(app, raise_server_exceptions=False)
    resp = anon.get(f"/acquisition/unsubscribe?lead_id={lead.id}&sig=nope")
    assert resp.status_code == 400
    assert db_session.query(AcquisitionLead).one().status == LeadStatus.NEW


# ---------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------

def test_dashboard_renders_with_stats_and_nav(client):
    db_session = _db()
    _lead(db_session)
    resp = client.get("/acquisition")
    assert resp.status_code == 200
    assert "海外获客" in resp.text
    assert "Test Buyer Ltd" in resp.text
    assert "线索总数" in resp.text
    assert "回复率" in resp.text


def test_import_preview_page_flags_duplicates(client):
    db_session = _db()
    db_session.add(Company(name="Existing Corp", website="https://existing.example.com"))
    db_session.commit()
    resp = client.post(
        "/acquisition/import/preview",
        data={
            "payload": '[{"company_name": "Existing Corp"}, {"company_name": "Fresh Co", "contact_email": "f@fresh.example.com"}]',
            "source": "customs-data",
        },
    )
    assert resp.status_code == 200
    assert "已在 CRM" in resp.text
    assert "新建" in resp.text
    assert "Fresh Co" in resp.text


def test_import_confirm_page_creates_records(client):
    resp = client.post(
        "/acquisition/import/confirm",
        data={
            "payload": '[{"company_name": "Page Buyer", "country": "Spain", "contact_email": "p@page.example.com"}]',
            "source": "distributor-research",
        },
    )
    assert resp.status_code == 200
    assert "导入完成" in resp.text
    db_session = _db()
    assert db_session.query(AcquisitionLead).count() == 1
    assert db_session.query(Company).count() == 1
    assert db_session.query(Opportunity).count() == 1


def test_pause_and_resume_sequence(client):
    db_session = _db()
    lead = _lead(db_session)
    acq.start_sequence(db_session, lead)
    _enable_outreach(db_session)
    resp = client.post(f"/acquisition/{lead.id}/pause", follow_redirects=False)
    assert resp.status_code == 303
    assert db_session.query(OutreachSequence).one().status == SequenceStatus.PAUSED
    resp = client.post(f"/acquisition/{lead.id}/resume", follow_redirects=False)
    assert resp.status_code == 303
    seq = db_session.query(OutreachSequence).one()
    assert seq.status == SequenceStatus.ACTIVE
    assert seq.next_send_at is not None


def test_dashboard_stats_counts_conversion(client):
    db_session = _db()
    lead = _lead(db_session, source="customs-data")
    company = Company(name="Test Buyer Ltd")
    db_session.add(company)
    db_session.flush()
    opp = Opportunity(
        company_id=company.id, title="开发信：Test Buyer Ltd",
        stage=OpportunityStage.QUOTE_SENT,
    )
    db_session.add(opp)
    db_session.flush()
    from app.models import Quote

    db_session.add(Quote(opportunity_id=opp.id, quote_number="Q-TEST-1"))
    lead.company_id = company.id
    lead.opportunity_id = opp.id
    lead.status = LeadStatus.REPLIED
    db_session.commit()
    stats = acq.dashboard_stats(db_session)
    assert stats["total_leads"] == 1
    assert stats["by_source"] == {"customs-data": 1}
    assert stats["by_status"][LeadStatus.REPLIED] == 1
    assert stats["opportunities"] == 1
    assert stats["quotes"] == 1


# ---------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------

def test_migration_creates_acquisition_tables(tmp_path, monkeypatch):
    """Upgrade to head, single head, and a downgrade/upgrade round trip
    on a throwaway SQLite file. Head is now b8e4f2a6c913 (presenter spec fields)."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect

    db_url = f"sqlite:///{tmp_path}/acq-mig.sqlite3"
    monkeypatch.setenv("DATABASE_URL", db_url)
    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    assert ScriptDirectory.from_config(cfg).get_heads() == ["d4e5f6a7b801"]  # quote requests migration
    command.upgrade(cfg, "head")
    inspector = inspect(create_engine(db_url))
    for table in (
        "acquisition_leads",
        "outreach_templates",
        "outreach_sequences",
        "outreach_sends",
    ):
        assert table in inspector.get_table_names(), f"{table} missing after upgrade"
    command.downgrade(cfg, "7a56330ea40d")
    names = inspect(create_engine(db_url)).get_table_names()
    assert "acquisition_leads" not in names
    command.upgrade(cfg, "head")
    assert "acquisition_leads" in inspect(create_engine(db_url)).get_table_names()
