"""Attention grading + snooze (four channels) + company aggregates."""

from datetime import datetime, timedelta

import pytest

from app.database import SessionLocal
from app.services import attention

NOW = datetime(2026, 12, 24, 4, 0, 0)  # 12:00 Shanghai


def test_red_assigned_question_unanswered():
    a = attention.classify(
        status="pending", assigned_user_id=2, current_user_id=2, unread=1,
        last_inbound_at=NOW - timedelta(minutes=30),
        last_inbound_text="Can you send the MOQ?",
        now=NOW,
    )
    assert a["level"] == "red" and a["need"] == "reply"
    assert "指派给我" in a["reason"] and "提问未答" in a["reason"]


def test_yellow_unread_only_and_unassigned_pending():
    a = attention.classify(
        status="following", unread=2,
        last_inbound_at=NOW - timedelta(minutes=5),
        last_outbound_at=NOW - timedelta(minutes=1),
        now=NOW,
    )
    assert a["level"] == "yellow" and a["need"] == "read"
    b = attention.classify(
        status="pending", unread=0,
        last_inbound_at=NOW - timedelta(minutes=5),
        last_inbound_text="hello",
        now=NOW,
    )
    assert b["level"] == "yellow" and "未指派" in b["reason"]


def test_red_waiting_over_4h_and_done_none():
    a = attention.classify(
        status="pending",
        last_inbound_at=NOW - timedelta(hours=6), now=NOW,
    )
    assert a["level"] == "red"
    d = attention.classify(status="done", unread=3, now=NOW)
    assert d["level"] == "none"


def test_snooze_grey_then_expires_back():
    until = attention.snooze_until("tomorrow", now=NOW)
    # Tomorrow 09:00 Shanghai = 01:00 UTC next day.
    assert until == datetime(2026, 12, 25, 1, 0, 0)
    a = attention.classify(
        status="pending", assigned_user_id=2, unread=1,
        last_inbound_at=NOW, last_inbound_text="price?",
        snoozed_until=until, now=NOW,
    )
    assert a["level"] == "grey" and a["snoozed"]
    expired = attention.classify(
        status="pending", assigned_user_id=2, unread=1,
        last_inbound_at=NOW, last_inbound_text="price?",
        snoozed_until=until, now=until + timedelta(minutes=1),
    )
    assert expired["level"] == "red" and not expired["snoozed"]
    assert attention.snooze_until("clear", now=NOW) is None
    with pytest.raises(ValueError):
        attention.snooze_until("next-week", now=NOW)


def test_is_question():
    assert attention.is_question("请问 MOQ 是多少？")
    assert attention.is_question("What is the lead time")
    assert not attention.is_question("Thanks, received.")


def _seed_whatsapp(db):
    from app.models import (
        MessageDirection, User, WhatsappAccount, WhatsappConversation,
        WhatsappMessage,
    )

    user = db.query(User).first()
    account = WhatsappAccount(
        name="GNKER", phone_number="8618046650018",
        phone_number_id="1382360731636757", status="CONNECTED",
    )
    db.add(account)
    db.flush()
    conv = WhatsappConversation(
        account_id=account.id, wa_id="8613800000000",
        assigned_user_id=user.id, status="pending",
        last_inbound_at=datetime.utcnow() - timedelta(minutes=20),
    )
    db.add(conv)
    db.add(WhatsappMessage(
        account_id=account.id, provider_id="wamid.att1",
        direction=MessageDirection.INCOMING, wa_id="8613800000000",
        customer_name="Buyer", body_text="Can you quote 500 pcs?",
        msg_type="text", status="received",
        received_at=datetime.utcnow() - timedelta(minutes=20),
    ))
    db.commit()
    return account, conv


def test_whatsapp_list_red_badge_and_snooze_flow(client):
    db = SessionLocal()
    account, conv = _seed_whatsapp(db)
    account_id = account.id
    db.close()
    page = client.get("/whatsapp")
    assert page.status_code == 200
    assert "attention-red" in page.text and "提问未答" in page.text
    r = client.post(
        f"/whatsapp/{account_id}/8613800000000/snooze",
        data={"option": "tomorrow"}, follow_redirects=False,
    )
    assert r.status_code == 303
    page = client.get("/whatsapp")
    assert "attention-grey" in page.text and "稍后处理" in page.text
    r = client.post(
        f"/whatsapp/{account_id}/8613800000000/snooze",
        data={"option": "bogus"}, follow_redirects=False,
    )
    assert r.status_code == 400


def test_snooze_endpoints_other_channels(client):
    from app.models import (
        MailAccount, MailProvider, Message, MessageDirection,
    )
    from app.models.messenger import MessengerAccount, MessengerConversation
    from app.models.web_chat import WebChatConversation

    db = SessionLocal()
    m_acct = MessengerAccount(page_id="123", page_name="Gnker")
    db.add(m_acct)
    db.flush()
    db.add(MessengerConversation(account_id=m_acct.id, psid="999"))
    wc = WebChatConversation(visitor_token="tok-attention-1")
    db.add(wc)
    mail_acct = MailAccount(
        name="Sales", provider=MailProvider.IMAP_SMTP,
        email="sales@gnker.com",
    )
    db.add(mail_acct)
    db.flush()
    msg = Message(
        account_id=mail_acct.id, provider_id="m1",
        direction=MessageDirection.INCOMING, subject="Quote?",
        sender="buyer@example.com", folder="INBOX",
        received_at=datetime.utcnow(),
    )
    db.add(msg)
    db.commit()
    wc_id, msg_id, m_id = wc.id, msg.id, m_acct.id
    db.close()

    for url in (
        f"/messenger/{m_id}/999/snooze",
        f"/web-chat/{wc_id}/snooze",
        f"/mail/{msg_id}/snooze",
    ):
        r = client.post(url, data={"option": "3h"}, follow_redirects=False)
        assert r.status_code == 303, url
    db = SessionLocal()
    assert db.get(WebChatConversation, wc_id).snoozed_until is not None
    assert db.get(Message, msg_id).snoozed_until is not None
    conv = db.query(MessengerConversation).first()
    assert conv.snoozed_until is not None
    db.close()
    # Mail list shows the grey snooze badge.
    page = client.get("/mail")
    assert page.status_code == 200 and "稍后处理" in page.text


def test_company_aggregates(client):
    from app.models import Company, Opportunity, Quote, Sample
    from app.models.opportunity import OpportunityStage

    db = SessionLocal()
    company = Company(name="Agg Buyer Ltd", country="DE")
    db.add(company)
    db.flush()
    won = Opportunity(
        company_id=company.id, title="Won deal",
        stage=OpportunityStage.WON, amount=12000, currency="USD",
    )
    open_ = Opportunity(
        company_id=company.id, title="Open deal",
        stage=OpportunityStage.QUOTE_SENT, amount=3000, currency="EUR",
    )
    db.add_all([won, open_])
    db.flush()
    db.add(Quote(
        opportunity_id=open_.id, quote_number="RL-2026-900",
        amount=3000, currency="EUR",
    ))
    db.add(Sample(
        opportunity_id=open_.id, product_name="K400", quantity=2,
    ))
    db.commit()
    cid = company.id
    db.close()
    page = client.get(f"/companies/{cid}")
    assert page.status_code == 200
    assert "关联聚合" in page.text
    assert "USD 12,000.00" in page.text
    assert "EUR 3,000.00" in page.text
    assert "RL-2026-900" in page.text
    assert "K400" in page.text
