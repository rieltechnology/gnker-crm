"""Functional commercial batch + internal chat + nav restructure."""

import io

from app.database import SessionLocal
from app.models import Company, Opportunity, Person, User, UserRole
from app.models.functional import (
    InternalConversation, InternalMember, InternalMessage, Notification,
    ReplyTemplate, SavedView,
)
from app.services.passwords import hash_password
from app.services.sessions import COOKIE_NAME, make_session_cookie


def _db():
    return SessionLocal()


def _user(db, email, role=UserRole.SALES, name=""):
    u = User(email=email, password_hash=hash_password("pw-123456"),
             display_name=name or email.split("@")[0], role=role, is_active=True)
    db.add(u)
    db.commit()
    db.refresh(u)
    db.expunge(u)
    return u


def _as(client, user):
    client.cookies.set(COOKIE_NAME, make_session_cookie(user.id))
    return client


def test_search_api_covers_chat_and_mail_body(client):
    from app.models import (MailAccount, Message, Product, Task,
                            WebChatConversation, WebChatMessage,
                            WhatsappAccount, WhatsappConversation,
                            WhatsappMessage)
    from app.models.mail import MailProvider
    db = _db()
    acct = MailAccount(name="s", provider=MailProvider.IMAP_SMTP,
                       email="sales@gnker.com")
    db.add(acct)
    db.flush()
    from app.models.mail import MessageDirection
    db.add(Message(account_id=acct.id, direction=MessageDirection.INCOMING, subject="hello",
                   sender="a@b.com", body_text="need K400 quotation please"))
    wa = WhatsappAccount(name="wa", phone_number="8618000000000",
                         phone_number_id="1", waba_id="2")
    db.add(wa)
    db.flush()
    db.add(WhatsappConversation(account_id=wa.id, wa_id="49123"))
    db.add(WhatsappMessage(account_id=wa.id, direction=MessageDirection.INCOMING, wa_id="49123",
                           customer_name="Hans", body_text="K400 price?"))
    conv = WebChatConversation(visitor_token="t1", visitor_email="v@x.com")
    db.add(conv)
    db.flush()
    db.add(WebChatMessage(conversation_id=conv.id, sender="visitor",
                          body="K400 MOQ?"))
    db.add(Product(name="K400 Presenter", sku="K400", spec="laser"))
    db.add(Task(title="Follow K400 lead"))
    db.commit()
    db.close()
    data = client.get("/api/search?q=K400").json()
    keys = {g["key"] for g in data["groups"]}
    assert {"messages", "whatsapp", "web_chat", "products", "tasks"} <= keys
    mail = next(g for g in data["groups"] if g["key"] == "messages")
    assert "quotation" in mail["items"][0]["snippet"]


def test_bulk_tag_assign_delete_undo_and_permissions(client):
    db = _db()
    sales = _user(db, "sales1@x.com")
    c1 = Company(name="Acme")
    c2 = Company(name="Beta")
    db.add_all([c1, c2])
    db.commit()
    ids = [c1.id, c2.id]
    db.close()
    r = client.post("/bulk/companies", data={
        "action": "tag", "ids": ids, "tag": "重点", "next": "/companies"},
        follow_redirects=False)
    assert r.status_code == 303 and "undo=" in r.headers["location"]
    token = r.headers["location"].split("undo=")[1]
    assert client.post(f"/undo/{token}").json()["ok"] is True
    # assign + notify
    r = client.post("/bulk/companies", data={
        "action": "assign", "ids": ids, "owner_user_id": str(sales.id),
        "next": "/companies"}, follow_redirects=False)
    assert r.status_code == 303
    db = _db()
    assert db.get(Company, ids[0]).owner_user_id == sales.id
    assert db.query(Notification).filter(
        Notification.user_id == sales.id).count() >= 1
    db.close()
    # sales cannot export/delete
    _as(client, sales)
    assert client.post("/bulk/companies", data={
        "action": "export", "ids": ids}).status_code == 403
    assert client.post("/bulk/companies", data={
        "action": "delete", "ids": ids}).status_code == 403
    # admin soft-delete hides, undo restores
    db = _db()
    admin = db.query(User).filter(User.email == "admin@example.com").first()
    db.close()
    _as(client, admin)
    r = client.post("/bulk/companies", data={
        "action": "delete", "ids": ids, "next": "/companies"},
        follow_redirects=False)
    token = r.headers["location"].split("undo=")[1]
    assert "Acme" not in client.get("/companies").text
    assert client.post(f"/undo/{token}").json()["ok"] is True
    assert "Acme" in client.get("/companies").text


def test_notifications_saved_views_templates_preferences(client):
    assert client.post("/saved-views", data={
        "page": "companies", "name": "德国客户", "query": "country=Germany"},
        follow_redirects=False).status_code == 303
    items = client.get("/api/saved-views?page=companies").json()["items"]
    assert items and items[0]["name"] == "德国客户"
    client.post("/reply-templates", data={
        "name": "首回", "category": "询盘", "channel": "all",
        "body": "Hello {name}"})
    items = client.get("/api/reply-templates?channel=whatsapp").json()["items"]
    assert any(i["name"] == "首回" for i in items)  # built-ins seeded too
    assert client.get("/reply-templates").status_code == 200
    r = client.post("/api/preferences", json={"theme": "dark", "onboarded": True})
    assert r.json()["theme"] == "dark"
    assert client.get("/api/preferences").json()["onboarded"] is True
    data = client.get("/api/notifications").json()
    assert "unread" in data
    assert client.get("/notifications").status_code == 200


def test_csv_import_wizard_and_export(client):
    csv_text = "公司名,国家\nGamma GmbH,Germany\nGamma GmbH,Germany\n,France\n"
    r = client.post("/import/preview", data={"entity": "companies"},
                    files={"file": ("x.csv", io.BytesIO(csv_text.encode()),
                                    "text/csv")})
    assert r.status_code == 200 and "字段映射" in r.text
    r = client.post("/import/execute", data={
        "entity": "companies", "raw": csv_text,
        "map_name": "0", "map_country": "1"})
    assert "成功导入 <strong>1</strong>" in r.text
    assert "跳过 <strong>2</strong>" in r.text
    r = client.get("/export/companies.csv?cols=name,country")
    assert r.status_code == 200 and "Gamma GmbH" in r.text


def test_company_merge_and_360(client):
    db = _db()
    target = Company(name="Target Co")
    source = Company(name="Target Co dup", country="Germany")
    db.add_all([target, source])
    db.flush()
    db.add(Person(company_id=source.id, name="Hans", email="h@x.com"))
    db.add(Opportunity(company_id=source.id, title="Deal"))
    db.commit()
    tid, sid = target.id, source.id
    db.close()
    page = client.get(f"/companies/{tid}")
    assert page.status_code == 200 and "标签与任务" in page.text
    r = client.post(f"/companies/{tid}/merge", data={"source_id": sid},
                    follow_redirects=False)
    assert r.status_code == 303
    db = _db()
    gone = (db.query(Company).execution_options(skip_soft_delete_filter=True)
            .filter(Company.id == sid).first())
    assert gone is not None and gone.deleted_at is not None
    assert db.query(Person).filter(Person.company_id == tid).count() == 1
    assert db.get(Company, tid).country == "Germany"
    db.close()


def test_internal_chat_dm_group_mention_card_attachment(client):
    db = _db()
    alice = _user(db, "alice@x.com", name="Alice")
    bob = _user(db, "bob@x.com", name="Bob")
    company = Company(name="CardCo")
    db.add(company)
    db.commit()
    cid = company.id
    db.close()
    _as(client, alice)
    r = client.post("/internal-chat/dm", data={"peer_id": bob.id},
                    follow_redirects=False)
    conv_id = int(r.headers["location"].split("conv=")[1])
    # send with @mention + attachment
    r = client.post(f"/internal-chat/{conv_id}/send",
                    data={"body": "@Bob 看一下这个客户"},
                    files={"file": ("note.txt", io.BytesIO(b"hello"),
                                    "text/plain")},
                    follow_redirects=False)
    assert r.status_code == 303
    # forward company card
    r = client.post("/internal-chat/forward", data={
        "conv_id": conv_id, "card_kind": "company", "card_id": cid,
        "note": "新询盘"}, follow_redirects=False)
    assert r.status_code == 303
    db = _db()
    msgs = db.query(InternalMessage).filter(
        InternalMessage.conversation_id == conv_id).all()
    assert len(msgs) == 2
    assert msgs[0].attachment_name == "note.txt"
    assert "CardCo" in msgs[1].card_json
    assert db.query(Notification).filter(
        Notification.user_id == bob.id,
        Notification.kind == "mention").count() == 1
    msg_id = msgs[0].id
    db.close()
    # bob unread + attachment access; outsider blocked
    _as(client, bob)
    assert client.get("/api/internal-chat/unread").json()["unread"] == 2
    page = client.get(f"/internal-chat?conv={conv_id}")
    assert "CardCo" in page.text and "note.txt" in page.text
    assert client.get(f"/internal-chat/attachment/{msg_id}").status_code == 200
    assert client.get("/api/internal-chat/unread").json()["unread"] == 0
    db = _db()
    eve = _user(db, "eve@x.com", name="Eve")
    db.close()
    _as(client, eve)
    assert client.get(f"/internal-chat/attachment/{msg_id}").status_code == 403
    assert client.post(f"/internal-chat/{conv_id}/send",
                       data={"body": "hi"}).status_code == 403
    # group
    _as(client, alice)
    r = client.post("/internal-chat/group", data={
        "title": "销售组", "member_ids": [str(bob.id), str(eve.id)]},
        follow_redirects=False)
    assert r.status_code == 303
    assert "销售组" in client.get("/internal-chat").text


def test_nav_touch_group_on_top_and_pages(client):
    html = client.get("/today").text
    assert html.index("触达 · 客户消息") < html.index("① 获客")
    sidebar = html[html.index('class="sidebar"'):]
    assert sidebar.index('href="/whatsapp"') < sidebar.index('href="/acquisition"')
    assert "/internal-chat" in html and "内部聊天" in html
    assert 'id="notif-bell"' in html
    for path in ["/sla", "/activity", "/api-docs", "/reports",
                 "/settings/backup-status", "/import", "/internal-chat"]:
        assert client.get(path).status_code == 200, path
    assert "员工工作量" in client.get("/reports").text
    assert "漏斗图" in client.get("/reports").text


def test_swipe_and_mail_undo(client):
    from app.models import MailAccount, Message
    from app.models.mail import MailProvider
    db = _db()
    acct = MailAccount(name="s", provider=MailProvider.IMAP_SMTP,
                       email="sales2@gnker.com")
    db.add(acct)
    db.flush()
    from app.models.mail import MessageDirection
    msg = Message(account_id=acct.id, direction=MessageDirection.INCOMING, subject="hi", sender="a@b.com",
                  is_read=False)
    db.add(msg)
    db.commit()
    mid, aid = msg.id, acct.id
    db.close()
    assert client.post(f"/swipe/mail/{mid}/read").json()["ok"] is True
    db = _db()
    assert db.get(Message, mid).is_read is True
    db.get(Message, mid).is_read = False
    db.commit()
    db.close()
    r = client.post(f"/mail/accounts/{aid}/read-all", data={"folder": ""},
                    follow_redirects=False)
    assert "undo=" in r.headers["location"]
    token = r.headers["location"].split("undo=")[1]
    assert client.post(f"/undo/{token}").json()["ok"] is True
    db = _db()
    assert db.get(Message, mid).is_read is False
    db.close()


def test_sourcing_center_merge_and_redirects(client):
    for tab in ("list", "plugin", "ai", "export"):
        r = client.get(f"/sourcing-center?tab={tab}")
        assert r.status_code == 200, tab
    assert "下载采集插件" in client.get("/sourcing-center?tab=plugin").text
    assert "批量生成上架文件" in client.get("/sourcing-center?tab=export").text
    for old, tab in [("/sourcing", "list"), ("/export", "export"),
                     ("/plugins", "plugin")]:
        r = client.get(old, follow_redirects=False)
        assert r.status_code == 303
        assert f"tab={tab}" in r.headers["location"]
    html = client.get("/today").text
    assert html.count("货源中心") >= 1
    assert ">货源采集</a>" not in html
    assert ">平台导出</a>" not in html
    assert ">采集插件</a>" not in html
