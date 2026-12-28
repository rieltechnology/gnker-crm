"""Workbench batch4 (2026-12-28): bridge P0 + sidebar polish.

Candidate approval links straight to the deal, every channel rail
shares one action group with prefill, contacts get a detail page,
deals get an aggregated timeline, quotes get a lifecycle status,
samples link to the catalogue, fees are editable in-page, and the
sidebar overview is a fixed-height navy card (owner rejected the
batch3 white stretchy one).
"""

import html
from datetime import date, datetime, timedelta
from pathlib import Path

from app.database import SessionLocal
from app.models import (
    AcquisitionCandidate,
    Company,
    MailAccount,
    MailProvider,
    Message,
    MessageDirection,
    Opportunity,
    Person,
    Product,
    Quote,
    Sample,
    Task,
    User,
    UserRole,
    WhatsappAccount,
    WhatsappMessage,
)
from app.models.messenger import (
    MessengerAccount,
    MessengerConversation,
    MessengerMessage,
)
from app.models.opportunity import OpportunityStage
from app.models.platform_export import FeeRate
from app.models.tag import CustomerTag
from app.models.web_chat import WebChatConversation, WebChatMessage
from app.models.whatsapp_qr import (
    WhatsappQrAccount,
    WhatsappQrConversation,
    WhatsappQrMessage,
    WhatsappQrOutreach,
)
from app.services.passwords import hash_password
from app.services.sessions import COOKIE_NAME, make_session_cookie

ROOT = Path(__file__).resolve().parents[1]


def _t(resp):
    return html.unescape(resp.text)


def _seed(db):
    company = Company(name="Berlin AV GmbH", country="Germany",
                      type="distributor")
    db.add(company)
    db.flush()
    person = Person(company_id=company.id, name="Carlos Rivera",
                    email="carlos@example.com", phone="+4915112345678",
                    title="Purchasing Manager")
    db.add(person)
    db.flush()
    opp = Opportunity(company_id=company.id, person_id=person.id,
                      title="K400 OEM inquiry",
                      stage=OpportunityStage.QUOTE_SENT, source="WhatsApp",
                      amount=12000, currency="USD")
    db.add(opp)
    db.flush()
    product = Product(name="K400 presenter", sku="K400")
    db.add(product)
    db.flush()
    return company, person, opp, product


# ---- sidebar polish (owner feedback on batch3) ----

def test_sidebar_panel_navy_fixed_height(client):
    page = client.get("/today")
    assert page.status_code == 200
    text = _t(page)
    assert text.count('class="sidebar-stat') == 6
    # label left, number right
    assert '<span>邮件未读</span><b>' in text
    css = (ROOT / "app/static/css/style.css").read_text(encoding="utf-8")
    tail = css[css.index("工作台第4批：侧栏概览打磨"):]
    assert "background: rgba(255, 255, 255, .07)" in tail
    assert "flex: none" in tail  # fixed height, never stretches
    assert ".sidebar .nav { flex: 1 1 auto" in tail  # nav absorbs rest
    assert "height: 34px" in tail
    assert "margin: 10px 0 0" in tail  # same width as nav
    assert "text-align: right" in tail
    assert "tabular-nums" in tail


# ---- 1. candidate approval -> deal ----

def test_candidate_approve_links_straight_to_opportunity(client):
    db = SessionLocal()
    cand = AcquisitionCandidate(
        company_name="Lyon AV SARL", website="https://lyon-av.example",
        country="France", status="pending", icp_score=82)
    db.add(cand)
    db.commit()
    cand_id = cand.id
    db.close()
    resp = client.post(f"/acquisition/candidates/{cand_id}/approve",
                       follow_redirects=False)
    assert resp.status_code == 303
    location = resp.headers["location"]
    assert "status=imported" in location
    assert "notice=approved" in location
    assert "opp=" in location
    db = SessionLocal()
    cand = db.get(AcquisitionCandidate, cand_id)
    assert cand.status == "imported"
    assert cand.company_id and cand.opportunity_id
    opp_id, company_id = cand.opportunity_id, cand.company_id
    db.close()
    page = client.get(location)
    assert page.status_code == 200
    text = _t(page)
    assert "已批准并建商机" in text
    assert f'href="/opportunities/{opp_id}"' in text
    assert f'href="/companies/{company_id}"' in text
    # imported card itself carries the bridge
    assert "已建商机" in text
    assert "直达商机" in text
    assert f'href="/quotes/new?opportunity_id={opp_id}"' in text


def test_candidate_approve_duplicate_is_honest(client):
    db = SessionLocal()
    db.add(Company(name="Dup Co", website="https://dup.example"))
    cand = AcquisitionCandidate(
        company_name="Dup Co", website="https://dup.example",
        country="Spain", status="pending", icp_score=70)
    db.add(cand)
    db.commit()
    cand_id = cand.id
    db.close()
    resp = client.post(f"/acquisition/candidates/{cand_id}/approve",
                       follow_redirects=False)
    assert "notice=approve-duplicate" in resp.headers["location"]
    page = client.get(resp.headers["location"])
    assert "已存在于 CRM" in _t(page)


# ---- 2. channel action group ----

def test_channel_actions_on_whatsapp_rail(client):
    db = SessionLocal()
    company, person, opp, _ = _seed(db)
    account = WhatsappAccount(
        name="GNKER", phone_number="8618046650018",
        phone_number_id="123", waba_id="456", status="CONNECTED")
    db.add(account)
    db.flush()
    db.add(WhatsappMessage(
        account_id=account.id, wa_id="4915112345678",
        customer_name="Carlos Rivera",
        direction=MessageDirection.INCOMING, msg_type="text",
        body_text="MOQ for K400?", company_id=company.id,
        person_id=person.id, received_at=datetime.utcnow(),
        is_read=False))
    db.commit()
    account_id, company_id, person_id, opp_id = (
        account.id, company.id, person.id, opp.id)
    db.close()
    page = client.get(f"/whatsapp/{account_id}/4915112345678")
    assert page.status_code == 200
    text = _t(page)
    assert 'class="channel-actions"' in text
    assert f"/opportunities/new?company_id={company_id}" in text
    assert f"person_id={person_id}" in text
    assert "source=WhatsApp" in text
    assert f"/quotes/new?opportunity_id={opp_id}" in text
    assert "related_type=opportunity" in text
    assert "/mail/compose?to=carlos%40example.com" in text
    assert "/whatsapp-qr/jump?phone=" in text
    assert f'href="/people/{person_id}"' in text


def test_channel_actions_unlinked_and_qr(client):
    db = SessionLocal()
    account = WhatsappAccount(
        name="GNKER", phone_number="8618046650018",
        phone_number_id="123", waba_id="456", status="CONNECTED")
    db.add(account)
    db.flush()
    db.add(WhatsappMessage(
        account_id=account.id, wa_id="33612345678",
        customer_name="New Buyer",
        direction=MessageDirection.INCOMING, msg_type="text",
        body_text="Hello", received_at=datetime.utcnow(), is_read=False))
    qr = WhatsappQrAccount(label="小号A", phone="85291234567",
                           enabled=True, risk_confirmed_at="x")
    db.add(qr)
    db.flush()
    db.add(WhatsappQrOutreach(
        account_id=qr.id, peer_phone="4915100000001",
        company_name="Distributor Co", peer_name="Buyer",
        template_key="presenter_intro", variant="A", language="de",
        body_zh="您好", body_sent="Hallo", status="pending",
        number_check="valid", buyer_timezone="Europe/Berlin"))
    db.commit()
    account_id = account.id
    db.close()
    page = client.get(f"/whatsapp/{account_id}/33612345678")
    assert page.status_code == 200
    text = _t(page)
    assert 'class="channel-actions"' in text
    assert "建商机" in text and "建任务" in text
    qr_page = client.get("/whatsapp-qr")
    assert qr_page.status_code == 200
    assert 'class="channel-actions"' in _t(qr_page)


def test_mail_compose_prefill(client):
    db = SessionLocal()
    db.add(MailAccount(name="Sales", provider=MailProvider.IMAP_SMTP,
                       email="sales@gnker.com", can_send=True))
    db.commit()
    db.close()
    page = client.get("/mail/compose?to=buyer@example.com&subject=Hello")
    assert page.status_code == 200
    assert "buyer@example.com" in _t(page)


# ---- 3. contact detail ----

def test_person_detail_page(client):
    db = SessionLocal()
    company, person, opp, product = _seed(db)
    db.add(Quote(opportunity_id=opp.id, quote_number="RL-2026-001",
                 amount=12000, status="sent",
                 valid_until=date.today() + timedelta(days=10)))
    db.add(Sample(opportunity_id=opp.id, product_id=product.id,
                  product_name="K400 presenter", quantity=2))
    db.add(Task(title="问数量确认", related_type="person",
                related_id=person.id))
    db.add(CustomerTag(person_id=person.id, name="高意向"))
    mail = MailAccount(name="Sales", provider=MailProvider.IMAP_SMTP,
                       email="sales@gnker.com", can_send=True)
    db.add(mail)
    db.flush()
    db.add(Message(account_id=mail.id, provider_id="INBOX:1",
                   folder="INBOX", direction=MessageDirection.INCOMING,
                   subject="RFQ K400", sender="carlos@example.com",
                   recipients="sales@gnker.com", body_text="quote",
                   company_id=company.id, person_id=person.id,
                   is_read=True, is_deleted=False,
                   received_at=datetime.utcnow()))
    db.commit()
    person_id, company_id, opp_id = person.id, company.id, opp.id
    db.close()
    listing = client.get("/people")
    assert f'href="/people/{person_id}"' in _t(listing)
    page = client.get(f"/people/{person_id}")
    assert page.status_code == 200
    text = _t(page)
    for needle in ("Carlos Rivera", "Berlin AV GmbH", "Purchasing Manager",
                   "K400 OEM inquiry", "RL-2026-001", "已发送",
                   "K400 presenter", "问数量确认", "高意向",
                   "跨渠道会话时间线", "RFQ K400", "channel-actions",
                   "小号WhatsApp联系", "发邮件"):
        assert needle in text, needle
    assert f'href="/companies/{company_id}"' in text
    assert f'href="/opportunities/{opp_id}"' in text


# ---- 4. opportunity timeline ----

def test_opportunity_timeline_aggregates_and_paginates(client):
    db = SessionLocal()
    company, person, opp, product = _seed(db)
    now = datetime.utcnow()
    db.add(Quote(opportunity_id=opp.id, quote_number="RL-2026-002",
                 amount=9000, status="viewed", view_count=3,
                 sent_at=now - timedelta(hours=3),
                 first_viewed_at=now - timedelta(hours=2),
                 valid_until=date.today() + timedelta(days=5)))
    db.add(Sample(opportunity_id=opp.id, product_id=product.id,
                  product_name="K400 presenter", quantity=1,
                  tracking_number="SF123",
                  shipped_date=date.today()))
    db.add(Task(title="跟进报价", related_type="opportunity",
                related_id=opp.id))
    mail = MailAccount(name="Sales", provider=MailProvider.IMAP_SMTP,
                       email="sales@gnker.com", can_send=True)
    db.add(mail)
    db.flush()
    for i in range(15):
        db.add(Message(account_id=mail.id, provider_id=f"INBOX:{i}",
                       folder="INBOX",
                       direction=MessageDirection.INCOMING,
                       subject=f"Mail {i}", sender="carlos@example.com",
                       recipients="sales@gnker.com", body_text="hi",
                       company_id=company.id, person_id=person.id,
                       is_read=True, is_deleted=False,
                       received_at=now - timedelta(hours=i)))
    wa = WhatsappAccount(name="GNKER", phone_number="8618046650018",
                         phone_number_id="123", waba_id="456",
                         status="CONNECTED")
    db.add(wa)
    db.flush()
    db.add(WhatsappMessage(
        account_id=wa.id, wa_id="4915112345678",
        direction=MessageDirection.INCOMING, msg_type="text",
        body_text="WA hello", company_id=company.id,
        person_id=person.id, received_at=now, is_read=True))
    ms = MessengerAccount(page_id="111", page_name="Gnker")
    db.add(ms)
    db.flush()
    conv = MessengerConversation(account_id=ms.id, psid="p1",
                                 company_id=company.id,
                                 person_id=person.id)
    db.add(conv)
    db.flush()
    db.add(MessengerMessage(conversation_id=conv.id, account_id=ms.id,
                            psid="p1", direction="incoming",
                            body_text="Messenger hello",
                            sent_at=now))
    wc = WebChatConversation(visitor_token="t1",
                             visitor_email="carlos@example.com",
                             company_id=company.id, person_id=person.id)
    db.add(wc)
    db.flush()
    db.add(WebChatMessage(conversation_id=wc.id, sender="visitor",
                          body="Webchat hello"))
    db.commit()
    opp_id = opp.id
    db.close()
    # stage move writes history for the timeline
    resp = client.post(f"/opportunities/{opp_id}/stage",
                       data={"stage": "谈判"}, follow_redirects=False)
    assert resp.status_code == 303
    page = client.get(f"/opportunities/{opp_id}")
    assert page.status_code == 200
    # needles may sit on page 1 or 2 (20/page, newest first)
    text = _t(page) + _t(client.get(f"/opportunities/{opp_id}?tl_page=2"))
    for needle in ("商机时间线", "阶段变更", "报价已发 → 谈判",
                   "RL-2026-002", "报价发送", "报价查看", "样品寄出",
                   "跟进报价", "WA hello", "Messenger hello",
                   "Webchat hello", "共 "):
        assert needle in text, needle
    assert "本页显示 20 条" in _t(page)
    page2 = client.get(f"/opportunities/{opp_id}?tl_page=2")
    assert page2.status_code == 200
    assert "第 2/" in _t(page2)


# ---- 5. quote status ----

def test_quote_status_flow_and_filter(client):
    db = SessionLocal()
    company, person, opp, _ = _seed(db)
    today = date.today()
    quotes = {}
    for number, status, valid, views in [
        ("RL-DRAFT", "draft", today + timedelta(days=5), 0),
        ("RL-SENT", "sent", today + timedelta(days=5), 0),
        ("RL-VIEWED", "sent", today + timedelta(days=5), 2),
        ("RL-EXPIRED", "sent", today - timedelta(days=1), 0),
        ("RL-DRAFT-OLD", "draft", today - timedelta(days=9), 0),
        ("RL-ACC", "accepted", today - timedelta(days=1), 0),
    ]:
        q = Quote(opportunity_id=opp.id, quote_number=number,
                  amount=100, status=status, valid_until=valid,
                  view_count=views)
        db.add(q)
        db.flush()
        quotes[number] = q.id
    db.commit()
    db.close()
    expired = _t(client.get("/quotes?status=expired"))
    assert "RL-EXPIRED" in expired
    assert "RL-DRAFT-OLD" not in expired  # draft never expires
    assert "RL-ACC" not in expired
    viewed = _t(client.get("/quotes?status=viewed"))
    assert "RL-VIEWED" in viewed
    listing = _t(client.get("/quotes"))
    for label in ("草稿", "已发送", "已查看", "已接受", "已过期"):
        assert label in listing
    # invalid transition rejected with explanation
    resp = client.post(f"/quotes/{quotes['RL-DRAFT']}/status",
                       data={"status": "accepted"},
                       follow_redirects=False)
    assert "error=" in resp.headers["location"]
    # valid flow draft -> sent -> accepted
    resp = client.post(f"/quotes/{quotes['RL-DRAFT']}/status",
                       data={"status": "sent"}, follow_redirects=False)
    assert resp.headers["location"] == f"/quotes/{quotes['RL-DRAFT']}"
    resp = client.post(f"/quotes/{quotes['RL-DRAFT']}/status",
                       data={"status": "accepted"},
                       follow_redirects=False)
    assert "error=" not in resp.headers["location"]
    detail = _t(client.get(f"/quotes/{quotes['RL-DRAFT']}"))
    assert "已接受" in detail
    db = SessionLocal()
    q = db.get(Quote, quotes["RL-DRAFT"])
    assert q.status == "accepted" and q.sent_at is not None
    db.close()


def test_quote_view_advances_sent_to_viewed(client):
    db = SessionLocal()
    company, person, opp, _ = _seed(db)
    q = Quote(opportunity_id=opp.id, quote_number="RL-VIEW",
              amount=100, status="sent", view_token="tok-batch4")
    db.add(q)
    db.commit()
    qid = q.id
    db.close()
    assert client.get("/q/tok-batch4").status_code == 200
    db = SessionLocal()
    assert db.get(Quote, qid).status == "viewed"
    db.close()


# ---- 6. sample product_id ----

def test_sample_product_link(client):
    db = SessionLocal()
    company, person, opp, product = _seed(db)
    db.commit()
    opp_id, product_id = opp.id, product.id
    db.close()
    form = _t(client.get(f"/samples/new?opportunity_id={opp_id}"))
    assert 'name="product_id"' in form
    assert "K400 presenter（K400）" in form
    resp = client.post("/samples/new", data={
        "opportunity_id": str(opp_id), "product_id": str(product_id),
        "product_name": "", "quantity": "2",
    }, follow_redirects=False)
    assert resp.status_code == 303
    db = SessionLocal()
    sample = db.query(Sample).order_by(Sample.id.desc()).first()
    assert sample.product_id == product_id
    assert sample.product_name == "K400 presenter"  # filled from product
    sample_id = sample.id
    db.close()
    listing = _t(client.get("/samples"))
    assert f'href="/product-assets/{product_id}"' in listing
    detail = _t(client.get(f"/samples/{sample_id}"))
    assert "关联产品" in detail
    assert f'href="/product-assets/{product_id}"' in detail
    opp_page = _t(client.get(f"/opportunities/{opp_id}"))
    assert f'href="/product-assets/{product_id}"' in opp_page


# ---- 7. fees editing ----

def test_fees_edit_in_page(client):
    db = SessionLocal()
    rate = FeeRate(platform="Amazon", category="", commission_pct=15,
                   version="v1", source="official")
    db.add(rate)
    db.commit()
    rate_id = rate.id
    db.close()
    page = _t(client.get("/settings/fees"))
    assert "直接在数据库改" not in page
    assert f'action="/settings/fees/{rate_id}/edit"' in page
    assert "保存费率" in page
    resp = client.post(f"/settings/fees/{rate_id}/edit", data={
        "platform": "Amazon", "category": "电子",
        "commission_pct": "12.5", "transaction_fee_pct": "1",
        "currency": "USD", "tiers_json": "[]", "version": "v2",
        "source": "official 2026", "is_active": "on",
    }, follow_redirects=False)
    assert resp.headers["location"] == "/settings/fees?notice=saved"
    assert "费率已保存" in _t(client.get(resp.headers["location"]))
    db = SessionLocal()
    rate = db.get(FeeRate, rate_id)
    assert float(rate.commission_pct) == 12.5
    assert rate.category == "电子"
    db.close()
    # validation: out-of-range percent rejected, old value kept
    resp = client.post(f"/settings/fees/{rate_id}/edit", data={
        "platform": "Amazon", "commission_pct": "150",
    }, follow_redirects=False)
    assert "error=" in resp.headers["location"]
    db = SessionLocal()
    assert float(db.get(FeeRate, rate_id).commission_pct) == 12.5
    db.close()


def test_fees_admin_only(client):
    db = SessionLocal()
    sales = User(email="sales@example.com",
                 password_hash=hash_password("x"), display_name="Sales",
                 role=UserRole.SALES, is_active=True)
    db.add(sales)
    db.commit()
    sales_id = sales.id
    db.close()
    client.cookies.set(COOKIE_NAME, make_session_cookie(sales_id))
    assert client.get("/settings/fees").status_code in (401, 403)


# ---- migration head ----

def test_migration_single_head_batch4():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    assert ScriptDirectory.from_config(cfg).get_heads() == ["f4a5b6c7d905"]
