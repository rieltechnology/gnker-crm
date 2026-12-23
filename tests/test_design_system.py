"""Design system batch + mail local attachments (2026-12-23)."""
from pathlib import Path

ROOT = Path(__file__).parent.parent
CSS = (ROOT / "app/static/css/style.css").read_text()
BASE = (ROOT / "app/templates/base.html").read_text()


def test_design_tokens_present():
    for token in ("--navy: #0a2138", "--accent: #0f766e", "--focus-ring",
                  "--motion:", "--r-lg: 14px", "prefers-reduced-motion",
                  ".skeleton", ".btn-primary", ".console-avatar"):
        assert token in CSS, token
    assert (ROOT / "docs/design-system.md").exists()


def test_no_emoji_icons_in_nav_or_tabbar():
    assert "💬" not in BASE and "✨" not in BASE
    assert BASE.count("tab-icon") >= 5 and "<svg" in BASE


def _seed_account():
    from app.database import SessionLocal
    from app.models import MailAccount, MailProvider
    db = SessionLocal()
    acct = MailAccount(name="Sales", provider=MailProvider.IMAP_SMTP,
                       email="sales@gnker.com", can_send=True)
    db.add(acct); db.commit(); db.refresh(acct)
    aid = acct.id; db.close()
    return aid


def test_mail_send_with_local_attachments(client, monkeypatch):
    import app.routers.mail as mail_router
    captured = {}

    class Sent:
        id = 99

    def fake_send(db, account, to, cc, subject, body, **kw):
        captured.update(kw)
        return Sent()

    monkeypatch.setattr(mail_router, "send_mail", fake_send)
    aid = _seed_account()
    r = client.post(
        "/mail/send",
        data={"account_id": aid, "to": "buyer@example.com",
              "subject": "Catalog", "body": "Hi"},
        files=[("files", ("catalog.pdf", b"%PDF-1.4 x", "application/pdf")),
               ("files", ("photo.png", b"\x89PNG", "image/png"))],
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"] == "/mail/99"
    names = [a[0] for a in captured["attachments"]]
    assert names == ["catalog.pdf", "photo.png"]


def test_mail_attachment_over_limit_aborts(client, monkeypatch):
    import app.routers.mail as mail_router
    called = []
    monkeypatch.setattr(mail_router, "send_mail",
                        lambda *a, **k: called.append(1))
    aid = _seed_account()
    big = b"x" * (10 * 1024 * 1024 + 1)
    r = client.post(
        "/mail/send",
        data={"account_id": aid, "to": "buyer@example.com",
              "subject": "Big", "body": "Hi", "reply_to": "7"},
        files=[("files", ("big.bin", big, "application/octet-stream"))],
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"].startswith("/mail/7?error=")
    assert not called


def test_attach_ui_visible_both_forms():
    inline = (ROOT / "app/templates/mail/_console_message.html").read_text()
    compose = (ROOT / "app/templates/mail/compose.html").read_text()
    for html in (inline, compose):
        assert 'type="file" name="files" multiple' in html
        assert "≤10MB" in html
        assert "multipart/form-data" in html
    assert "mail-attach-box" in compose
    # Inline reply: one-line toolbar (owner 2026-12-23), no tall
    # always-open attach box clipping the composer below the pane.
    assert "mail-attach-box" not in inline
    assert "mail-reply-attach" not in inline
    assert 'class="mail-reply-toolbar"' in inline
    assert "data-tpl-slot" in inline and "选择文件" in inline
    assert "附报价单 PDF" in inline and "发送回复" in inline
    assert ".console { height: calc(100dvh - 84px)" in CSS
    assert ".mail-reply-toolbar {" in CSS and ".mail-pop-panel {" in CSS
