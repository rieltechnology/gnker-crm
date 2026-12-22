"""Shared rich profile rail in WhatsApp / mail / Messenger consoles."""

import json
from datetime import date, datetime, timedelta

from app.database import SessionLocal
from app.models import (
    Company,
    CustomerTag,
    MailAccount,
    Message,
    MessageDirection,
    MessengerAccount,
    MessengerConversation,
    MessengerMessage,
    Opportunity,
    Person,
    ProformaInvoice,
    Quote,
    Sample,
    Task,
    WhatsappAccount,
    WhatsappMessage,
)
from app.models.mail import MailProvider
from app.models.opportunity import OpportunityStage
from app.models.task import TaskStatus
from app.services.crypto import encrypt_str
from app.services.profile_rail import build_profile_rail, local_time_for

WA_ID = "4915112345678"


def _seed_rich(db):
    now = datetime.utcnow()
    company = Company(
        name="Berlin AV GmbH", country="Germany", type="distributor",
        source="网站询盘",
    )
    db.add(company)
    db.flush()
    person = Person(
        company_id=company.id, name="Carlos Rivera",
        email="carlos@example.com", phone="+" + WA_ID,
        title="Purchasing Manager",
    )
    db.add(person)
    db.flush()
    opp = Opportunity(
        company_id=company.id, person_id=person.id,
        title="K400 OEM 500pcs", stage=OpportunityStage.SAMPLE_SENT,
        source="网站询盘", amount=12500, currency="USD",
        updated_at=now - timedelta(days=3),
    )
    won = Opportunity(
        company_id=company.id, person_id=person.id,
        title="K400 首单", stage=OpportunityStage.WON,
        amount=8000, currency="USD",
        updated_at=now - timedelta(days=20),
    )
    db.add_all([opp, won])
    db.flush()
    quote = Quote(
        opportunity_id=opp.id, quote_number="QT-2026-001",
        amount=12500, currency="USD",
        valid_until=date.today() + timedelta(days=15),
        created_at=now - timedelta(days=5),
    )
    db.add(quote)
    db.flush()
    db.add(ProformaInvoice(
        pi_number="PI-2026-001", quote_id=quote.id,
        opportunity_id=opp.id, snapshot="{}",
        created_at=now - timedelta(days=4),
    ))
    db.add(Sample(
        opportunity_id=opp.id, product_name="K400", quantity=2,
        shipped_date=date.today() - timedelta(days=2),
        tracking_number="SF123456",
        created_at=now - timedelta(days=3),
    ))
    db.add(CustomerTag(company_id=company.id, name="高意向"))
    db.add(Task(
        title="周二问数量确认", status=TaskStatus.OPEN,
        due_date=date.today() - timedelta(days=1),
        related_type="company", related_id=company.id,
    ))
    # Similar customer: same country, earlier stage.
    other = Company(name="Munich Media GmbH", country="Germany")
    db.add(other)
    db.flush()
    db.add(Opportunity(
        company_id=other.id, title="一体机询盘",
        stage=OpportunityStage.INQUIRY,
    ))
    # WhatsApp account + linked thread with a reply pair (60 min).
    wa = WhatsappAccount(
        name="GNKER 销售", phone_number="8618046650018",
        phone_number_id="123456789012345", waba_id="987654321098765",
        status="CONNECTED",
    )
    db.add(wa)
    db.flush()
    wa.credentials_encrypted = encrypt_str(
        json.dumps({"access_token": "test-token"})
    )
    db.add(WhatsappMessage(
        account_id=wa.id, wa_id=WA_ID, customer_name="Carlos Rivera",
        direction=MessageDirection.INCOMING, msg_type="text",
        body_text="Sample received, looks good.",
        company_id=company.id, person_id=person.id,
        received_at=now - timedelta(hours=2), is_read=True,
    ))
    db.add(WhatsappMessage(
        account_id=wa.id, wa_id=WA_ID, customer_name="Carlos Rivera",
        direction=MessageDirection.OUTGOING, msg_type="text",
        body_text="Great, shall we confirm quantity?",
        company_id=company.id, person_id=person.id,
        received_at=now - timedelta(hours=1), is_read=True,
    ))
    # Mail account + linked message.
    mail_acc = MailAccount(
        name="Sales", provider=MailProvider.IMAP_SMTP,
        email="sales@gnker.com", can_send=True,
    )
    db.add(mail_acc)
    db.flush()
    msg = Message(
        account_id=mail_acc.id, provider_id="INBOX:1", folder="INBOX",
        direction=MessageDirection.INCOMING,
        subject="K400 sample feedback",
        sender="Carlos Rivera <carlos@example.com>",
        recipients="sales@gnker.com",
        body_text="Sample looks good.",
        thread_id="thread-1",
        company_id=company.id, person_id=person.id,
        is_read=False, is_deleted=False,
        received_at=now - timedelta(hours=3),
    )
    db.add(msg)
    # Messenger account + linked conversation/message.
    ms_acc = MessengerAccount(page_id="795310507175090", page_name="Gnker")
    db.add(ms_acc)
    db.flush()
    conv = MessengerConversation(
        account_id=ms_acc.id, psid="12345",
        customer_name="Carlos Rivera", status="pending",
        company_id=company.id, person_id=person.id,
    )
    db.add(conv)
    db.flush()
    db.add(MessengerMessage(
        account_id=ms_acc.id, conversation_id=conv.id, mid="mid.1",
        direction="incoming", psid="12345",
        body_text="Hello from Messenger",
        sent_at=now - timedelta(hours=4),
    ))
    db.commit()
    return {
        "company_id": company.id, "person_id": person.id,
        "wa_id": wa.id, "msg_id": msg.id, "ms_id": ms_acc.id,
    }


def _assert_rich_rail(html):
    for text in [
        "客户阶段", "询盘", "报价", "样品", "成交", "样品已发",
        "标签", "高意向",
        "客户价值与时机", "累计成交", "$8,000.00",
        "上次报价", "5 天前",
        "平均响应", "约 60 分钟",
        "报价 / PI / 样品历史", "QT-2026-001", "PI-2026-001",
        "K400 × 2", "SF123456",
        "跨渠道时间线", "WhatsApp", "邮件", "Messenger",
        "类似客户", "Munich Media GmbH", "同国家",
        "下一步动作", "周二问数量确认", "超期",
        "客户当地时间", "按国家估算",
    ]:
        assert text in html, text


def test_rail_renders_in_whatsapp_console(client):
    db = SessionLocal()
    seed = _seed_rich(db)
    db.close()
    r = client.get(f"/whatsapp/{seed['wa_id']}/{WA_ID}")
    assert r.status_code == 200
    _assert_rich_rail(r.text)
    assert "会话管理" in r.text  # management card stays


def test_rail_renders_in_mail_console(client):
    db = SessionLocal()
    seed = _seed_rich(db)
    db.close()
    r = client.get(f"/mail/{seed['msg_id']}")
    assert r.status_code == 200
    _assert_rich_rail(r.text)


def test_rail_renders_in_messenger_console(client):
    db = SessionLocal()
    seed = _seed_rich(db)
    db.close()
    r = client.get(f"/messenger/{seed['ms_id']}/12345")
    assert r.status_code == 200
    _assert_rich_rail(r.text)
    assert "会话管理" in r.text


def test_rail_empty_states_and_unlinked(client):
    db = SessionLocal()
    company = Company(name="New Co", country="Atlantis")
    db.add(company)
    db.flush()
    person = Person(company_id=company.id, name="Nobody", email="n@x.com")
    db.add(person)
    db.commit()
    rail = build_profile_rail(db, company.id, person.id)
    assert rail["stage"] is None
    assert rail["won_by_currency"] == {}
    assert rail["local_time"] is None  # unknown country, no phone
    assert rail["timeline"] == []
    assert rail["similar"] == []
    assert build_profile_rail(db, None, None) is None
    db.close()


def test_local_time_by_country_and_phone():
    by_country = local_time_for("Germany")
    assert by_country and by_country["zone"] == "Europe/Berlin"
    by_phone = local_time_for("", "+49 151 12345678")
    assert by_phone and by_phone["zone"] == "Europe/Berlin"
    assert local_time_for("Atlantis", "") is None
    assert local_time_for("", "") is None


def test_add_remove_tag_and_add_task(client):
    db = SessionLocal()
    seed = _seed_rich(db)
    company_id = seed["company_id"]
    wa_id = seed["wa_id"]
    db.close()
    r = client.post(
        "/profile-rail/tags",
        data={
            "name": "K400", "company_id": str(company_id),
            "person_id": "", "next": f"/whatsapp/{wa_id}/{WA_ID}",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    # Duplicate (case-insensitive) is ignored, not an error.
    client.post(
        "/profile-rail/tags",
        data={"name": "k400", "company_id": str(company_id), "next": "/"},
        follow_redirects=False,
    )
    db = SessionLocal()
    tags = db.query(CustomerTag).filter_by(company_id=company_id).all()
    assert sorted(t.name for t in tags) == ["K400", "高意向"]
    tag_id = [t.id for t in tags if t.name == "K400"][0]
    db.close()
    r = client.post(
        f"/profile-rail/tags/{tag_id}/delete",
        data={"next": "/"}, follow_redirects=False,
    )
    assert r.status_code == 303
    r = client.post(
        "/profile-rail/tasks",
        data={
            "title": "寄出规格书", "due_date": "2026-12-30",
            "company_id": str(company_id), "next": "/",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    db = SessionLocal()
    assert db.query(CustomerTag).filter_by(company_id=company_id).count() == 1
    task = db.query(Task).filter_by(title="寄出规格书").one()
    assert task.related_type == "company"
    assert task.related_id == company_id
    assert task.due_date == date(2026, 12, 30)
    db.close()
    # Open-redirect guard: external next falls back to /.
    r = client.post(
        "/profile-rail/tags",
        data={"name": "x", "company_id": str(company_id),
              "next": "https://evil.example/"},
        follow_redirects=False,
    )
    assert r.headers["location"] == "/"
