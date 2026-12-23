"""Commercial audit A: mail XSS, admin gates, conversation
ownership, latest-100, send-error surfacing, internal chat,
notification throttle, search visibility, today page."""

from datetime import date, datetime, timedelta

from fastapi.testclient import TestClient

from app.database import SessionLocal
from app.main import app
from app.models import (
    Company,
    MailAccount,
    MailProvider,
    Message,
    MessageDirection,
    MessengerAccount,
    MessengerConversation,
    MessengerMessage,
    Opportunity,
    Person,
    Quote,
    Sample,
    Task,
    User,
    UserRole,
    WhatsappAccount,
    WhatsappConversation,
    WhatsappMessage,
)
from app.models.task import TaskStatus
from app.services import functional as functional_service
from app.services.mail_parse import parse_mime, sanitize_html
from app.services.passwords import hash_password
from app.services.sessions import COOKIE_NAME, make_session_cookie


def _user(email, role):
    db = SessionLocal()
    u = User(email=email, password_hash=hash_password("password-123"),
             display_name=email.split("@")[0], role=role, is_active=True)
    db.add(u)
    db.commit()
    db.refresh(u)
    db.close()
    return u


def _client(user):
    c = TestClient(app, raise_server_exceptions=False)
    c.cookies.set(COOKIE_NAME, make_session_cookie(user.id))
    return c


# --------------------------------------------------------------- XSS

def test_sanitize_html_whitelist():
    dirty = (
        '<p onclick="evil()">hi<script>alert(1)</script>'
        '<style>body{}</style><iframe src="https://x"></iframe>'
        '<a href="javascript:alert(1)">bad</a>'
        '<a href="https://example.com" title="ok">good</a>'
        '<img src="x" onerror="alert(2)">'
        '<img src="data:image/png;base64,iVBORw0KGgo=">'
        '<div style="color:red" onmouseover="x()">text</div></p>'
    )
    clean = sanitize_html(dirty)
    assert "alert" not in clean
    assert "script" not in clean and "iframe" not in clean
    assert "onclick" not in clean and "onerror" not in clean
    assert "onmouseover" not in clean and "style=" not in clean
    assert "javascript:" not in clean
    assert 'href="https://example.com"' in clean
    assert "hi" in clean and "text" in clean and "good" in clean
    assert "data:image/png" in clean
    # obfuscated scheme
    assert "javascript" not in sanitize_html(
        '<a href=" java\tscript:alert(1)">x</a>').lower()


def test_parse_mime_sanitizes_body_html():
    raw = (
        b"From: a@example.com\r\nTo: b@example.com\r\n"
        b"Subject: hi\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        b"<p>hello</p><script>alert(3)</script>"
    )
    parsed = parse_mime(raw)
    assert "alert" not in parsed["body_html"]
    assert "hello" in parsed["body_html"]


def test_mail_detail_renders_sanitized_legacy_html(client):
    db = SessionLocal()
    account = MailAccount(name="Sales", provider=MailProvider.IMAP_SMTP,
                          email="sales@gnker.com", can_send=True)
    db.add(account)
    db.flush()
    msg = Message(
        account_id=account.id, direction=MessageDirection.INCOMING,
        subject="quote", sender="buyer@example.com",
        recipients="sales@gnker.com", body_text="hello",
        body_html='<p>hello</p><script>alert(9)</script>'
                  '<img src=x onerror="alert(8)">',
        folder="INBOX", is_read=True,
    )
    db.add(msg)
    db.commit()
    msg_id = msg.id
    db.close()
    resp = client.get(f"/mail/{msg_id}")
    assert resp.status_code == 200
    assert "hello" in resp.text
    assert "alert(9)" not in resp.text and "onerror" not in resp.text


# ---------------------------------------------------------- admin gates

def test_admin_gates_manager_forbidden(client):
    mgr = _user("mgr-audit@example.com", UserRole.MANAGER)
    c = _client(mgr)
    imap_form = {
        "name": "x", "email": "x@example.com", "imap_host": "imap.example.com",
        "imap_port": "993", "smtp_host": "smtp.example.com",
        "smtp_port": "465", "password": "pw",
    }
    wa_form = {
        "name": "x", "phone_number": "8613800000000",
        "phone_number_id": "123", "waba_id": "456",
        "access_token_value": "tok",
    }
    cases = [
        ("post", "/mail/tracking-toggle", {}),
        ("get", "/mail/accounts/gmail/connect", {}),
        ("post", "/mail/accounts/imap", {"data": imap_form}),
        ("post", "/mail/accounts/1/delete", {}),
        ("post", "/whatsapp/accounts", {"data": wa_form}),
        ("post", "/whatsapp/accounts/1/delete", {}),
        ("post", "/whatsapp/accounts/1/display-name",
         {"data": {"new_display_name": "GNKER"}}),
        ("post", "/whatsapp/accounts/1/re-register", {"data": {"pin": "123456"}}),
        ("post", "/whatsapp/templates",
         {"data": {"account_id": "1", "name": "t", "body": "hi"}}),
        ("post", "/whatsapp/templates/1/delete", {}),
        ("post", "/web-chat/presets", {"data": {"welcome": "hi"}}),
    ]
    for method, url, kwargs in cases:
        resp = getattr(c, method)(url, follow_redirects=False, **kwargs)
        assert resp.status_code == 403, (method, url, resp.status_code)
    # admin still can (tracking toggle flips and redirects)
    resp = client.post("/mail/tracking-toggle", follow_redirects=False)
    assert resp.status_code == 303


def test_imap_port_validation_no_500(client):
    form = {
        "name": "x", "email": "port@example.com",
        "imap_host": "imap.example.com", "imap_port": "abc",
        "smtp_host": "smtp.example.com", "smtp_port": "99999",
        "password": "pw",
    }
    resp = client.post("/mail/accounts/imap", data=form,
                       follow_redirects=False)
    assert resp.status_code == 400
    assert "端口" in resp.text
    db = SessionLocal()
    assert db.query(MailAccount).filter_by(email="port@example.com").count() == 0
    db.close()


# ------------------------------------------- conversation ownership

def _seed_wa(assigned_id, body="SECRET-PREVIEW", count=1):
    db = SessionLocal()
    account = WhatsappAccount(name="GNKER", phone_number="8618046650018",
                              phone_number_id="pn1", waba_id="waba1")
    db.add(account)
    db.flush()
    wa_id = "8613900000000"
    db.add(WhatsappConversation(account_id=account.id, wa_id=wa_id,
                                assigned_user_id=assigned_id,
                                status="pending",
                                last_inbound_at=datetime.utcnow()))
    base = datetime.utcnow() - timedelta(hours=2)
    for i in range(count):
        db.add(WhatsappMessage(
            account_id=account.id, provider_id=f"wamid.{i}",
            direction=MessageDirection.INCOMING, wa_id=wa_id,
            customer_name="Buyer", body_text=f"{body}-{i}",
            msg_type="text", status="received",
            received_at=base + timedelta(minutes=i),
        ))
    db.commit()
    account_id = account.id
    db.close()
    return account_id, wa_id


def test_whatsapp_sales_cannot_see_others_conversation(client, monkeypatch):
    a = _user("wa-a@example.com", UserRole.SALES)
    b = _user("wa-b@example.com", UserRole.SALES)
    account_id, wa_id = _seed_wa(b.id)
    ca = _client(a)
    resp = ca.get("/whatsapp")
    assert resp.status_code == 200
    assert "SECRET-PREVIEW" not in resp.text
    resp = ca.get(f"/whatsapp/{account_id}/{wa_id}", follow_redirects=False)
    assert resp.status_code == 404 and "无权" in resp.text
    # send must 404 before any Meta call
    from app.services import whatsapp_api
    monkeypatch.setattr(
        whatsapp_api, "send_text",
        lambda *args: (_ for _ in ()).throw(AssertionError("Meta called")))
    resp = ca.post(f"/whatsapp/{account_id}/{wa_id}/send",
                   data={"kind": "text", "body": "hi"},
                   follow_redirects=False)
    assert resp.status_code == 404
    resp = ca.post(f"/whatsapp/{account_id}/{wa_id}/assign",
                   data={"assigned_user_id": str(a.id)},
                   follow_redirects=False)
    assert resp.status_code == 404
    # owner still sees it
    resp = _client(b).get(f"/whatsapp/{account_id}/{wa_id}")
    assert resp.status_code == 200 and "SECRET-PREVIEW" in resp.text


def test_messenger_sales_cannot_see_others_conversation(client, monkeypatch):
    a = _user("ms-a@example.com", UserRole.SALES)
    b = _user("ms-b@example.com", UserRole.SALES)
    db = SessionLocal()
    account = MessengerAccount(page_id="page1", page_name="Gnker")
    db.add(account)
    db.flush()
    conv = MessengerConversation(account_id=account.id, psid="psid1",
                                 assigned_user_id=b.id, status="pending",
                                 customer_name="Buyer",
                                 last_inbound_at=datetime.utcnow())
    db.add(conv)
    db.flush()
    db.add(MessengerMessage(account_id=account.id, conversation_id=conv.id,
                            mid="mid.1", direction="incoming", psid="psid1",
                            body_text="MS-SECRET", sent_at=datetime.utcnow()))
    db.commit()
    account_id = account.id
    db.close()
    ca = _client(a)
    resp = ca.get("/messenger")
    assert "MS-SECRET" not in resp.text
    resp = ca.get(f"/messenger/{account_id}/psid1", follow_redirects=False)
    assert resp.status_code == 404 and "无权" in resp.text
    from app.services import messenger_api
    monkeypatch.setattr(
        messenger_api, "send_text",
        lambda *args: (_ for _ in ()).throw(AssertionError("Meta called")))
    resp = ca.post(f"/messenger/{account_id}/psid1/send",
                   data={"body": "hi"}, follow_redirects=False)
    assert resp.status_code == 404
    resp = ca.post(f"/messenger/{account_id}/psid1/assign",
                   data={"assigned_user_id": str(a.id)},
                   follow_redirects=False)
    assert resp.status_code == 404
    resp = _client(b).get(f"/messenger/{account_id}/psid1")
    assert resp.status_code == 200 and "MS-SECRET" in resp.text


def test_whatsapp_detail_latest_100(client):
    account_id, wa_id = _seed_wa(None, body="MSG", count=105)
    resp = client.get(f"/whatsapp/{account_id}/{wa_id}")
    assert resp.status_code == 200
    assert "MSG-104" in resp.text and "MSG-5" in resp.text
    assert "MSG-4<" not in resp.text and "MSG-0<" not in resp.text
    # chronological order in the thread (rindex: the list pane
    # preview also shows the latest message near the top)
    assert resp.text.rindex("MSG-5") < resp.text.rindex("MSG-104")


def test_messenger_detail_latest_100(client):
    db = SessionLocal()
    account = MessengerAccount(page_id="page2", page_name="Gnker")
    db.add(account)
    db.flush()
    conv = MessengerConversation(account_id=account.id, psid="psid2",
                                 status="pending")
    db.add(conv)
    db.flush()
    base = datetime.utcnow() - timedelta(hours=3)
    for i in range(105):
        db.add(MessengerMessage(
            account_id=account.id, conversation_id=conv.id,
            mid=f"mid.{i}", direction="incoming", psid="psid2",
            body_text=f"MMSG-{i}", sent_at=base + timedelta(minutes=i)))
    db.commit()
    account_id = account.id
    db.close()
    resp = client.get(f"/messenger/{account_id}/psid2")
    assert resp.status_code == 200
    assert "MMSG-104" in resp.text and "MMSG-5" in resp.text
    assert "MMSG-4<" not in resp.text


# ------------------------------------------------------- mail send errors

def test_mail_send_failure_and_attachment_error_render(client, monkeypatch):
    db = SessionLocal()
    account = MailAccount(name="Sales", provider=MailProvider.IMAP_SMTP,
                          email="sales2@gnker.com", can_send=True)
    db.add(account)
    db.flush()
    msg = Message(account_id=account.id,
                  direction=MessageDirection.INCOMING, subject="hi",
                  sender="buyer@example.com", recipients="sales2@gnker.com",
                  body_text="hello", folder="INBOX", is_read=True)
    db.add(msg)
    db.commit()
    account_id, msg_id = account.id, msg.id
    db.close()

    from app.routers import mail as mail_router

    def boom(*args, **kwargs):
        raise RuntimeError("SMTP down")

    monkeypatch.setattr(mail_router, "send_mail", boom)
    resp = client.post("/mail/send", data={
        "account_id": str(account_id), "to": "buyer@example.com",
        "subject": "Re: hi", "body": "thanks", "reply_to": str(msg_id),
    }, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith(f"/mail/{msg_id}?error=")
    resp = client.get(resp.headers["location"])
    assert "发送失败" in resp.text

    # attachment over limit -> detail page renders the Chinese error
    files = [("files", (f"f{i}.txt", b"x", "text/plain")) for i in range(11)]
    resp = client.post("/mail/send", data={
        "account_id": str(account_id), "to": "buyer@example.com",
        "subject": "Re: hi", "body": "thanks", "reply_to": str(msg_id),
    }, files=files, follow_redirects=False)
    assert resp.status_code == 303
    resp = client.get(resp.headers["location"])
    assert "附件超限" in resp.text

    # compose renders generic error too
    resp = client.get("/mail/compose?error=发送失败测试")
    assert "发送失败测试" in resp.text


# -------------------------------------------------------- internal chat

def test_internal_chat_guards(client):
    peer = _user("peer@example.com", UserRole.SALES)
    # group needs at least 2 people
    resp = client.post("/internal-chat/group", data={"title": "solo"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]
    resp = client.get(resp.headers["location"])
    assert "至少需要2人" in resp.text

    resp = client.post("/internal-chat/dm", data={"peer_id": str(peer.id)},
                       follow_redirects=False)
    conv_id = int(resp.headers["location"].split("conv=")[1])
    # body length cap
    resp = client.post(f"/internal-chat/{conv_id}/send",
                       data={"body": "x" * 4001}, follow_redirects=False)
    assert "error=" in resp.headers["location"]
    # reply_to from another conversation rejected
    resp = client.post(f"/internal-chat/{conv_id}/send",
                       data={"body": "first"}, follow_redirects=False)
    db = SessionLocal()
    from app.models.functional import InternalMessage
    first_id = db.query(InternalMessage).order_by(
        InternalMessage.id.desc()).first().id
    db.close()
    resp = client.post("/internal-chat/group",
                       data={"title": "g", "member_ids": [str(peer.id)]},
                       follow_redirects=False)
    group_id = int(resp.headers["location"].split("conv=")[1])
    resp = client.post(f"/internal-chat/{group_id}/send",
                       data={"body": "quote", "reply_to_id": str(first_id)},
                       follow_redirects=False)
    assert "error=" in resp.headers["location"]
    resp = client.get(resp.headers["location"])
    assert "引用消息不在本会话" in resp.text
    # shanghai time renders (no raw strftime crash) + error param
    resp = client.get(f"/internal-chat?conv={conv_id}&error=测试错误")
    assert resp.status_code == 200 and "测试错误" in resp.text


# ---------------------------------------------------------- notifications

def test_notification_scan_throttle_and_kind_labels(client):
    functional_service._last_scan_at.clear()
    db = SessionLocal()
    admin = db.query(User).filter_by(email="admin@example.com").first()
    admin_id = admin.id
    db.add(Task(title="due task", status=TaskStatus.OPEN,
                due_date=date.today(), owner_user_id=admin_id))
    db.commit()
    db.close()
    data = client.get("/api/notifications").json()
    kinds = [i["kind"] for i in data["items"]]
    assert "任务到期" in kinds
    # second scan inside 5 minutes is throttled: a newly-due task
    # does not appear until the throttle window passes / forced.
    db = SessionLocal()
    db.add(Task(title="second due", status=TaskStatus.OPEN,
                due_date=date.today(), owner_user_id=admin_id))
    db.commit()
    user = db.get(User, admin_id)
    assert functional_service.scan_notifications(db, user) is False
    assert functional_service.scan_notifications(db, user, force=True) is True
    db.close()
    data = client.get("/api/notifications").json()
    titles = [i["title"] for i in data["items"]]
    assert any("second due" in t for t in titles)
    page = client.get("/notifications")
    assert "任务到期" in page.text and "task_due" not in page.text


# ---------------------------------------------------------------- search

def test_search_visibility_and_new_fields(client):
    a = _user("search-a@example.com", UserRole.SALES)
    b = _user("search-b@example.com", UserRole.SALES)
    db = SessionLocal()
    mine = Company(name="MineSearch Co", owner_user_id=a.id)
    theirs = Company(name="TheirsSearch Co", owner_user_id=b.id)
    db.add_all([mine, theirs])
    db.flush()
    db.add(Person(name="Phone Person", email="pp@example.com",
                  phone="+49 170 1234567", company_id=mine.id,
                  owner_user_id=a.id))
    opp_mine = Opportunity(title="Deal One", company_id=mine.id,
                           owner_user_id=a.id)
    opp_theirs = Opportunity(title="Deal Two", company_id=theirs.id,
                             owner_user_id=b.id)
    db.add_all([opp_mine, opp_theirs])
    db.flush()
    db.add_all([
        Quote(quote_number="Q-MINE-1", opportunity_id=opp_mine.id,
              owner_user_id=a.id, amount=100),
        Quote(quote_number="Q-THEIRS-1", opportunity_id=opp_theirs.id,
              owner_user_id=b.id, amount=200),
        Sample(product_name="MineSampleWidget", opportunity_id=opp_mine.id,
               owner_user_id=a.id),
        Sample(product_name="TheirsSampleWidget",
               opportunity_id=opp_theirs.id, owner_user_id=b.id),
    ])
    account = MailAccount(name="Sales", provider=MailProvider.IMAP_SMTP,
                          email="sales3@gnker.com", can_send=True)
    db.add(account)
    db.flush()
    for subject, company_id in [
        ("NeedleMail mine", mine.id),
        ("NeedleMail theirs", theirs.id),
        ("NeedleMail pool", None),
    ]:
        db.add(Message(account_id=account.id,
                       direction=MessageDirection.INCOMING, subject=subject,
                       sender="x@example.com", body_text="needle",
                       company_id=company_id, folder="INBOX"))
    db.commit()
    db.close()

    ca = _client(a)
    # mail: own-company + unlinked only
    resp = ca.get("/search?q=NeedleMail")
    assert "NeedleMail mine" in resp.text
    assert "NeedleMail pool" in resp.text
    assert "NeedleMail theirs" not in resp.text
    # contact by phone
    resp = ca.get("/search?q=1701234567".replace("1701234567", "170"))
    assert "Phone Person" in resp.text
    # opportunity by company name
    resp = ca.get("/search?q=MineSearch")
    assert "Deal One" in resp.text
    # quote by customer name; other's quote/sample invisible (OWNED)
    assert "Q-MINE-1" in resp.text
    resp = ca.get("/search?q=TheirsSearch")
    assert "Q-THEIRS-1" not in resp.text and "Deal Two" not in resp.text
    resp = ca.get("/search?q=SampleWidget")
    assert "MineSampleWidget" in resp.text
    assert "TheirsSampleWidget" not in resp.text


# ------------------------------------------------------------------ today

def test_today_expiring_lower_bound_cadence_and_complete(client, monkeypatch):
    sales = _user("today-sales@example.com", UserRole.SALES)
    db = SessionLocal()
    db.add_all([
        Quote(quote_number="Q-EXPIRED", valid_until=date.today() - timedelta(days=1)),
        Quote(quote_number="Q-SOON", valid_until=date.today() + timedelta(days=3)),
        Task(title="today task", status=TaskStatus.OPEN,
             due_date=date.today()),
    ])
    db.commit()
    task_id = db.query(Task).filter_by(title="today task").first().id
    db.close()

    resp = client.get("/today")
    assert resp.status_code == 200
    assert "Q-SOON" in resp.text and "Q-EXPIRED" not in resp.text
    assert f'href="/tasks/{task_id}/edit"' in resp.text
    assert f'action="/today/tasks/{task_id}/complete"' in resp.text

    # whatsapp_stats computed once for the page
    from app.routers import workbench as wb_router
    calls = {"n": 0}
    real = wb_router.whatsapp_stats.whatsapp_stats

    def counting(db_, *args, **kwargs):
        calls["n"] += 1
        return real(db_, *args, **kwargs)

    monkeypatch.setattr(wb_router.whatsapp_stats, "whatsapp_stats", counting)
    assert client.get("/today").status_code == 200
    assert calls["n"] == 1
    monkeypatch.undo()

    # cadence: sales forbidden, manager/admin allowed + owner written
    resp = _client(sales).post("/today/cadence", follow_redirects=False)
    assert resp.status_code == 403
    resp = client.post("/today/cadence", follow_redirects=False)
    assert resp.status_code == 303
    db = SessionLocal()
    cadence = [t for t in db.query(Task).all()
               if "cadence" in (t.notes or "")]
    assert cadence and all(t.owner_user_id is not None for t in cadence)
    assert not any("Q-EXPIRED" in t.title for t in cadence)
    db.close()

    # one-click complete
    resp = client.post(f"/today/tasks/{task_id}/complete",
                       follow_redirects=False)
    assert resp.status_code == 303
    db = SessionLocal()
    assert db.get(Task, task_id).status == TaskStatus.DONE
    db.close()


def test_workbench_tags_ownership(client):
    a = _user("tag-a@example.com", UserRole.SALES)
    b = _user("tag-b@example.com", UserRole.SALES)
    db = SessionLocal()
    theirs = Company(name="TagTheirs Co", owner_user_id=b.id)
    mine = Company(name="TagMine Co", owner_user_id=a.id)
    db.add_all([theirs, mine])
    db.commit()
    theirs_id, mine_id = theirs.id, mine.id
    db.close()
    ca = _client(a)
    resp = ca.post(f"/workbench/companies/{theirs_id}/tags",
                   data={"tags": "vip"}, follow_redirects=False)
    assert resp.status_code == 404
    resp = ca.post(f"/workbench/companies/{mine_id}/tags",
                   data={"tags": "vip"}, follow_redirects=False)
    assert resp.status_code == 303
