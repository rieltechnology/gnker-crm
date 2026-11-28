"""Mail archive support — the Twenty migration creates placeholder
MailAccount rows with no credentials ("Twenty 存档").

- Connecting such a mailbox by IMAP reuses the placeholder row in place
  (so migrated messages stay attached and dedup keeps working); adding
  an already-connected mailbox still errors.
- The worker skips unconnected accounts instead of failing on them.
- The accounts page labels them "未连接（Twenty 存档）".
"""

from app.database import SessionLocal
from app.models import MailAccount, MailProvider


def _imap_form(email="sales@example.com"):
    return {
        "name": "Sales",
        "email": email,
        "imap_host": "imap.example.com",
        "imap_port": "993",
        "imap_ssl": "1",
        "smtp_host": "smtp.example.com",
        "smtp_port": "465",
        "smtp_ssl": "1",
        "password": "secret",
    }


def _placeholder(email="sales@example.com"):
    db = SessionLocal()
    account = MailAccount(
        name="Twenty 存档",
        provider=MailProvider.IMAP_SMTP,
        email=email,
        can_send=False,
        credentials_encrypted="",
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    db.close()
    return account


def test_imap_create_adopts_archive_placeholder(client):
    account = _placeholder()
    r = client.post(
        "/mail/accounts/imap", data=_imap_form(), follow_redirects=False
    )
    assert r.status_code == 303
    db = SessionLocal()
    rows = db.query(MailAccount).filter(
        MailAccount.email == "sales@example.com"
    ).all()
    assert len(rows) == 1
    assert rows[0].id == account.id
    assert rows[0].credentials_encrypted != ""
    assert rows[0].can_send is True
    db.close()


def test_imap_create_rejects_connected_duplicate(client):
    _placeholder()
    client.post("/mail/accounts/imap", data=_imap_form(), follow_redirects=False)
    r = client.post(
        "/mail/accounts/imap", data=_imap_form(), follow_redirects=False
    )
    assert r.status_code == 400
    assert "这个邮箱已经连接过了" in r.text


def test_worker_skips_unconnected_accounts(monkeypatch):
    from app import worker as worker_module

    calls = []

    def fake_sync(db, account):
        calls.append(account.email)

    monkeypatch.setattr(worker_module, "sync_account", fake_sync)
    db = SessionLocal()
    db.add(
        MailAccount(
            name="Twenty 存档",
            provider=MailProvider.IMAP_SMTP,
            email="archive@example.com",
            can_send=False,
            credentials_encrypted="",
        )
    )
    db.add(
        MailAccount(
            name="Connected",
            provider=MailProvider.IMAP_SMTP,
            email="live@example.com",
            can_send=True,
            credentials_encrypted="x",
        )
    )
    db.commit()
    db.close()
    worker_module.sync_all_once()
    assert calls == ["live@example.com"]


def test_accounts_page_marks_archive(client):
    _placeholder()
    r = client.get("/mail/accounts")
    assert r.status_code == 200
    assert "未连接（Twenty 存档，填表重连即可）" in r.text
    # No sync/test buttons for the archive row.
    assert "立即同步" not in r.text
