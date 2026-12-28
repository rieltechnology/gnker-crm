"""Workbench redesign batch2 (2026-12-28): /today single home,
today dedup/reorder, four-channel queue preservation + data strip
+ prev/next, profile-rail prefill for opp/quote/task creation."""

import html
import json
from datetime import datetime, timedelta
from pathlib import Path

from app.database import SessionLocal
from app.models import (
    Company,
    MailAccount,
    MailProvider,
    Message,
    MessageDirection,
    Opportunity,
    Person,
    WhatsappAccount,
    WhatsappMessage,
)
from app.models.messenger import (
    MessengerAccount,
    MessengerConversation,
    MessengerMessage,
)
from app.models.opportunity import OpportunityStage
from app.models.web_chat import WebChatConversation, WebChatMessage
from app.services.crypto import encrypt_str

ROOT = Path(__file__).resolve().parents[1]


def _t(resp):
    """Response text with &amp; unescaped for href assertions."""
    return html.unescape(resp.text)


def _company_person_opp(db):
    company = Company(name="Berlin AV GmbH", country="Germany",
                      type="distributor")
    db.add(company)
    db.flush()
    person = Person(company_id=company.id, name="Carlos Rivera",
                    email="carlos@example.com", phone="+4915112345678")
    db.add(person)
    db.flush()
    opp = Opportunity(company_id=company.id, person_id=person.id,
                      title="K400 OEM 500pcs",
                      stage=OpportunityStage.QUOTE_SENT, source="WhatsApp")
    db.add(opp)
    db.flush()
    return company, person, opp


# ---- 1. /today is the single home; /dashboard = 流水线分析 ----

def test_root_and_login_land_on_today(client):
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code in (302, 303, 307)
    assert resp.headers["location"] == "/today"
    login = client.get("/login")
    assert 'value="/today"' in login.text
    manifest = json.loads(
        (ROOT / "app/static/manifest.webmanifest").read_text())
    assert manifest["start_url"] == "/today"


def test_dashboard_demoted_to_pipeline_analysis(client):
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    assert "流水线分析" in resp.text
    assert "流水线总览" not in resp.text
    # Nav: dashboard sits in the 系统/数据 area, not the top 流水线 group.
    nav = resp.text
    assert (nav.index('href="/settings" data-module="settings"')
            < nav.index('href="/dashboard" data-module="data"'))
    assert (nav.index('href="/dashboard" data-module="data"')
            < nav.index('href="/reports" data-module="data"'))


# ---- 2. Today page: one data strip, pending-first order ----

def test_today_dedup_and_order(client):
    page = client.get("/today")
    assert page.status_code == 200
    text = _t(page)
    for label in ("逾期任务", "今日到期任务", "待审核报价申请",
                  "WhatsApp 待回复", "高意向待回复", "询盘 SLA 超时",
                  "7 天内到期报价", "样品待问反馈"):
        assert text.count(f">{label}<") == 1, label
    # Duplicated metric blocks from before batch2 are gone.
    assert "来源构成" not in text
    assert "停滞商机明细" not in text
    assert text.count("首次响应中位") == 1
    # Order: strip -> SLA/high-intent -> todo/stale -> charts -> WA/insight
    order = [text.index(s) for s in (
        "today-strip", "询盘 SLA 与高意向", "待办与协作", "停滞商机",
        "一键生成跟进任务", "即将到期报价", "新增商机趋势",
        "商机来源结构", "商机漏斗", "<h2>WhatsApp</h2>", "<h2>经营洞察</h2>")]
    assert order == sorted(order)
    # Strip chips link into the real queues.
    assert 'href="/whatsapp?status=pending"' in text
    assert 'href="/web-chat?high=1&status=pending"' in text
    assert 'href="/quote-requests"' in text


# ---- 3. Queue preservation ----

def _seed_whatsapp(db, n=3):
    account = WhatsappAccount(
        name="GNKER 销售", phone_number="8618046650018",
        phone_number_id="123456789012345", waba_id="987654321098765",
        display_name="GNKER", name_status="APPROVED",
        status="CONNECTED")
    db.add(account)
    db.flush()
    account.credentials_encrypted = encrypt_str(
        json.dumps({"access_token": "test-token"}))
    company, person, opp = _company_person_opp(db)
    now = datetime.utcnow()
    for i in range(n):
        db.add(WhatsappMessage(
            account_id=account.id, wa_id=f"49151000000{i:02d}",
            customer_name=f"Carlos {i}",
            direction=MessageDirection.INCOMING, msg_type="text",
            body_text=f"MOQ question {i}",
            company_id=company.id if i == 0 else None,
            person_id=person.id if i == 0 else None,
            received_at=now - timedelta(hours=i + 1),
            is_read=(i == 2)))
    db.commit()
    return account.id, company.id, person.id, opp.id


def test_whatsapp_queue_preserved(client):
    db = SessionLocal()
    account_id, company_id, person_id, opp_id = _seed_whatsapp(db)
    db.close()
    # Row links carry filter + search + page.
    page = client.get("/whatsapp?status=pending&q=Carlos&page=1")
    assert page.status_code == 200
    assert "queue-strip" in _t(page)
    assert "未读会话" in _t(page) and "超时4h+" in _t(page)
    assert (f'href="/whatsapp/{account_id}/4915100000000'
            '?status=pending&q=Carlos&page=1"') in _t(page)
    # Detail keeps queue in forms + prev/next + rail prefill.
    detail = client.get(
        f"/whatsapp/{account_id}/4915100000001"
        "?status=pending&q=Carlos&page=1")
    assert detail.status_code == 200
    assert "上一会话" in _t(detail) and "下一会话" in _t(detail)
    assert "status=pending&q=Carlos&page=1" in _t(detail)
    # Management POST redirects back with the queue intact.
    resp = client.post(
        f"/whatsapp/{account_id}/4915100000001/note"
        "?status=pending&q=Carlos&page=1",
        data={"internal_note": "等数量确认"}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == (
        f"/whatsapp/{account_id}/4915100000001"
        "?status=pending&q=Carlos&page=1")
    # Unread chip filters to unread conversations only.
    unread = client.get("/whatsapp?unread=1")
    assert "Carlos Rivera" in _t(unread) and "Carlos 2" not in _t(unread)


def test_messenger_queue_preserved(client):
    db = SessionLocal()
    account = MessengerAccount(page_id="111", page_name="Gnker")
    db.add(account)
    db.flush()
    now = datetime.utcnow()
    for i in range(2):
        conv = MessengerConversation(
            account_id=account.id, psid=f"psid{i}",
            customer_name=f"Emma {i}", status="pending",
            unread_count=1 if i == 0 else 0,
            last_inbound_at=now - timedelta(hours=i + 1))
        db.add(conv)
        db.flush()
        db.add(MessengerMessage(
            account_id=account.id, conversation_id=conv.id,
            mid=f"mid.{i}", direction="incoming", psid=f"psid{i}",
            body_text=f"hello {i}", sent_at=now - timedelta(hours=i + 1)))
    db.commit()
    account_id = account.id
    db.close()
    page = client.get("/messenger?status=pending&q=Emma&page=1")
    assert page.status_code == 200
    assert "queue-strip" in _t(page)
    assert (f'href="/messenger/{account_id}/psid0'
            '?status=pending&q=Emma&page=1"') in _t(page)
    resp = client.post(
        f"/messenger/{account_id}/psid0/status?status=pending&q=Emma&page=1",
        data={"status": "following"}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].endswith(
        "?status=pending&q=Emma&page=1")
    unread = client.get("/messenger?unread=1")
    assert "Emma 0" in _t(unread) and "Emma 1" not in _t(unread)


def test_webchat_queue_preserved_and_high_filter(client):
    db = SessionLocal()
    now = datetime.utcnow()
    ids = []
    for i in range(3):
        conv = WebChatConversation(
            visitor_token=f"tok{i}", visitor_email=f"v{i}@example.com",
            status="open", mgmt_status="pending",
            high_intent=(i == 0),
            last_message_at=now - timedelta(hours=i + 1),
            last_visitor_at=now - timedelta(hours=i + 1))
        db.add(conv)
        db.flush()
        db.add(WebChatMessage(conversation_id=conv.id, sender="visitor",
                              body=f"MOQ {i}", is_read=(i == 2)))
        ids.append(conv.id)
    db.commit()
    db.close()
    page = client.get("/web-chat?high=1&status=pending")
    assert page.status_code == 200
    assert "queue-strip" in _t(page) and "高意向待回复" in _t(page)
    assert f'href="/web-chat/{ids[0]}?status=pending&high=1"' in _t(page)
    assert f'href="/web-chat/{ids[1]}' not in _t(page)
    resp = client.post(
        f"/web-chat/{ids[0]}/note?status=pending&high=1&page=1",
        data={"internal_note": "高意向"}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == (
        f"/web-chat/{ids[0]}?status=pending&high=1&page=1")
    unread = client.get("/web-chat?unread=1")
    assert f"/web-chat/{ids[0]}" in _t(unread)
    assert f'href="/web-chat/{ids[2]}' not in _t(unread)


def test_mail_queue_preserved_page2(client):
    db = SessionLocal()
    account = MailAccount(name="Sales", provider=MailProvider.IMAP_SMTP,
                          email="sales@gnker.com", can_send=True)
    db.add(account)
    db.flush()
    company, person, opp = _company_person_opp(db)
    now = datetime.utcnow()
    ids = []
    for i in range(25):
        msg = Message(
            account_id=account.id, provider_id=f"INBOX:{i}",
            folder="INBOX", direction=MessageDirection.INCOMING,
            subject=f"RFQ {i:02d}", sender=f"buyer{i}@example.com",
            recipients="sales@gnker.com", body_text="quote please",
            company_id=company.id, person_id=person.id,
            is_read=(i % 2 == 0), is_deleted=False,
            received_at=now - timedelta(hours=i))
        db.add(msg)
        db.flush()
        ids.append(msg.id)
    db.commit()
    account_id = account.id
    db.close()
    # Page 2 rows keep page=2 (the old bug bounced back to page 1).
    page = client.get(f"/mail?account_id={account_id}&folder=INBOX&page=2")
    assert page.status_code == 200
    assert "queue-strip" in _t(page) and "收件箱未读" in _t(page)
    assert f'href="/mail/{ids[20]}?account_id={account_id}&folder=INBOX&page=2"' in _t(page)
    # Detail: prev/next inside queue + forms carry queue.
    detail = client.get(
        f"/mail/{ids[21]}?account_id={account_id}&folder=INBOX&page=2")
    assert "上一封" in _t(detail) and "下一封" in _t(detail)
    assert f"page=2" in _t(detail)
    # Mark-read POST redirects back with queue.
    resp = client.post(
        f"/mail/{ids[21]}/read?account_id={account_id}&folder=INBOX&page=2",
        data={"read": "0"}, follow_redirects=False)
    assert resp.headers["location"].endswith(
        f"?account_id={account_id}&folder=INBOX&page=2")
    # Unread filter.
    unread = client.get(f"/mail?account_id={account_id}&unread=1")
    assert "RFQ 01" in _t(unread) and "RFQ 00" not in _t(unread)
    # Inline-reply send error bounces back with queue intact.
    resp = client.post(
        f"/mail/send?account_id={account_id}&folder=INBOX&page=2",
        data={"account_id": account_id, "to": ",", "subject": " ",
              "body": "hi", "reply_to": str(ids[0])},
        follow_redirects=False)
    assert resp.status_code == 303
    assert f"page=2" in resp.headers["location"]


# ---- 4. Profile-rail prefill ----

def test_rail_prefill_links_and_forms(client):
    db = SessionLocal()
    account_id, company_id, person_id, opp_id = _seed_whatsapp(db, n=1)
    db.close()
    detail = client.get(f"/whatsapp/{account_id}/4915100000000")
    assert detail.status_code == 200
    assert (f"/opportunities/new?company_id={company_id}"
            f"&person_id={person_id}&source=WhatsApp") in _t(detail)
    assert f"/quotes/new?opportunity_id={opp_id}" in _t(detail)
    assert (f"/tasks/new?related_type=opportunity"
            f"&related_id={opp_id}") in _t(detail)
    # Opportunity form preselects company/person/source/title.
    form = client.get(
        f"/opportunities/new?company_id={company_id}"
        f"&person_id={person_id}&source=WhatsApp&title=Berlin+AV+GmbH+询盘")
    assert f'<option value="{company_id}" selected>' in _t(form)
    assert f'<option value="{person_id}" selected>' in _t(form)
    assert '<option value="WhatsApp" selected>' in _t(form)
    assert 'value="Berlin AV GmbH 询盘"' in _t(form)
    # Quote form from company context preselects the open deal.
    qform = client.get(f"/quotes/new?company_id={company_id}")
    assert f'<option value="{opp_id}" selected>' in _t(qform)
    assert "已带入客户上下文" in _t(qform)
    # Task form prefills relation + title.
    tform = client.get(
        f"/tasks/new?related_type=opportunity&related_id={opp_id}"
        "&title=跟进+Berlin+AV+GmbH")
    assert 'value="跟进 Berlin AV GmbH"' in _t(tform)
    assert f'<option value="{opp_id}" data-type="opportunity" selected>' in _t(tform)


def test_queue_helper_allowlist_and_encoding():
    from starlette.requests import Request

    from app.routers.common import with_queue

    scope = {"type": "http", "query_string":
             b"status=pending&q=a%26b&page=0&evil=1&per_page=999"}
    req = Request(scope)
    url = with_queue("/whatsapp/1/2", req,
                     ("status", "q", "page", "per_page"))
    assert url == "/whatsapp/1/2?status=pending&q=a%26b&page=1&per_page=100"
