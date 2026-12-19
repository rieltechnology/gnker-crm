"""Mail open tracking: pixel embed, open recording, toggle, display."""

from app.config import settings
from app.database import SessionLocal
from app.models import MailAccount, MailProvider, Message, MessageDirection
from app.services import mail_send, mail_tracking
from app.services.mail_send import build_mime
from app.services.mail_sync import save_credentials


def _account(db, email="sales@gnker.com"):
    account = MailAccount(
        name="Sales", provider=MailProvider.IMAP_SMTP,
        email=email, can_send=True,
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    return account


def _send_monkeypatch(monkeypatch):
    monkeypatch.setattr(
        mail_send.imap_client, "list_folders", lambda creds: []
    )
    monkeypatch.setattr(
        mail_send.imap_client, "pick_folders", lambda folders: {}
    )
    captured = {}

    def fake_send(creds, msg, folder):
        captured["msg"] = msg

    monkeypatch.setattr(
        mail_send.imap_client, "send_and_append", fake_send
    )
    return captured


def test_build_mime_embeds_pixel_and_keeps_text():
    mime = build_mime(
        "sales@gnker.com", ["buyer@example.com"], [], "Hi",
        "Hello buyer", tracking_token="tok123",
    )
    html = mime.get_body(preferencelist=("html",)).get_content()
    text = mime.get_body(preferencelist=("plain",)).get_content()
    assert "/track/open/tok123.gif" in html
    assert "Hello buyer" in html
    assert "Hello buyer" in text
    assert "track/open" not in text


def test_build_mime_no_pixel_without_token():
    mime = build_mime(
        "sales@gnker.com", ["buyer@example.com"], [], "Hi", "Hello"
    )
    assert mime.get_body(preferencelist=("html",)) is None


def test_send_mail_stores_token_when_enabled(monkeypatch):
    monkeypatch.setattr(
        settings, "uploads_base_url", "https://crm.example.com"
    )
    db = SessionLocal()
    account = _account(db)
    save_credentials(db, account, {"email": "sales@gnker.com"})
    captured = _send_monkeypatch(monkeypatch)
    sent = mail_send.send_mail(
        db, account, ["buyer@example.com"], [], "Hi", "body"
    )
    assert sent.tracking_token
    html = captured["msg"].get_body(
        preferencelist=("html",)
    ).get_content()
    assert f"/track/open/{sent.tracking_token}.gif" in html
    db.close()


def test_send_mail_no_tracking_when_disabled(monkeypatch):
    monkeypatch.setattr(
        settings, "uploads_base_url", "https://crm.example.com"
    )
    db = SessionLocal()
    account = _account(db)
    save_credentials(db, account, {"email": "sales@gnker.com"})
    mail_tracking.set_tracking_enabled(db, False)
    assert mail_tracking.tracking_enabled(db) is False
    captured = _send_monkeypatch(monkeypatch)
    sent = mail_send.send_mail(
        db, account, ["buyer@example.com"], [], "Hi", "body"
    )
    assert sent.tracking_token == ""
    assert captured["msg"].get_body(preferencelist=("html",)) is None
    db.close()


def test_send_mail_track_false_skips_pixel(monkeypatch):
    monkeypatch.setattr(
        settings, "uploads_base_url", "https://crm.example.com"
    )
    db = SessionLocal()
    account = _account(db)
    save_credentials(db, account, {"email": "sales@gnker.com"})
    _send_monkeypatch(monkeypatch)
    sent = mail_send.send_mail(
        db, account, ["sales@gnker.com"], [], "Alert", "body",
        track=False,
    )
    assert sent.tracking_token == ""
    db.close()


def _tracked_message(db, token="tok-abc"):
    account = _account(db)
    msg = Message(
        account_id=account.id, provider_id="Sent:1", folder="Sent",
        direction=MessageDirection.OUTGOING, subject="Quote",
        sender="sales@gnker.com", recipients="buyer@example.com",
        is_read=True, tracking_token=token,
    )
    db.add(msg)
    db.commit()
    db.refresh(msg)
    return msg


def test_pixel_endpoint_records_open(client):
    db = SessionLocal()
    msg = _tracked_message(db)
    db.close()
    resp = client.get(
        "/track/open/tok-abc.gif",
        headers={"user-agent": "TestMail/1.0"},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("image/gif")
    assert resp.content[:6] in (b"GIF89a", b"GIF87a")
    db = SessionLocal()
    row = db.get(Message, msg.id)
    assert row.open_count == 1
    assert row.first_opened_at is not None
    assert row.last_opened_at is not None
    assert row.last_open_ua == "TestMail/1.0"
    assert len(row.last_open_ip_hash) == 64
    db.close()
    # Second load bumps the count.
    client.get("/track/open/tok-abc.gif")
    db = SessionLocal()
    assert db.get(Message, msg.id).open_count == 2
    db.close()


def test_pixel_endpoint_unknown_token_still_serves_image(client):
    resp = client.get("/track/open/no-such-token.gif")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("image/gif")


def test_list_and_detail_show_open_status(client):
    db = SessionLocal()
    msg = _tracked_message(db)
    msg_id = msg.id
    mail_tracking.record_open(db, "tok-abc", "UA", "1.2.3.4")
    db.close()
    resp = client.get("/mail?folder=Sent")
    assert resp.status_code == 200
    assert "已打开 1 次" in resp.text
    assert "邮件打开追踪：开" in resp.text
    resp = client.get(f"/mail/{msg_id}")
    assert resp.status_code == 200
    assert "打开记录（含客户端自动预取可能" in resp.text
    assert "已打开 1 次" in resp.text


def test_toggle_switch(client):
    resp = client.post("/mail/tracking-toggle", follow_redirects=False)
    assert resp.status_code == 303
    db = SessionLocal()
    assert mail_tracking.tracking_enabled(db) is False
    db.close()
    client.post("/mail/tracking-toggle", follow_redirects=False)
    db = SessionLocal()
    assert mail_tracking.tracking_enabled(db) is True
    db.close()
