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
