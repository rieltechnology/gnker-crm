"""Mobile console perfect fit + inline mail reply (owner 2026-12-23)."""
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


def _css():
    return (STATIC / "css" / "style.css").read_text(encoding="utf-8")


def test_mobile_console_fills_screen():
    css = _css()
    section = css.split("Mobile console perfect fit", 1)[1]
    assert "@media (max-width: 900px)" in section
    assert "100dvh" in section
    assert ".console-thread" in section and "flex: 1 1 auto" in section
    assert "env(safe-area-inset-bottom)" in section


def test_inline_mail_reply_rendered(client):
    from datetime import datetime

    from app.database import SessionLocal
    from app.models import MailAccount, MailProvider, Message, MessageDirection

    db = SessionLocal()
    acct = MailAccount(name="Sales", email="sales@gnker.com",
                       provider=MailProvider.IMAP_SMTP, can_send=True)
    cold = MailAccount(name="Cold", email="sales@mail.gnker.com",
                       provider=MailProvider.IMAP_SMTP, can_send=True)
    db.add_all([acct, cold]); db.flush()
    msg = Message(account_id=cold.id, provider_id="INBOX:9", folder="INBOX",
                  direction=MessageDirection.INCOMING, subject="MOQ?",
                  sender="Buyer <buyer@example.com>",
                  recipients="sales@mail.gnker.com", body_text="Hi",
                  is_read=True, is_deleted=False,
                  received_at=datetime.utcnow())
    db.add(msg); db.commit()
    mid, sales_id = msg.id, acct.id
    db.close()
    resp = client.get(f"/mail/{mid}")
    assert resp.status_code == 200
    assert "mail-inline-reply" in resp.text
    assert 'action="/mail/send"' in resp.text
    assert 'value="Re: MOQ?"' in resp.text
    # Reply-from rule: cold mailbox mail answered from sales@.
    assert f'name="account_id" value="{sales_id}"' in resp.text
    assert "引用原文" in resp.text and "附报价单 PDF" in resp.text and 'type="file" name="files"' in resp.text
