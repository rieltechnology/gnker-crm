"""Mail "开发信回信" monitor: genuine replies to sent outreach-sequence
emails, plus the sidebar badge.

All buyer data here is fake (example.com / test companies) — the real
buyer list is never written into code or tests.
"""

from datetime import datetime, timedelta

import pytest

from app.database import SessionLocal
from app.models import (
    AcquisitionLead,
    LeadStatus,
    MailAccount,
    Message,
    OutreachSend,
    OutreachSequence,
    SequenceStatus,
)
from app.models.mail import MailProvider, MessageDirection
from app.services import acquisition as acq
from app.services.sequence_replies import (
    count_unread_sequence_replies,
    sequence_reply_messages,
)


_OPEN_SESSIONS: list = []


@pytest.fixture(autouse=True)
def close_test_sessions():
    yield
    for session in _OPEN_SESSIONS:
        try:
            session.close()
        except Exception:  # noqa: BLE001 — teardown must not fail tests
            pass
    _OPEN_SESSIONS.clear()


def _db():
    session = SessionLocal()
    _OPEN_SESSIONS.append(session)
    return session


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
        "city": "Berlin",
        "website": "https://testbuyer.example.com",
        "lead_type": "distributor",
        "source": "distributor-research",
        "lead_score": 80,
        "status": LeadStatus.NEW,
        "contact_name": "Anna Test",
        "contact_email": "anna@testbuyer.example.com",
        "batch": "2026-11-30-01",
    }
    data.update(kw)
    lead = AcquisitionLead(**data)
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


def _msg(db, account, **kw):
    data = {
        "account_id": account.id,
        "provider_id": f"INBOX:{id(kw) % 100000}",
        "direction": MessageDirection.INCOMING,
        "subject": "Re: Wireless presentation remotes",
        "sender": "anna@testbuyer.example.com",
        "recipients": "sales@mail.gnker.com",
        "folder": "INBOX",
        "is_read": False,
        "is_deleted": False,
    }
    data.update(kw)
    msg = Message(**data)
    db.add(msg)
    db.commit()
    db.refresh(msg)
    return msg


def _sent_step(db, seq, account, header):
    """A sent sequence step, traceable to its Message-ID header."""
    sent = Message(
        account_id=account.id,
        provider_id=f"Sent:{header}",
        direction=MessageDirection.OUTGOING,
        subject="Wireless presentation remotes — GNKER",
        sender="sales@mail.gnker.com",
        recipients="anna@testbuyer.example.com",
        folder="Sent",
        is_read=True,
        message_id_header=header,
    )
    db.add(sent)
    db.commit()
    db.refresh(sent)
    row = OutreachSend(
        sequence_id=seq.id,
        step=1,
        status="sent",
        sent_at=datetime.utcnow() - timedelta(days=1),
        message_id=sent.id,
    )
    db.add(row)
    db.commit()
    return row


# ---------------------------------------------------------------------
# (a) sender match
# ---------------------------------------------------------------------

def test_sender_match_reply_is_listed(client):
    db = _db()
    account = _account(db)
    lead = _lead(db)
    seq = acq.start_sequence(db, lead)
    reply = _msg(
        db, account,
        provider_id="INBOX:100",
        received_at=seq.started_at + timedelta(hours=2),
    )
    assert [m.id for m in sequence_reply_messages(db)] == [reply.id]
    assert count_unread_sequence_replies(db) == 1


def test_sender_match_is_case_insensitive(client):
    db = _db()
    account = _account(db)
    lead = _lead(db)
    seq = acq.start_sequence(db, lead)
    reply = _msg(
        db, account,
        provider_id="INBOX:101",
        sender="ANNA@TestBuyer.Example.com",
        received_at=seq.started_at + timedelta(hours=2),
    )
    assert [m.id for m in sequence_reply_messages(db)] == [reply.id]


def test_reply_before_sequence_start_is_excluded(client):
    db = _db()
    account = _account(db)
    lead = _lead(db)
    seq = acq.start_sequence(db, lead)
    _msg(
        db, account,
        provider_id="INBOX:102",
        subject="Old mail from before the sequence",
        received_at=seq.started_at - timedelta(days=30),
    )
    assert sequence_reply_messages(db) == []
    assert count_unread_sequence_replies(db) == 0


# ---------------------------------------------------------------------
# (b) thread match — colleague replies from a different address
# ---------------------------------------------------------------------

def test_thread_match_reply_from_different_sender_is_listed(client):
    db = _db()
    account = _account(db)
    lead = _lead(db)
    seq = acq.start_sequence(db, lead)
    header = "<step1-abc@mail.gnker.com>"
    _sent_step(db, seq, account, header)
    by_in_reply_to = _msg(
        db, account,
        provider_id="INBOX:110",
        sender="colleague@testbuyer.example.com",
        in_reply_to=header,
        received_at=seq.started_at + timedelta(hours=3),
    )
    by_references = _msg(
        db, account,
        provider_id="INBOX:111",
        sender="boss@testbuyer.example.com",
        in_reply_to="",
        references_header=f"<other@mail.gnker.com> {header}",
        received_at=seq.started_at + timedelta(hours=4),
    )
    ids = [m.id for m in sequence_reply_messages(db)]
    assert by_in_reply_to.id in ids
    assert by_references.id in ids
    assert count_unread_sequence_replies(db) == 2


# ---------------------------------------------------------------------
# (c) warm-up style mail is excluded
# ---------------------------------------------------------------------

def test_warmup_style_mail_is_excluded(client):
    db = _db()
    account = _account(db)
    lead = _lead(db)
    seq = acq.start_sequence(db, lead)
    # Warm-up peer: not a lead, references no sequence Message-ID.
    _msg(
        db, account,
        provider_id="INBOX:120",
        subject="Warming up — let's connect",
        sender="warmup-peer@example.net",
        in_reply_to="",
        references_header="",
        received_at=seq.started_at + timedelta(hours=1),
    )
    # Warm-up thread replying to some other (non-sequence) message.
    _msg(
        db, account,
        provider_id="INBOX:121",
        subject="Re: warm-up",
        sender="another-peer@example.net",
        in_reply_to="<warmup-thread@example.net>",
        references_header="<warmup-thread@example.net>",
        received_at=seq.started_at + timedelta(hours=1),
    )
    assert sequence_reply_messages(db) == []
    assert count_unread_sequence_replies(db) == 0


# ---------------------------------------------------------------------
# (d) reply stays listed after the sequence is marked REPLIED
# ---------------------------------------------------------------------

def test_reply_still_listed_after_sequence_marked_replied(client):
    db = _db()
    account = _account(db)
    lead = _lead(db)
    seq = acq.start_sequence(db, lead)
    reply = _msg(
        db, account,
        provider_id="INBOX:130",
        received_at=seq.started_at + timedelta(hours=2),
    )
    # Simulate detect_replies having run: sequence -> REPLIED.
    seq.status = SequenceStatus.REPLIED
    seq.replied_at = datetime.utcnow()
    db.add(seq)
    db.commit()
    assert [m.id for m in sequence_reply_messages(db)] == [reply.id]
    assert count_unread_sequence_replies(db) == 1


# ---------------------------------------------------------------------
# (e) outgoing mail never enters the set
# ---------------------------------------------------------------------

def test_outgoing_mail_is_excluded(client):
    db = _db()
    account = _account(db)
    lead = _lead(db)
    seq = acq.start_sequence(db, lead)
    _msg(
        db, account,
        provider_id="Sent:140",
        direction=MessageDirection.OUTGOING,
        subject="Warm-up send",
        sender="sales@mail.gnker.com",
        recipients="warmup-peer@example.net",
        folder="Sent",
        is_read=True,
        received_at=seq.started_at + timedelta(hours=1),
    )
    assert sequence_reply_messages(db) == []


# ---------------------------------------------------------------------
# (f) badge counts only unread replies
# ---------------------------------------------------------------------

def test_unread_count_ignores_read_replies(client):
    db = _db()
    account = _account(db)
    lead = _lead(db)
    seq = acq.start_sequence(db, lead)
    _msg(
        db, account,
        provider_id="INBOX:150",
        is_read=False,
        received_at=seq.started_at + timedelta(hours=2),
    )
    _msg(
        db, account,
        provider_id="INBOX:151",
        is_read=True,
        received_at=seq.started_at + timedelta(hours=3),
    )
    assert len(sequence_reply_messages(db)) == 2
    assert count_unread_sequence_replies(db) == 1


# ---------------------------------------------------------------------
# Page + sidebar badge
# ---------------------------------------------------------------------

def test_replies_page_renders_list_and_empty_state(client):
    resp = client.get("/mail/replies")
    assert resp.status_code == 200
    assert "开发信回信" in resp.text
    assert "暂无开发信回信" in resp.text

    db = _db()
    account = _account(db)
    lead = _lead(db)
    seq = acq.start_sequence(db, lead)
    _msg(
        db, account,
        provider_id="INBOX:160",
        subject="Re: Wireless presentation remotes — interested",
        received_at=seq.started_at + timedelta(hours=2),
    )
    resp = client.get("/mail/replies")
    assert resp.status_code == 200
    assert "interested" in resp.text
    assert "暂无开发信回信" not in resp.text


def test_sidebar_badge_shows_unread_reply_count(client):
    db = _db()
    account = _account(db)
    lead = _lead(db)
    seq = acq.start_sequence(db, lead)
    reply = _msg(
        db, account,
        provider_id="INBOX:170",
        received_at=seq.started_at + timedelta(hours=2),
    )
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    assert '<span>开发信回信</span> <span class="nav-badge">1</span>' in resp.text
    # Opening the reply marks it read; the badge then disappears.
    reply.is_read = True
    db.add(reply)
    db.commit()
    resp = client.get("/dashboard")
    assert '<span>开发信回信</span> <span class="nav-badge">' not in resp.text
    # The entry itself stays in the sidebar either way.
    assert 'href="/mail/replies"' in resp.text
