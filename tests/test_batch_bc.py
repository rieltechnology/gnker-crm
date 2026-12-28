"""Batch B/C + web-chat source country (2026-12-22 night).

No real sends: AI complete is monkeypatched, broadcast pricing is
pure computation, automation switches stay default OFF.
"""

import json
from datetime import datetime, timedelta

from app.database import SessionLocal
from app.models import Company, Opportunity, Person, Product
from app.models.engagement import AiDraftLog, Segment
from app.models.opportunity import OpportunityStage
from app.models.web_chat import WebChatConversation
from app.services import ai_chain, ai_draft_guard, geo_country, opt_out
from app.services import segments as segments_service
from app.services.insights_today import today_insight
from app.services.whatsapp_broadcast import price_recipients


def _company(db, name="Berlin AV GmbH", country="Germany", source="网站询盘"):
    company = Company(name=name, country=country, source=source)
    db.add(company)
    db.commit()
    db.refresh(company)
    return company


def _person(db, company, phone="+4915112345678", email="c@example.com"):
    person = Person(company_id=company.id, name="Carlos", email=email,
                    phone=phone)
    db.add(person)
    db.commit()
    db.refresh(person)
    return person


# ---- Web-chat source country ----

def test_geo_country_header_and_unknown():
    assert geo_country.visitor_country({"cf-ipcountry": "DE"}) == (
        "DE", "Germany")
    assert geo_country.visitor_country({"cf-ipcountry": "XX"}) == ("", "")
    assert geo_country.visitor_country({}) == ("", "")
    assert geo_country.country_timezone("DE") == "Europe/Berlin"


def test_webchat_session_stores_country(client):
    r = client.post(
        "/api/web-chat/conversations",
        json={"page": "https://www.gnker.com/k400", "language": "de"},
        headers={"cf-ipcountry": "DE", "origin": "https://www.gnker.com"},
    )
    assert r.status_code == 200
    db = SessionLocal()
    conv = db.query(WebChatConversation).first()
    assert conv.visitor_country_code == "DE"
    assert conv.visitor_country == "Germany"
    db.close()
    page = client.get(f"/web-chat/{conv.id}")
    assert "来源国家" in page.text and "Germany" in page.text
    listing = client.get("/web-chat")
    assert "Germany" in listing.text


def test_webchat_unknown_country_shows_placeholder(client):
    r = client.post("/api/web-chat/conversations", json={},
                    headers={"origin": "https://www.gnker.com"})
    assert r.status_code == 200
    db = SessionLocal()
    conv = db.query(WebChatConversation).first()
    assert conv.visitor_country == ""
    db.close()
    page = client.get(f"/web-chat/{conv.id}")
    assert "来源国家" in page.text and "暂无" in page.text


# ---- Batch B: blocklist + sources + decision log ----

def test_blocklist_categories_and_money():
    db = SessionLocal()
    hits = ai_draft_guard.check_blocklist(
        db, "We can offer a discount, unit price is $12.50, CE certified.")
    categories = {h["category"] for h in hits}
    assert {"price", "discount", "certification"} <= categories
    assert ai_draft_guard.check_blocklist(
        db, "Thanks, the K400 works over USB.") == []
    db.close()


def test_prepare_draft_blocked_and_logged():
    db = SessionLocal()
    db.add(Product(name="K400 Presentation Remote", sku="K400", category="Remote",
                   spec="USB receiver wireless presenter"))
    db.commit()
    result = ai_draft_guard.prepare_draft(
        db, channel="whatsapp", conversation_ref="49151", user_id=None,
        customer_text="Does the K400 presentation remote use a USB receiver?",
        draft_fn=lambda sources: "Yes, and the price is $12.50 each.",
    )
    assert result["blocked"] is True
    assert result["sources"]
    assert result["confidence"] > 0
    log = db.get(AiDraftLog, result["log_id"])
    assert log.blocked is True and log.outcome == "pending"
    assert ai_draft_guard.record_outcome(db, log.id, "edited") is True
    db.refresh(log)
    assert log.outcome == "edited"
    db.close()


def test_prepare_draft_insufficient_no_draft():
    db = SessionLocal()
    called = []
    result = ai_draft_guard.prepare_draft(
        db, channel="webchat", conversation_ref="1", user_id=None,
        customer_text="What is the quantum flux capacitance of zebra stripes?",
        draft_fn=lambda sources: called.append(1) or "draft",
    )
    assert result["insufficient"] is True
    assert result["draft"] == ""
    assert "资料不足" in result["message"]
    assert called == []
    db.close()


def test_draft_endpoint_guarded(client, monkeypatch):
    monkeypatch.setattr(
        ai_chain, "complete",
        lambda messages, max_tokens=800, temperature=0.7, db=None:
        "The K400 uses a USB receiver.",
    )
    from app.config import settings
    monkeypatch.setattr(settings, "agnes_api_key", "test-key")
    db = SessionLocal()
    db.add(Product(name="K400 Presentation Remote", sku="K400", category="Remote",
                   spec="USB receiver wireless presenter"))
    conv = WebChatConversation(visitor_token="tok-bc-1")
    db.add(conv)
    db.commit()
    from app.models.web_chat import WebChatMessage
    db.add(WebChatMessage(
        conversation_id=conv.id, sender="visitor",
        body="Does the K400 presentation remote use a USB receiver?"))
    db.commit()
    conv_id = conv.id
    db.close()
    r = client.post("/api/ai/webchat-reply",
                    json={"conversation_id": conv_id})
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True and data["draft"]
    assert data["sources"] and data["log_id"]
    r2 = client.post(f"/api/ai/draft-log/{data['log_id']}/outcome",
                     json={"outcome": "sent"})
    assert r2.json()["ok"] is True


def test_ai_draft_settings_admin_only(client):
    page = client.get("/settings/ai-draft")
    assert page.status_code == 200
    assert "拦截清单" in page.text
    r = client.post("/settings/ai-draft", data={
        "blocklist_price": "price, 报价", "threshold": "0.10"})
    assert r.status_code in (200, 303)
    db = SessionLocal()
    assert ai_draft_guard.similarity_threshold(db) == 0.10
    db.close()


# ---- Batch C: opt-out ----

def test_stop_keyword_and_broadcast_precheck():
    assert opt_out.is_stop_keyword("STOP")
    assert opt_out.is_stop_keyword("unsubscribe.")
    assert opt_out.is_stop_keyword("退订")
    assert not opt_out.is_stop_keyword("Please stop by our booth")
    db = SessionLocal()
    company = _company(db)
    person = _person(db, company)
    priced = price_recipients(db, "UTILITY", ["4915112345678"])
    assert priced[0]["skip_reason"] == ""
    opt_out.apply_opt_out(db, "whatsapp", person=person, company=company)
    priced = price_recipients(db, "UTILITY", ["4915112345678"])
    assert "opt-out" in priced[0]["skip_reason"]
    db.close()


def test_whatsapp_stop_ingest_opts_out():
    from app.models import WhatsappAccount
    from app.services.whatsapp_sync import _ingest_message

    db = SessionLocal()
    company = _company(db)
    person = _person(db, company)
    account = WhatsappAccount(name="GNKER", phone_number="8618046650018",
                              phone_number_id="1", waba_id="2")
    db.add(account)
    db.commit()
    db.refresh(account)
    outcome = _ingest_message(db, account, {"contacts": []}, {
        "id": "wamid.stop1", "from": "4915112345678", "type": "text",
        "text": {"body": "STOP"}, "timestamp": "1766400000",
    })
    assert outcome == "stored"
    db.refresh(person)
    assert person.whatsapp_opt_out is True
    db.close()


# ---- Batch C: segments ----

def test_segment_resolve_and_wa_ids():
    db = SessionLocal()
    de = _company(db)
    _person(db, de)
    fr = _company(db, name="Paris AV", country="France")
    _person(db, fr, phone="+33612345678", email="p@example.com")
    db.add(Opportunity(company_id=de.id, title="K400 OEM",
                       stage=OpportunityStage.QUOTE_SENT))
    db.commit()
    companies = segments_service.resolve_companies(
        db, {"country": "Germany", "stage": "报价已发"})
    assert [c.id for c in companies] == [de.id]
    segment = Segment(
        name="德国报价中",
        filters_json=json.dumps({"country": "Germany"}))
    db.add(segment)
    db.commit()
    assert segments_service.segment_wa_ids(db, segment) == ["4915112345678"]
    db.close()


def test_segment_pages_and_company_filter(client):
    db = SessionLocal()
    de = _company(db)
    _company(db, name="Paris AV", country="France")
    segment = Segment(
        name="德国客户",
        filters_json=json.dumps({"country": "Germany"}))
    db.add(segment)
    db.commit()
    segment_id = segment.id
    db.close()
    page = client.get("/segments")
    assert page.status_code == 200 and "德国客户" in page.text
    listing = client.get(f"/companies?segment={segment_id}")
    assert "Berlin AV GmbH" in listing.text
    assert "Paris AV" not in listing.text


# ---- Batch C: insight ----

def test_today_insight_funnel_source_stale(client):
    db = SessionLocal()
    company = _company(db)
    old = datetime.utcnow() - timedelta(days=20)
    db.add_all([
        Opportunity(company_id=company.id, title="A",
                    stage=OpportunityStage.INQUIRY, source="网站询盘",
                    updated_at=old),
        Opportunity(company_id=company.id, title="B",
                    stage=OpportunityStage.WON, source="WhatsApp"),
    ])
    db.commit()
    insight = today_insight(db)
    funnel = {s["label"]: s["count"] for s in insight["funnel"]}
    assert funnel["询盘"] == 1 and funnel["成交"] == 1
    sources = {s["label"]: s["count"] for s in insight["source_mix"]}
    assert sources["网站"] == 1 and sources["WhatsApp"] == 1
    assert insight["stale_count"] == 1
    db.close()
    page = client.get("/today")
    assert "经营洞察" in page.text and "商机来源结构" in page.text  # batch2 dedup
