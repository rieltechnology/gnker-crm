"""Quote one-click email + WhatsApp company-timeline events."""

from datetime import datetime

from app.database import SessionLocal
from app.models import (
    Company,
    MailAccount,
    MailProvider,
    Opportunity,
    Person,
    Quote,
    WhatsappAccount,
    WhatsappMessage,
)
from app.models.mail import MessageDirection
from app.models.opportunity import OpportunityStage
from app.routers import quotes as quotes_router
from app.routers.companies import _company_whatsapp_events, _timeline


def _fixtures(db):
    company = Company(name="Acme Trading", website="https://www.acme.test")
    db.add(company)
    db.commit()
    db.refresh(company)
    person = Person(
        company_id=company.id,
        name="Daniel Buyer",
        email="daniel@acme.test",
        phone="+1 415 555 0132",
    )
    db.add(person)
    db.commit()
    db.refresh(person)
    opp = Opportunity(
        company_id=company.id,
        person_id=person.id,
        title="K500 deal",
        stage=OpportunityStage.INQUIRY,
    )
    db.add(opp)
    db.commit()
    db.refresh(opp)
    quote = Quote(
        opportunity_id=opp.id, quote_number="Q-2026-001", amount=500.0, currency="USD"
    )
    db.add(quote)
    account = MailAccount(
        name="Sales",
        provider=MailProvider.IMAP_SMTP,
        email="sales@gnker.com",
        can_send=True,
    )
    db.add(account)
    db.commit()
    db.refresh(quote)
    db.refresh(account)
    return company, person, opp, quote, account


def test_send_quote_email_advances_stage(client, monkeypatch):
    db = SessionLocal()
    company, person, opp, quote, account = _fixtures(db)
    quote_id, opp_id, account_id = quote.id, opp.id, account.id
    db.close()

    sent = {}

    def fake_send_mail(db_, account_, to_addrs, cc_addrs, subject, body, quote_pdf=None, **kw):
        sent.update(
            account=account_.email,
            to=to_addrs,
            subject=subject,
            pdf_name=quote_pdf[0] if quote_pdf else None,
            pdf_size=len(quote_pdf[1]) if quote_pdf else 0,
        )
        return None

    monkeypatch.setattr(quotes_router, "send_mail", fake_send_mail)

    resp = client.post(
        f"/quotes/{quote_id}/send-email",
        data={
            "account_id": str(account_id),
            "to": "daniel@acme.test",
            "subject": "Quotation Q-2026-001 — GNKER",
            "body": "Dear Daniel Buyer,\n\nPlease find attached our quotation.",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "sent=1" in resp.headers["location"]
    assert sent["to"] == ["daniel@acme.test"]
    assert sent["pdf_name"] == "quotation-Q-2026-001.pdf"
    assert sent["pdf_size"] > 0

    db = SessionLocal()
    opp = db.get(Opportunity, opp_id)
    assert opp.stage == OpportunityStage.QUOTE_SENT
    assert "已发送报价 Q-2026-001" in opp.notes
    db.close()


def test_send_quote_email_failure_keeps_stage(client, monkeypatch):
    db = SessionLocal()
    company, person, opp, quote, account = _fixtures(db)
    quote_id, opp_id, account_id = quote.id, opp.id, account.id
    db.close()

    def failing_send_mail(*args, **kwargs):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(quotes_router, "send_mail", failing_send_mail)

    resp = client.post(
        f"/quotes/{quote_id}/send-email",
        data={
            "account_id": str(account_id),
            "to": "daniel@acme.test",
            "subject": "Quotation",
            "body": "body",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]

    db = SessionLocal()
    assert db.get(Opportunity, opp_id).stage == OpportunityStage.INQUIRY
    db.close()


def test_whatsapp_timeline_matching():
    db = SessionLocal()
    company, person, opp, quote, account = _fixtures(db)
    wa_account = WhatsappAccount(
        name="GNKER",
        phone_number="8618823763418",
        phone_number_id="pid-1",
    )
    db.add(wa_account)
    db.commit()
    db.refresh(wa_account)

    by_link = WhatsappMessage(
        account_id=wa_account.id,
        direction=MessageDirection.INCOMING,
        wa_id="14155550132",
        customer_name="Daniel",
        body_text="Can you do logo printing?",
        company_id=company.id,
        received_at=datetime.utcnow(),
    )
    by_phone = WhatsappMessage(
        account_id=wa_account.id,
        direction=MessageDirection.OUTGOING,
        wa_id="14155550132",
        body_text="Yes, OEM logo from 200 pcs.",
        received_at=datetime.utcnow(),
    )
    unrelated = WhatsappMessage(
        account_id=wa_account.id,
        direction=MessageDirection.INCOMING,
        wa_id="447911123456",
        body_text="hello?",
        received_at=datetime.utcnow(),
    )
    db.add_all([by_link, by_phone, unrelated])
    db.commit()

    events = _company_whatsapp_events(db, company)
    labels = {e["label"] for e in events}
    assert labels == {"Can you do logo printing?", "Yes, OEM logo from 200 pcs."}
    assert all(e["kind"] == "WhatsApp" for e in events)
    assert all(e["url"] == f"/whatsapp/{wa_account.id}/14155550132" for e in events)

    timeline = _timeline(db, company, [opp], [quote], [])
    assert "WhatsApp" in [e["kind"] for e in timeline]
    db.close()
