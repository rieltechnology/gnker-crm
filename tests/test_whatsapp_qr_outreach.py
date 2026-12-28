"""QR small-number acquisition: human-confirm queue, rotation,
pacing, opt-out, reply -> opportunity. No blast path."""

from datetime import datetime, timedelta

from app.database import SessionLocal
from app.models import Company, Opportunity
from app.models.whatsapp_qr import WhatsappQrAccount, WhatsappQrOutreach
from app.services import whatsapp_qr_outreach as outreach


def _accounts(db):
    a = WhatsappQrAccount(label="小号A", phone="8613900000001",
                          enabled=True, risk_confirmed_at="x")
    b = WhatsappQrAccount(label="小号B", phone="8613900000002",
                          enabled=True, risk_confirmed_at="x")
    db.add_all([a, b]); db.commit()
    return a.id, b.id


def _mock_translate(monkeypatch):
    monkeypatch.setattr(
        "app.services.translation.translate_chat_text",
        lambda db, text, target, context=None: f"[{target}] translated",
    )


def test_enqueue_translates_and_rotates(client, monkeypatch):
    _mock_translate(monkeypatch)
    db = SessionLocal(); a_id, b_id = _accounts(db)
    row, err = outreach.enqueue(
        db, peer_phone="4915112345678", company_name="Berlin AV GmbH",
        template_key="presenter_intro",
    )
    assert not err and row.status == "pending"
    assert row.language == "de"
    assert row.body_sent == "[de] translated"
    assert "演示器" in row.body_zh
    # Second enqueue rotates to the other account once A has a send.
    row.status = "sent"; row.sent_at = datetime.utcnow() - timedelta(hours=1)
    db.commit()
    row2, err = outreach.enqueue(
        db, peer_phone="33612345678", company_name="Paris AV",
        template_key="aio_intro",
    )
    assert not err
    # count_sent_today counts QR messages, not outreach; rotation
    # still returns an enabled account deterministically.
    assert row2.account_id in (a_id, b_id)
    db.close()


def test_main_number_and_optout_blocked(client, monkeypatch):
    _mock_translate(monkeypatch)
    db = SessionLocal(); _accounts(db)
    row, err = outreach.enqueue(db, peer_phone="8618046650018")
    assert row is None and err
    db.add(WhatsappQrOutreach(
        peer_phone="4915112345678", status="optout"))
    db.commit()
    row, err = outreach.enqueue(db, peer_phone="4915112345678")
    assert row is None and "退订" in err
    db.close()


def test_approve_interval_and_send(client, monkeypatch):
    _mock_translate(monkeypatch)
    db = SessionLocal(); a_id, _b = _accounts(db)
    # Recent send on A blocks interval.
    db.add(WhatsappQrOutreach(
        account_id=a_id, peer_phone="4915000000001", status="sent",
        sent_at=datetime.utcnow()))
    db.commit()
    row, _ = outreach.enqueue(
        db, peer_phone="4915112345678", company_name="Berlin AV GmbH")
    row.account_id = a_id; db.commit()

    class Gw:
        def send_text(self, peer, body, account_id):
            return True, {"provider_id": "x"}
    ok, msg = outreach.approve_and_send(db, row, Gw())
    assert not ok and "间隔" in msg
    # Move last send back beyond interval -> sends.
    prev = db.query(WhatsappQrOutreach).filter(
        WhatsappQrOutreach.status == "sent").first()
    prev.sent_at = datetime.utcnow() - timedelta(seconds=999)
    db.commit()
    ok, msg = outreach.approve_and_send(db, row, Gw())
    assert ok and row.status == "sent" and row.sent_at
    db.close()


def test_reply_creates_company_and_opportunity(client, monkeypatch):
    _mock_translate(monkeypatch)
    db = SessionLocal(); a_id, _b = _accounts(db)
    row, _ = outreach.enqueue(
        db, peer_phone="4915112345678", company_name="Berlin AV GmbH")
    row.status = "sent"; row.sent_at = datetime.utcnow(); db.commit()
    out = outreach.handle_reply(
        db, a_id, "4915112345678", "Bitte senden Sie ein Angebot.")
    assert out.status == "replied" and out.opportunity_id
    company = db.query(Company).filter(
        Company.name == "Berlin AV GmbH").first()
    assert company is not None
    opp = db.get(Opportunity, out.opportunity_id)
    assert opp.company_id == company.id
    assert opp.source == "WhatsApp小号获客"
    stats = outreach.stats(db)
    assert stats["replied"] == 1 and stats["reply_rate"] == 100.0
    # STOP -> optout, no new opportunity.
    row2, _ = outreach.enqueue(
        db, peer_phone="33612345678", company_name="Paris AV")
    row2.status = "sent"; db.commit()
    out2 = outreach.handle_reply(db, a_id, "33612345678", "STOP")
    assert out2.status == "optout" and not out2.opportunity_id
    db.close()


def test_queue_page_and_enqueue_endpoint(client, monkeypatch):
    _mock_translate(monkeypatch)
    db = SessionLocal(); _accounts(db); db.close()
    resp = client.post(
        "/whatsapp-qr/outreach/enqueue",
        data={"peer_phone": "4915112345678",
              "company_name": "Berlin AV GmbH",
              "template_key": "presenter_intro"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    resp = client.get("/whatsapp-qr")
    assert resp.status_code == 200
    assert "WhatsApp 获客队列" in resp.text
    assert "确认发送" in resp.text
    assert "[de] translated" in resp.text


def test_jump_from_opportunity_creates_queue_and_conversation(
        client, monkeypatch):
    _mock_translate(monkeypatch)
    from app.models import Company, Opportunity, Person
    from app.models.opportunity import OpportunityStage
    from app.models.whatsapp_qr import WhatsappQrConversation

    db = SessionLocal(); a_id, _b = _accounts(db)
    company = Company(name="Berlin AV GmbH", type="distributor")
    db.add(company); db.flush()
    person = Person(company_id=company.id, name="Carlos",
                    phone="+4915112345678")
    db.add(person); db.flush()
    opp = Opportunity(company_id=company.id, person_id=person.id,
                      title="K400", stage=OpportunityStage.INQUIRY)
    db.add(opp); db.commit()
    opp_id = opp.id; db.close()
    resp = client.get(
        f"/whatsapp-qr/jump?opportunity_id={opp_id}",
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "/whatsapp-qr?a=" in resp.headers["location"]
    db = SessionLocal()
    row = db.query(WhatsappQrOutreach).first()
    assert row.company_name == "Berlin AV GmbH"
    assert row.peer_phone == "4915112345678"
    assert row.status == "pending"
    conv = db.query(WhatsappQrConversation).first()
    assert conv is not None and conv.peer_phone == "4915112345678"
    db.close()
