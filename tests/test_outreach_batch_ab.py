"""Outreach batch A+B (2026-12-18): per-lead first-email override,
bounce handling, reply -> task, test send, screening queue
skip-with-backoff, ICP alignment, pipeline high-score alert.

All buyer data here is fake (example.com / test companies).
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

from app.models import (
    AcquisitionCandidate,
    AcquisitionLead,
    CandidateStatus,
    Company,
    LeadStatus,
    MailAccount,
    Message,
    Opportunity,
    OutreachSend,
    OutreachSequence,
    SequenceStatus,
    Task,
)
from app.models.mail import MessageDirection, MailProvider
from app.models.opportunity import OpportunityStage
from app.models.task import TaskStatus
from app.services import acquisition as acq
from app.services import candidate_ai, icp, pipeline


# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------

def _account(db, email="sales@mail.gnker.com"):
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
        "website": "https://testbuyer.example.com",
        "source": "distributor-research",
        "status": LeadStatus.NEW,
        "contact_name": "Anna Test",
        "contact_email": "anna@testbuyer.example.com",
        "batch": "2026-12-18-01",
    }
    data.update(kw)
    lead = AcquisitionLead(**data)
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


def _enable(db, now=None):
    from app.services import app_settings

    app_settings.set_setting(db, "outreach_enabled", "true")
    acq.start_sequences(db, now=now)


def _fake_send(calls):
    def send(db, account, to_addrs, cc_addrs, subject, body, **kw):
        calls.append({"to": to_addrs, "subject": subject, "body": body})
        return SimpleNamespace(id=4242)

    return send


CUSTOM_SUBJECT = "Wholesale inquiry: wireless presentation remotes"
CUSTOM_BODY = """Hi Anna,

I am Anna Yan from Riel Technology (GNKER), a manufacturer of wireless presentation remotes. Your catalogue already lists presenters, so I wanted to introduce a factory-direct option.

Our range includes the K500 (100 m control range, volume and hyperlink navigation). Standard models have no minimum order; logo OEM starts at 200 units. Samples ship in 3 to 5 business days, with a 1-year warranty.

Could I send our catalogue for your review?

Anna Yan
GNKER / Riel Technology Co., Limited
sales@gnker.com"""


# ---------------------------------------------------------------------
# A1: per-lead first-email override
# ---------------------------------------------------------------------

def test_custom_step1_used_for_step1_only(client):
    from app.database import SessionLocal

    db = SessionLocal()
    _account(db)
    lead = _lead(db)
    acq.ensure_templates(db)
    assert acq.set_custom_step1(db, lead, CUSTOM_SUBJECT, CUSTOM_BODY) == []
    acq.start_sequence(db, lead)
    now = datetime(2026, 11, 30, 10, 0, 0)  # Monday, recipient window
    _enable(db, now=now)
    calls = []
    stats = acq.run_outreach(db, now=now, send_fn=_fake_send(calls))
    assert stats["sent"] == 1
    assert calls[0]["subject"] == CUSTOM_SUBJECT
    assert "factory-direct option" in calls[0]["body"]
    # Step 2 falls back to the shared template.
    seq = db.query(OutreachSequence).filter_by(lead_id=lead.id).first()
    seq.next_send_at = now
    db.commit()
    calls.clear()
    stats = acq.run_outreach(db, now=now, send_fn=_fake_send(calls))
    assert stats["sent"] == 1
    assert calls[0]["subject"].startswith("Re: Wholesale inquiry")
    assert "factory-direct option" not in calls[0]["body"]


def test_custom_step1_reset_returns_to_template(client):
    from app.database import SessionLocal

    db = SessionLocal()
    lead = _lead(db)
    acq.ensure_templates(db)
    acq.set_custom_step1(db, lead, CUSTOM_SUBJECT, CUSTOM_BODY)
    subject, _ = acq.render_step1(db, lead)
    assert subject == CUSTOM_SUBJECT
    acq.set_custom_step1(db, lead, "", "")
    assert not acq.has_custom_step1(lead)
    subject, body = acq.render_step1(db, lead)
    assert subject == "Wholesale inquiry: wireless presentation remotes"
    assert "factory-direct option" not in body


def test_custom_step1_validation(client):
    from app.database import SessionLocal

    db = SessionLocal()
    lead = _lead(db)
    # Half override rejected.
    errors = acq.set_custom_step1(db, lead, CUSTOM_SUBJECT, "")
    assert errors and not acq.has_custom_step1(lead)
    # Em dash rejected.
    errors = acq.set_custom_step1(
        db, lead, CUSTOM_SUBJECT, CUSTOM_BODY.replace("factory-direct", "factory—direct")
    )
    assert any("破折号" in e for e in errors)
    # Wrong subject shape rejected.
    errors = acq.set_custom_step1(db, lead, "Hello there", CUSTOM_BODY)
    assert any("Wholesale inquiry" in e for e in errors)
    # Price rejected.
    errors = acq.set_custom_step1(
        db, lead, CUSTOM_SUBJECT, CUSTOM_BODY + "\nOnly $9 per unit."
    )
    assert any("价格" in e for e in errors)
    # Word cap.
    long_body = CUSTOM_BODY + "\n" + " ".join(["word"] * 80)
    errors = acq.set_custom_step1(db, lead, CUSTOM_SUBJECT, long_body)
    assert any("120" in e for e in errors)


def test_candidate_custom_draft_carried_to_lead_on_approve(client):
    from app.database import SessionLocal
    from app.services import candidate_mining as mining

    db = SessionLocal()
    cand = AcquisitionCandidate(
        company_name="Carry Test GmbH",
        website="https://carrytest.example.com",
        country="Germany",
        status=CandidateStatus.PENDING,
        icp_score=80,
        enrich_email="buy@carrytest.example.com",
        enrich_status="verified",
        enrich_source="hunter",
        custom_subject=CUSTOM_SUBJECT,
        custom_body=CUSTOM_BODY,
    )
    db.add(cand)
    db.commit()
    result = mining.approve_candidate(db, cand)
    assert result["created"] == 1
    lead = (
        db.query(AcquisitionLead)
        .filter(AcquisitionLead.company_name == "Carry Test GmbH")
        .first()
    )
    assert lead is not None
    assert acq.has_custom_step1(lead)
    assert lead.custom_body == CUSTOM_BODY


# ---------------------------------------------------------------------
# A2: bounce handling
# ---------------------------------------------------------------------

def _sent_lead(db, now):
    """Lead with an ACTIVE sequence and one sent step-1 row whose
    outgoing message carries a Message-ID header."""
    _account(db)
    lead = _lead(db)
    acq.ensure_templates(db)
    acq.start_sequence(db, lead, now=now - timedelta(hours=2))
    _enable(db, now=now - timedelta(hours=2))
    calls = []
    acq.run_outreach(db, now=now - timedelta(hours=1), send_fn=_fake_send(calls))
    seq = db.query(OutreachSequence).filter_by(lead_id=lead.id).first()
    send_row = db.query(OutreachSend).filter_by(sequence_id=seq.id).first()
    # The fake send returned id 4242 without a Message row; create
    # the outgoing copy the real sender would have stored.
    out = Message(
        account_id=1,
        direction=MessageDirection.OUTGOING,
        subject=CUSTOM_SUBJECT,
        sender="sales@mail.gnker.com",
        recipients=lead.contact_email,
        message_id_header="<abc123@gnker>",
        received_at=now - timedelta(hours=1),
    )
    db.add(out)
    db.flush()
    send_row.message_id = out.id
    db.commit()
    return lead, seq, send_row


def _bounce_message(db, now, **kw):
    data = {
        "account_id": 1,
        "direction": MessageDirection.INCOMING,
        "subject": "Delivery Status Notification (Failure)",
        "sender": "mailer-daemon@googlemail.com",
        "recipients": "sales@mail.gnker.com",
        "body_text": "Delivery to anna@testbuyer.example.com failed: 550 user unknown",
        "received_at": now,
    }
    data.update(kw)
    msg = Message(**data)
    db.add(msg)
    db.commit()
    return msg


def test_bounce_pauses_sequence_and_marks_email_invalid(client):
    from app.database import SessionLocal

    db = SessionLocal()
    now = datetime(2026, 11, 30, 10, 0, 0)  # Monday, recipient window
    lead, seq, send_row = _sent_lead(db, now)
    _bounce_message(db, now)
    marked = acq.detect_bounces(db, now=now)
    assert marked == [lead.id]
    db.refresh(seq)
    db.refresh(lead)
    db.refresh(send_row)
    assert seq.status == SequenceStatus.PAUSED
    assert seq.pause_reason == "bounce"
    assert seq.next_send_at is None
    assert lead.email_invalid is True
    assert send_row.status == "bounced"
    assert send_row.bounced_at is not None
    # Idempotent.
    assert acq.detect_bounces(db, now=now) == []
    # A later run_outreach never sends to the invalid address.
    seq.status = SequenceStatus.ACTIVE
    seq.next_send_at = now
    db.commit()
    calls = []
    acq.run_outreach(db, now=now, send_fn=_fake_send(calls))
    assert calls == []


def test_bounce_matches_by_message_id(client):
    from app.database import SessionLocal

    db = SessionLocal()
    now = datetime(2026, 11, 30, 10, 0, 0)  # Monday, recipient window
    lead, seq, send_row = _sent_lead(db, now)
    _bounce_message(
        db, now,
        body_text="The message could not be delivered.",
        in_reply_to="<abc123@gnker>",
    )
    assert acq.detect_bounces(db, now=now) == [lead.id]


def test_bounce_ignores_warmup_and_buyer_mail(client):
    from app.database import SessionLocal

    db = SessionLocal()
    now = datetime.utcnow()
    lead, seq, send_row = _sent_lead(db, now)
    # Warm-up style mail: DSN-looking subject but no lead address
    # in body and no Message-ID reference.
    _bounce_message(
        db, now,
        body_text="Delivery to warmup-pool@example.org failed",
    )
    # A buyer reply mentioning delivery problems is not a bounce.
    _bounce_message(
        db, now,
        sender="anna@testbuyer.example.com",
        subject="Re: delivery failure on our side",
        body_text="anna@testbuyer.example.com delivery has failed on our dock",
    )
    assert acq.detect_bounces(db, now=now) == []
    db.refresh(lead)
    assert lead.email_invalid is False


def test_bounce_before_send_does_not_match(client):
    from app.database import SessionLocal

    db = SessionLocal()
    now = datetime.utcnow()
    lead, seq, send_row = _sent_lead(db, now)
    _bounce_message(db, now - timedelta(days=1))
    assert acq.detect_bounces(db, now=now) == []


# ---------------------------------------------------------------------
# A3: reply -> task
# ---------------------------------------------------------------------

def test_reply_creates_same_day_task_once(client):
    from app.database import SessionLocal

    db = SessionLocal()
    now = datetime.utcnow()
    _account(db)
    company = Company(name="Reply Test Ltd", website="https://replytest.example.com")
    db.add(company)
    db.flush()
    opp = Opportunity(
        company_id=company.id, title="开发信：Reply Test Ltd",
        stage=OpportunityStage.INQUIRY,
    )
    db.add(opp)
    db.flush()
    lead = _lead(
        db, company_name="Reply Test Ltd",
        contact_email="buy@replytest.example.com",
        company_id=company.id, opportunity_id=opp.id,
    )
    acq.ensure_templates(db)
    acq.start_sequence(db, lead, now=now - timedelta(days=1))
    _enable(db, now=now - timedelta(days=1))
    reply = Message(
        account_id=1,
        direction=MessageDirection.INCOMING,
        subject="Re: Wholesale inquiry: wireless presentation remotes",
        sender="buy@replytest.example.com",
        recipients="sales@mail.gnker.com",
        body_text="Please send samples.",
        received_at=now,
    )
    db.add(reply)
    db.commit()
    marked = acq.detect_replies(db, now=now)
    assert marked == [lead.id]
    tasks = db.query(Task).filter(Task.related_id == opp.id).all()
    assert len(tasks) == 1
    assert tasks[0].title == "回复开发信：Reply Test Ltd"
    assert tasks[0].status == TaskStatus.OPEN
    assert tasks[0].due_date == now.date()
    # Re-run creates no duplicate.
    acq.detect_replies(db, now=now)
    assert db.query(Task).filter(Task.related_id == opp.id).count() == 1


# ---------------------------------------------------------------------
# A4: test send
# ---------------------------------------------------------------------

def test_send_test_email_no_side_effects(client):
    from app.database import SessionLocal

    db = SessionLocal()
    _account(db)
    lead = _lead(db)
    acq.ensure_templates(db)
    acq.set_custom_step1(db, lead, CUSTOM_SUBJECT, CUSTOM_BODY)
    acq.start_sequence(db, lead)
    calls = []
    result = acq.send_test_email(
        db, lead, "operator@example.com", send_fn=_fake_send(calls))
    assert result["sent"] is True
    # Recipient is the current user's email, never a hardcoded one.
    assert calls[0]["to"] == ["operator@example.com"]
    assert result["recipient"] == "operator@example.com"
    assert calls[0]["subject"] == f"[TEST] {CUSTOM_SUBJECT}"
    assert "factory-direct option" in calls[0]["body"]
    assert "unsubscribe" in calls[0]["body"].lower()
    # No OutreachSend row, sequence untouched.
    assert db.query(OutreachSend).count() == 0
    seq = db.query(OutreachSequence).filter_by(lead_id=lead.id).first()
    assert seq.status == SequenceStatus.PAUSED
    assert seq.current_step == 1


# ---------------------------------------------------------------------
# B5: screening queue skip with backoff
# ---------------------------------------------------------------------

def _candidate(db, name, **kw):
    data = {
        "company_name": name,
        "website": f"https://{name.lower().replace(' ', '')}.example.com",
        "country": "Germany",
        "status": CandidateStatus.PENDING,
        "icp_score": 50,
    }
    data.update(kw)
    cand = AcquisitionCandidate(**data)
    db.add(cand)
    db.commit()
    db.refresh(cand)
    return cand


def test_screening_walks_past_blocked_head(client, monkeypatch):
    from app.database import SessionLocal

    db = SessionLocal()
    blocked = _candidate(db, "Blocked Head")
    good1 = _candidate(db, "Good One")
    good2 = _candidate(db, "Good Two")

    def fake_screen(url, snippet="", **kw):
        if "blockedhead" in url:
            return {"screened": False, "error": "首页抓取失败", "pages_checked": 0}
        return {
            "screened": True, "fit": "likely_distributor", "score": 80,
            "company_name": "", "country": "Germany", "contact_email": "",
            "products_found": [], "b2b_signals": [], "evidence": [],
            "risks": [], "reason": "ok", "analysis": {}, "pages_checked": 3,
            "engine": "agnes", "error": "",
        }

    monkeypatch.setattr(candidate_ai, "screen_candidate", fake_screen)
    monkeypatch.setattr(candidate_ai, "effective_screening_enabled", lambda db: True)
    from app.services import ai_chain

    monkeypatch.setattr(ai_chain, "is_configured", lambda db: True)
    stats = candidate_ai.screen_new_candidates(
        db, [blocked, good1, good2], sleep_fn=lambda s: None, max_per_run=2
    )
    assert stats["screened"] == 2
    assert stats["failed"] == 1
    db.refresh(blocked)
    assert blocked.screen_attempts == 1
    assert blocked.screen_next_retry_at is not None
    assert blocked.screen_blocked_reason == ""
    db.refresh(good1)
    assert good1.ai_screened_at is not None


def test_screening_blocks_after_max_attempts(client):
    from app.database import SessionLocal

    db = SessionLocal()
    cand = _candidate(db, "Always Blocked", screen_attempts=4)
    candidate_ai.apply_screen_failure(
        cand, {"screened": False, "error": "抓取失败：403"}
    )
    assert cand.screen_attempts == 5
    assert cand.screen_blocked_reason
    assert cand.screen_next_retry_at is None
    # AI-side failure: short deferral, no attempt counted.
    cand2 = _candidate(db, "Ai Flaky")
    candidate_ai.apply_screen_failure(
        cand2, {"screened": False, "error": "Agnes 调用失败：timeout"}
    )
    assert cand2.screen_attempts == 0
    assert cand2.screen_next_retry_at is not None
    assert cand2.screen_blocked_reason == ""


def test_pipeline_backlog_skips_backoff_and_blocked(client, monkeypatch):
    from app.database import SessionLocal

    db = SessionLocal()
    now = datetime.utcnow()
    _candidate(db, "In Backoff", screen_next_retry_at=now + timedelta(hours=5))
    _candidate(db, "Blocked Row", screen_blocked_reason="抓取被拦截")
    ready = _candidate(db, "Ready Row")
    seen = []

    def fake_screen_new(db_, candidates, **kw):
        seen.extend(c.company_name for c in candidates)
        return {"screened": 0, "failed": 0, "skipped": False}

    monkeypatch.setattr(candidate_ai, "screen_new_candidates", fake_screen_new)
    icp.run_pipeline(db)
    assert seen == ["Ready Row"]


# ---------------------------------------------------------------------
# B6: ICP alignment
# ---------------------------------------------------------------------

def test_align_stored_icp_unions_locked_terms(client):
    from app.database import SessionLocal
    from app.services import app_settings
    import json as _json

    db = SessionLocal()
    app_settings.set_setting(
        db, "icp_profile",
        _json.dumps({
            "keywords": ["wireless presentation remote"],
            "tier2_countries": ["Spain"],
            "weights": {"category": 1},
            "approve_threshold": 65,
        }),
    )
    result = icp.align_stored_icp(db)
    assert result["changed"] is True
    assert "presentation clicker" in result["after"]["keywords"]
    assert "Portugal" in result["after"]["tier2_countries"]
    assert result["after"]["weights"] == icp.DEFAULT_ICP["weights"]
    eff = icp.load_icp(db)
    assert "presentation clicker" in eff["keywords"]
    # Stored non-aligned fields survive.
    assert eff["approve_threshold"] == 65
    # Second run is a no-op.
    assert icp.align_stored_icp(db)["changed"] is False


# ---------------------------------------------------------------------
# B7: pipeline high-score alert
# ---------------------------------------------------------------------

def test_pipeline_high_candidates_threshold_70(client):
    from app.database import SessionLocal

    db = SessionLocal()
    _candidate(db, "High Seventy", icp_score=70)
    _candidate(db, "Mid Sixty", icp_score=60)
    overview = pipeline.pipeline_overview(db)
    assert overview["high_candidates"] == 1
    leads_stage = overview["stages"][0]
    assert "待审高分候选 1" in leads_stage["sub"]
    assert leads_stage["alert"]
    assert leads_stage["href"] == "/acquisition/candidates"


def test_pipeline_high_candidates_quiet_zero(client):
    from app.database import SessionLocal

    db = SessionLocal()
    overview = pipeline.pipeline_overview(db)
    assert overview["high_candidates"] == 0
    leads_stage = overview["stages"][0]
    assert "待审高分候选 0" in leads_stage["sub"]
    assert leads_stage["alert"] == ""
