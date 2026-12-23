"""Mail tests: MIME parsing, threading, dedup, crypto, signature, UI smoke."""

from app.database import SessionLocal
from app.models import Company, MailAccount, MailProvider, Message, MessageDirection, Person
from app.services import mail_parse
from app.services.crypto import decrypt_str, encrypt_str
from app.services.mail_send import build_mime
from app.services.mail_sync import _upsert_message, match_company_person
from app.services.signature import signature_text

RAW_SIMPLE = b"""From: Alice <alice@example.com>
To: bob@acme.test
Subject: Re: K400 order
Message-ID: <msg-1@example.com>
Date: Fri, 27 Nov 2026 10:00:00 +0800
Content-Type: text/plain; charset="utf-8"

Hello, please send the quotation.
"""

RAW_REPLY = b"""From: Bob <bob@acme.test>
To: Alice <alice@example.com>
Subject: Re: K400 order
Message-ID: <msg-2@example.com>
In-Reply-To: <msg-1@example.com>
References: <msg-1@example.com>
Date: Fri, 27 Nov 2026 11:00:00 +0800
Content-Type: multipart/mixed; boundary="B"

--B
Content-Type: text/plain; charset="utf-8"

Here is the quote.
--B
Content-Type: application/pdf; name="quotation-Q-1.pdf"
Content-Disposition: attachment; filename="quotation-Q-1.pdf"

%PDF-1.4 fake
--B--
"""


def _account(db, email="sales@example.com"):
    account = MailAccount(
        name="Sales",
        provider=MailProvider.IMAP_SMTP,
        email=email,
        can_send=True,
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    return account


def test_parse_simple_message():
    parsed = mail_parse.parse_mime(RAW_SIMPLE)
    assert parsed["subject"] == "Re: K400 order"
    assert "alice@example.com" in parsed["sender"]
    assert "bob@acme.test" in parsed["recipients"]
    assert parsed["message_id"] == "<msg-1@example.com>"
    assert parsed["date"] is not None and parsed["date"].year == 2026
    assert "quotation" in parsed["body_text"]
    assert parsed["attachments"] == []


def test_parse_multipart_with_attachment():
    parsed = mail_parse.parse_mime(RAW_REPLY)
    assert "Here is the quote" in parsed["body_text"]
    assert len(parsed["attachments"]) == 1
    assert parsed["attachments"][0]["filename"] == "quotation-Q-1.pdf"
    assert parsed["in_reply_to"] == "<msg-1@example.com>"
    assert parsed["references"] == ["<msg-1@example.com>"]


def test_thread_key_groups_reply_with_original():
    original = mail_parse.parse_mime(RAW_SIMPLE)
    reply = mail_parse.parse_mime(RAW_REPLY)
    assert mail_parse.thread_key(reply) == mail_parse.thread_key(original)
    assert mail_parse.thread_key(original) == "<msg-1@example.com>"


def test_normalize_subject_strips_prefixes():
    assert mail_parse.normalize_subject("Re: Fwd: K400 order") == "K400 order"
    assert mail_parse.normalize_subject("K400 order") == "K400 order"


def test_upsert_dedups_by_provider_id():
    db = SessionLocal()
    account = _account(db)
    parsed = mail_parse.parse_mime(RAW_SIMPLE)
    _upsert_message(db, account, parsed, "INBOX:1", "INBOX", MessageDirection.INCOMING, False)
    db.commit()
    parsed["subject"] = "Re: K400 order (updated)"
    _upsert_message(db, account, parsed, "INBOX:1", "INBOX", MessageDirection.INCOMING, True)
    db.commit()
    rows = db.query(Message).filter(Message.account_id == account.id).all()
    assert len(rows) == 1
    assert rows[0].subject == "Re: K400 order (updated)"
    assert rows[0].is_read is True
    db.close()


def test_upsert_matches_moved_message_by_message_id():
    db = SessionLocal()
    account = _account(db)
    parsed = mail_parse.parse_mime(RAW_SIMPLE)
    _upsert_message(db, account, parsed, "INBOX:1", "INBOX", MessageDirection.INCOMING, False)
    db.commit()
    # Same message moved to Trash on the provider (new folder UID).
    _upsert_message(db, account, parsed, "Trash:5", "Trash", MessageDirection.INCOMING, False)
    db.commit()
    rows = db.query(Message).filter(Message.account_id == account.id).all()
    assert len(rows) == 1
    assert rows[0].provider_id == "Trash:5"
    assert rows[0].folder == "Trash"
    db.close()


def test_match_company_person():
    db = SessionLocal()
    company = Company(name="Acme Trading", website="https://www.acme.test")
    db.add(company)
    db.commit()
    db.refresh(company)
    person = Person(company_id=company.id, name="Alice", email="alice@example.com")
    db.add(person)
    db.commit()
    company_id, person_id = match_company_person(db, ["alice@example.com"])
    assert company_id == company.id and person_id == person.id
    # Domain-only match (no person with that address).
    company_id, person_id = match_company_person(db, ["someone@acme.test"])
    assert company_id == company.id and person_id is None
    assert match_company_person(db, ["nobody@unknown.test"]) == (None, None)
    db.close()


def test_crypto_roundtrip():
    token = encrypt_str("super-secret-password")
    assert token != "super-secret-password"
    assert decrypt_str(token) == "super-secret-password"
    assert decrypt_str("not-a-valid-token") == ""


def test_signature_contains_company():
    sig = signature_text()
    assert "My Company" in sig or "sales@example.com" in sig


def test_build_mime_appends_signature_and_threading():
    mime = build_mime(
        from_addr="sales@example.com",
        to_addrs=["buyer@example.com"],
        cc_addrs=[],
        subject="Re: K400 order",
        body_text="Here is the quote.",
        in_reply_to="<msg-1@example.com>",
        references="<msg-1@example.com>",
        quote_pdf=("quotation-Q-1.pdf", b"%PDF-1.4 fake"),
        quoted_original="Hello, please send the quotation.",
    )
    assert mime["In-Reply-To"] == "<msg-1@example.com>"
    text = mime.get_body(preferencelist=("plain",)).get_content()
    assert "Here is the quote." in text
    assert "My Company" in text or "sales@example.com" in text
    assert "---- 原邮件 ----" in text
    attachments = list(mime.iter_attachments())
    assert len(attachments) == 1
    assert attachments[0].get_filename() == "quotation-Q-1.pdf"


def test_mail_pages_render_empty_state(client):
    resp = client.get("/mail")
    assert resp.status_code == 200
    assert "还没有连接任何邮箱" in resp.text
    resp = client.get("/mail/accounts")
    assert resp.status_code == 200
    assert "连接 Gmail" in resp.text
    # Compose with no accounts redirects to the accounts page.
    resp = client.get("/mail/compose", follow_redirects=False)
    assert resp.status_code == 303


def test_imap_account_create_and_failed_test(client):
    resp = client.post(
        "/mail/accounts/imap",
        data={
            "name": "Test",
            "email": "test@example.com",
            "imap_host": "127.0.0.1",
            "imap_port": "19993",
            "imap_ssl": "0",
            "smtp_host": "127.0.0.1",
            "smtp_port": "1465",
            "smtp_ssl": "0",
            "password": "secret-password",
        },
    )
    assert resp.status_code == 200, resp.text  # follows the 303 to /mail/accounts
    db = SessionLocal()
    account = db.query(MailAccount).filter(MailAccount.email == "test@example.com").first()
    assert account is not None
    assert account.credentials_encrypted
    assert "secret-password" not in account.credentials_encrypted
    account_id = account.id
    db.close()
    # Unreachable server: test connection fails fast, no crash.
    resp = client.post(f"/mail/accounts/{account_id}/test")
    assert resp.status_code == 200
    assert resp.json()["ok"] is False
    assert resp.json()["error"]
    # The accounts page shows the saved account; compose now renders.
    assert client.get("/mail/compose").status_code == 200


# ---- 2026-11-28 trash bug: reconcile guard + send-path UID ----

from datetime import datetime  # noqa: E402

from app.services import mail_send, mail_sync  # noqa: E402
from app.services.imap_client import ImapError  # noqa: E402
from app.services.mail_sync import save_credentials  # noqa: E402


class FakeSyncConn:
    """imaplib stand-in for sync_imap_account: no new mail, one folder."""

    def status(self, mailbox, names):
        return "OK", [b'"INBOX" (UIDVALIDITY 123)']

    def select(self, mailbox):
        return "OK", [b"1"]

    def uid(self, command, *args):
        return "OK", [b""]

    def logout(self):
        return "OK", [b""]


def _sync_monkeypatch(monkeypatch, flags_fn):
    monkeypatch.setattr(
        mail_sync.imap_client, "list_folders",
        lambda creds: [{"flags": [], "name": "INBOX"}],
    )
    monkeypatch.setattr(
        mail_sync.imap_client, "open_connection", lambda creds: FakeSyncConn()
    )
    monkeypatch.setattr(mail_sync.imap_client, "fetch_all_flags", flags_fn)


def _sync_account_with_messages(db):
    account = _account(db, "sales@gnker.com")
    save_credentials(db, account, {"email": "sales@gnker.com"})
    kept = Message(
        account_id=account.id, provider_id="INBOX:1", folder="INBOX",
        direction=MessageDirection.INCOMING,
        subject="keep", sender="a@x", is_read=False, is_deleted=False,
    )
    gone = Message(
        account_id=account.id, provider_id="INBOX:2", folder="INBOX",
        direction=MessageDirection.INCOMING,
        subject="gone", sender="a@x", is_read=True, is_deleted=False,
    )
    db.add_all([kept, gone])
    db.commit()
    return account, kept, gone


def test_sync_imap_skips_delete_reconcile_when_flags_fetch_fails(monkeypatch):
    """Empty/failed flags fetch must not mark everything deleted."""
    db = SessionLocal()
    account, kept, gone = _sync_account_with_messages(db)

    def _raise(conn, folder):
        raise ImapError("文件夹 INBOX 有 2 封信，但 FLAGS 拉取返回为空，已跳过删除对账")

    _sync_monkeypatch(monkeypatch, _raise)
    result = mail_sync.sync_imap_account(db, account)
    assert result["ok"] is True
    assert result["warnings"]
    db.refresh(kept)
    db.refresh(gone)
    assert kept.is_deleted is False
    assert gone.is_deleted is False
    db.close()


def test_sync_imap_reconcile_marks_only_uids_absent_from_flags(monkeypatch):
    db = SessionLocal()
    account, kept, gone = _sync_account_with_messages(db)
    _sync_monkeypatch(monkeypatch, lambda conn, folder: {1: {"\\Seen"}})
    result = mail_sync.sync_imap_account(db, account)
    assert result["ok"] is True
    assert result["warnings"] == []
    db.refresh(kept)
    db.refresh(gone)
    assert kept.is_deleted is False
    assert kept.is_read is True  # \Seen on the server
    assert gone.is_deleted is True
    db.close()


def test_sync_imap_empty_flags_means_empty_folder(monkeypatch):
    """A genuinely empty folder ({} flags) still deletes local rows."""
    db = SessionLocal()
    account, kept, gone = _sync_account_with_messages(db)
    _sync_monkeypatch(monkeypatch, lambda conn, folder: {})
    mail_sync.sync_imap_account(db, account)
    db.refresh(kept)
    db.refresh(gone)
    assert kept.is_deleted is True
    assert gone.is_deleted is True
    db.close()


def _send_monkeypatch(monkeypatch, found_uid):
    monkeypatch.setattr(
        mail_send.imap_client, "list_folders",
        lambda creds: [{"flags": ["\\Sent"], "name": "Sent Messages"}],
    )
    monkeypatch.setattr(
        mail_send.imap_client, "send_and_append",
        lambda creds, msg, folder: None,
    )
    monkeypatch.setattr(mail_send, "_find_sent_uid", lambda c, f, m: found_uid)


def test_send_mail_imap_stores_server_uid(monkeypatch):
    """Appended copy gets a real folder:uid provider_id, not a bare
    Message-ID (which can never reconcile and duplicates on next sync)."""
    db = SessionLocal()
    account = _account(db, "sales@gnker.com")
    save_credentials(db, account, {"email": "sales@gnker.com"})
    _send_monkeypatch(monkeypatch, 7)
    sent = mail_send.send_mail(db, account, ["buyer@example.com"], [], "Hi", "body")
    assert sent.provider_id == "Sent Messages:7"
    assert db.query(Message).count() == 1
    db.close()


def test_send_mail_imap_falls_back_to_message_id(monkeypatch):
    db = SessionLocal()
    account = _account(db, "sales@gnker.com")
    save_credentials(db, account, {"email": "sales@gnker.com"})
    _send_monkeypatch(monkeypatch, None)
    sent = mail_send.send_mail(db, account, ["buyer@example.com"], [], "Hi", "body")
    assert sent.provider_id == sent.message_id_header
    assert sent.provider_id.startswith("<")
    db.close()


def test_send_mail_imap_updates_row_sync_already_created(monkeypatch):
    """A sync that picked up the appended copy first must not leave a
    duplicate row with the same provider_id."""
    db = SessionLocal()
    account = _account(db, "sales@gnker.com")
    save_credentials(db, account, {"email": "sales@gnker.com"})
    synced = Message(
        account_id=account.id, provider_id="Sent Messages:7", folder="Sent",
        direction=MessageDirection.OUTGOING,
        subject="old", sender="sales@gnker.com", recipients="buyer@example.com",
        is_read=True, is_deleted=False,
        message_id_header="<rewritten+local@gnker.com>",
    )
    db.add(synced)
    db.commit()
    _send_monkeypatch(monkeypatch, 7)
    sent = mail_send.send_mail(db, account, ["buyer@example.com"], [], "New subject", "body")
    assert sent.id == synced.id
    assert sent.subject == "New subject"
    assert db.query(Message).count() == 1
    db.close()


# ---- Mail page defaults, sidebar badge, Shanghai time ----

def test_mail_page_defaults_to_sales_account(client):
    db = SessionLocal()
    _account(db, "dsarewkopmn@gmail.com")
    _account(db, "sales@gnker.com")
    db.close()
    resp = client.get("/mail")
    assert resp.status_code == 200
    assert 'value="2" selected' in resp.text
    assert 'value="1" selected' not in resp.text


def test_sidebar_mail_badge_counts_unread_inbox(client):
    db = SessionLocal()
    account = _account(db, "sales@gnker.com")
    db.add_all([
        Message(account_id=account.id, provider_id="INBOX:1", folder="INBOX",
                direction=MessageDirection.INCOMING,
                subject="unread", sender="a@x", is_read=False, is_deleted=False),
        Message(account_id=account.id, provider_id="INBOX:2", folder="INBOX",
                direction=MessageDirection.INCOMING,
                subject="read", sender="a@x", is_read=True, is_deleted=False),
        Message(account_id=account.id, provider_id="INBOX:3", folder="INBOX",
                direction=MessageDirection.INCOMING,
                subject="deleted-unread", sender="a@x", is_read=False, is_deleted=True),
    ])
    db.commit()
    db.close()
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    assert 'nav-badge">1</span>' in resp.text
    # No badge at all when nothing is unread.
    db = SessionLocal()
    db.query(Message).delete()
    db.commit()
    db.close()
    resp = client.get("/dashboard")
    assert 'nav-badge">1</span>' not in resp.text


def test_mail_page_shows_unread_row_and_pill(client):
    db = SessionLocal()
    account = _account(db, "sales@gnker.com")
    db.add(Message(
        account_id=account.id, provider_id="INBOX:1", folder="INBOX",
        direction=MessageDirection.INCOMING,
        subject="unread one", sender="a@x", is_read=False, is_deleted=False,
        received_at=datetime(2026, 11, 28, 14, 0, 0),
    ))
    db.commit()
    db.close()
    resp = client.get("/mail")
    assert resp.status_code == 200
    assert "row-unread" in resp.text
    assert "badge-unread" in resp.text
    assert "1 封未读" in resp.text
    # Message time is stored naive UTC, shown as Shanghai time.
    assert "22:00" in resp.text
    assert "14:00" not in resp.text


def test_last_sync_shows_shanghai_time(client):
    db = SessionLocal()
    account = _account(db, "sales@gnker.com")
    account.last_sync_at = datetime(2026, 11, 28, 14, 51, 7)  # naive UTC
    db.add(account)
    db.commit()
    db.close()
    resp = client.get("/mail")
    assert resp.status_code == 200
    assert "上次同步 11-28 22:51" in resp.text
    assert "14:51" not in resp.text


def test_shanghai_filter_converts_naive_utc():
    from app.rendering import _to_shanghai

    assert _to_shanghai(datetime(2026, 11, 28, 14, 51, 7)) == "11-28 22:51"
    assert _to_shanghai(datetime(2026, 11, 28, 14, 51, 7), "%Y-%m-%d %H:%M") == "2026-11-28 22:51"
    assert _to_shanghai(None) == ""
