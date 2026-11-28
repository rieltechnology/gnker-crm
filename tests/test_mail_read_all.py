"""Mark-all-read + cache-busting static URLs (2026-11-28).

One click marks the selected account's unread mail read everywhere
(all folders), locally first and best-effort on the provider; static
assets carry an mtime version so a deploy never needs a manual cache
clear in the browser.
"""

from pathlib import Path

import pytest

from app.database import SessionLocal
from app.models import MailAccount, MailProvider, Message, MessageDirection
from app.rendering import static_url
from app.services import mail_sync
from app.services.gmail import GmailApiError
from app.services.imap_client import mark_seen_many


def _account(db, email="sales@gnker.com", provider=MailProvider.IMAP_SMTP):
    account = MailAccount(
        name="Sales", provider=provider, email=email, can_send=True,
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    return account


def _msg(db, account, provider_id, folder, is_read=False, is_deleted=False):
    m = Message(
        account_id=account.id, provider_id=provider_id, folder=folder,
        direction=MessageDirection.INCOMING,
        subject=f"m {provider_id}", sender="a@x",
        is_read=is_read, is_deleted=is_deleted,
    )
    db.add(m)
    db.commit()
    return m


class FakeMarkConn:
    """Records select/store calls; open_connection stand-in."""

    def __init__(self):
        self.stores = []

    def select(self, mailbox):
        return "OK", [b"1"]

    def uid(self, command, *args):
        self.stores.append((command, args))
        return "OK", [b""]

    def logout(self):
        return "OK", [b""]


def _imap_monkeypatch(monkeypatch, conn):
    monkeypatch.setattr(mail_sync.imap_client, "open_connection", lambda creds: conn)
    seen = []

    def _mark_seen_many(c, folder, uids):
        seen.append((folder, sorted(uids)))
        return len(uids)

    monkeypatch.setattr(mail_sync.imap_client, "mark_seen_many", _mark_seen_many)
    return seen


# ---- Service: IMAP ----

def test_mark_all_read_imap_marks_every_folder(monkeypatch):
    db = SessionLocal()
    account = _account(db)
    unread = [
        _msg(db, account, "INBOX:1", "INBOX"),
        _msg(db, account, "INBOX:2", "INBOX"),
        _msg(db, account, "Sent Messages:5", "Sent"),
        _msg(db, account, "Spam:9", "Spam"),
    ]
    read = _msg(db, account, "INBOX:3", "INBOX", is_read=True)
    deleted = _msg(db, account, "INBOX:4", "INBOX", is_deleted=True)
    conn = FakeMarkConn()
    seen = _imap_monkeypatch(monkeypatch, conn)

    result = mail_sync.mark_all_read(db, account)

    assert result == {"marked": 4, "provider_ok": True, "provider_error": ""}
    for m in unread:
        db.refresh(m)
        assert m.is_read is True
    db.refresh(read)
    assert read.is_read is True
    db.refresh(deleted)
    assert deleted.is_read is False  # deleted rows are out of scope
    assert sorted(seen) == [
        ("INBOX", [1, 2]),
        ("Sent Messages", [5]),
        ("Spam", [9]),
    ]
    db.close()


def test_mark_all_read_imap_provider_failure_keeps_local_state(monkeypatch):
    db = SessionLocal()
    account = _account(db)
    m = _msg(db, account, "INBOX:1", "INBOX")
    conn = FakeMarkConn()
    _imap_monkeypatch(monkeypatch, conn)
    monkeypatch.setattr(
        mail_sync.imap_client, "mark_seen_many",
        lambda c, folder, uids: (_ for _ in ()).throw(RuntimeError("imap down")),
    )

    result = mail_sync.mark_all_read(db, account)

    assert result["marked"] == 1
    assert result["provider_ok"] is False
    assert "imap down" in result["provider_error"]
    db.refresh(m)
    assert m.is_read is True
    db.close()


def test_mark_all_read_empty_is_noop(monkeypatch):
    db = SessionLocal()
    account = _account(db)
    _msg(db, account, "INBOX:1", "INBOX", is_read=True)

    def _boom(*args, **kwargs):
        raise AssertionError("provider must not be touched with 0 unread")

    monkeypatch.setattr(mail_sync.imap_client, "open_connection", _boom)
    result = mail_sync.mark_all_read(db, account)
    assert result == {"marked": 0, "provider_ok": True, "provider_error": ""}
    db.close()


# ---- Service: Gmail ----

def test_mark_all_read_gmail_uses_one_batch_modify(monkeypatch):
    db = SessionLocal()
    account = _account(db, "dsarewkopmn@gmail.com", MailProvider.GMAIL)
    _msg(db, account, "abc123", "INBOX")
    _msg(db, account, "def456", "INBOX")
    _msg(db, account, "ghi789", "Sent")
    calls = []
    monkeypatch.setattr(mail_sync, "_gmail_access_token", lambda db, a, c: "tok")
    monkeypatch.setattr(
        mail_sync.gmail_api, "batch_modify",
        lambda access, ids, add, remove: calls.append((access, ids, add, remove)),
    )

    result = mail_sync.mark_all_read(db, account)

    assert result["marked"] == 3
    assert result["provider_ok"] is True
    assert len(calls) == 1
    access, ids, add, remove = calls[0]
    assert access == "tok"
    assert sorted(ids) == ["abc123", "def456", "ghi789"]
    assert add == []
    assert remove == ["UNREAD"]
    assert db.query(Message).filter(Message.is_read == False).count() == 0  # noqa: E712
    db.close()


def test_mark_all_read_gmail_skips_bare_message_id_rows(monkeypatch):
    """Legacy rows whose provider_id is a bare Message-ID are marked
    locally but never sent to batchModify (not a Gmail id)."""
    db = SessionLocal()
    account = _account(db, "dsarewkopmn@gmail.com", MailProvider.GMAIL)
    _msg(db, account, "<local+rewritten@gnker.com>", "Sent")
    _msg(db, account, "abc123", "INBOX")
    calls = []
    monkeypatch.setattr(mail_sync, "_gmail_access_token", lambda db, a, c: "tok")
    monkeypatch.setattr(
        mail_sync.gmail_api, "batch_modify",
        lambda access, ids, add, remove: calls.append(ids),
    )

    result = mail_sync.mark_all_read(db, account)

    assert result["marked"] == 2
    assert calls == [["abc123"]]
    assert db.query(Message).filter(Message.is_read == False).count() == 0  # noqa: E712
    db.close()


def test_mark_all_read_gmail_failure_keeps_local_state(monkeypatch):
    db = SessionLocal()
    account = _account(db, "dsarewkopmn@gmail.com", MailProvider.GMAIL)
    m = _msg(db, account, "abc123", "INBOX")
    monkeypatch.setattr(mail_sync, "_gmail_access_token", lambda db, a, c: "tok")
    monkeypatch.setattr(
        mail_sync.gmail_api, "batch_modify",
        lambda *a, **k: (_ for _ in ()).throw(GmailApiError("quota", 429)),
    )

    result = mail_sync.mark_all_read(db, account)

    assert result["marked"] == 1
    assert result["provider_ok"] is False
    assert "quota" in result["provider_error"]
    db.refresh(m)
    assert m.is_read is True
    db.close()


# ---- IMAP bulk helper ----

def test_mark_seen_many_single_store_call():
    conn = FakeMarkConn()
    assert mark_seen_many(conn, "Sent Messages", [5, 2, 1, 2]) == 3
    assert conn.stores == [("store", ("1,2,5", "+FLAGS", "(\\Seen)"))]
    assert mark_seen_many(conn, "INBOX", []) == 0
    assert len(conn.stores) == 1  # no call for the empty set


def test_mark_seen_many_bad_folder_raises():
    class BadConn(FakeMarkConn):
        def select(self, mailbox):
            return "NO", [b"cannot open"]

    with pytest.raises(Exception):
        mark_seen_many(BadConn(), "INBOX", [1])


# ---- Route + button ----

def test_read_all_route_marks_read_and_redirects(client, monkeypatch):
    db = SessionLocal()
    account = _account(db)
    _msg(db, account, "INBOX:1", "INBOX")
    _msg(db, account, "INBOX:2", "INBOX")
    _msg(db, account, "Sent Messages:5", "Sent")
    account_id = account.id
    db.close()
    conn = FakeMarkConn()
    _imap_monkeypatch(monkeypatch, conn)

    resp = client.post(
        f"/mail/accounts/{account_id}/read-all",
        data={"folder": "INBOX"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/mail?account_id={account_id}&folder=INBOX"

    db = SessionLocal()
    assert db.query(Message).filter(Message.is_read == False).count() == 0  # noqa: E712
    db.close()
    # Counts refresh: no unread pill, no button any more.
    resp = client.get("/mail")
    assert resp.status_code == 200
    assert "封未读" not in resp.text
    assert "全部标为已读" not in resp.text


def test_read_all_route_ignores_bad_folder(client, monkeypatch):
    db = SessionLocal()
    account = _account(db)
    account_id = account.id
    db.close()
    conn = FakeMarkConn()
    _imap_monkeypatch(monkeypatch, conn)
    resp = client.post(
        f"/mail/accounts/{account_id}/read-all",
        data={"folder": "BOGUS"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/mail?account_id={account_id}"


def test_read_all_button_shows_only_when_unread(client):
    db = SessionLocal()
    account = _account(db)
    _msg(db, account, "INBOX:1", "INBOX")
    _msg(db, account, "INBOX:2", "INBOX", is_read=True)
    db.close()
    resp = client.get("/mail")
    assert resp.status_code == 200
    assert "全部标为已读 (1)" in resp.text

    db = SessionLocal()
    db.query(Message).update({"is_read": True})
    db.commit()
    db.close()
    resp = client.get("/mail")
    assert "全部标为已读" not in resp.text


# ---- Cache-busting static URLs ----

def test_static_url_version_matches_file_mtime():
    css = Path("app/static/css/style.css")
    assert css.exists()
    version = str(int(css.stat().st_mtime))
    assert static_url("css/style.css") == f"/static/css/style.css?v={version}"
    assert static_url("js/dashboard.js").startswith("/static/js/dashboard.js?v=")
    assert static_url("css/no-such-file.css") == "/static/css/no-such-file.css"


def test_rendered_pages_use_versioned_static_urls(client):
    resp = client.get("/login")
    assert resp.status_code == 200
    assert "/static/css/style.css?v=" in resp.text
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    assert "/static/css/style.css?v=" in resp.text
    assert "/static/js/dashboard.js?v=" in resp.text
