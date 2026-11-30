"""Mail sync dedup hardening — worker restart-loop fix (2026-12-01).

Production fault: gnker-crm-worker restarted in a loop. A Gmail history
sync listed one message twice in a single batch (the Tory Burch
Foundation webinar mail to dsarewkopmn@gmail.com, provider id
1a22dd52dd3fe301); with autoflush=False the second _upsert_message
could not see the first call's pending INSERT, so the batch-end
commit raised UniqueViolation on uq_message_account_provider. The
worker's per-account error handler then committed on the failed
session (PendingRollbackError) and the exception escaped to main(),
killing the process — Docker restarted it into the same crash, because
the row was never committed and the historyId never advanced.
"""

from app.database import SessionLocal
from app.models import MailAccount, MailProvider, Message, MessageDirection
from app.services import mail_parse, mail_sync
from app.services.mail_sync import _upsert_message

RAW_TORY = b"""From: Tory Burch Foundation <hello@toryburchfoundation.org>
To: dsarewkopmn@gmail.com
Subject: You're invited: Tory Burch Foundation webinar
Message-ID: <tory-webinar-1@toryburchfoundation.org>
Date: Mon, 30 Nov 2026 19:01:00 +0800
Content-Type: text/plain; charset="utf-8"

Join our webinar.
"""

RAW_SECOND = b"""From: Someone <someone@example.com>
To: dsarewkopmn@gmail.com
Subject: Second message
Message-ID: <second-1@example.com>
Date: Mon, 30 Nov 2026 19:02:00 +0800
Content-Type: text/plain; charset="utf-8"

Hello again.
"""

RAW_A = b"""From: Alice <alice@example.com>
To: bob@acme.test
Subject: First
Message-ID: <m1@example.com>
Date: Mon, 30 Nov 2026 10:00:00 +0800
Content-Type: text/plain; charset="utf-8"

First.
"""

RAW_B = b"""From: Bob <bob@acme.test>
To: alice@example.com
Subject: Second
Message-ID: <m2@example.com>
Date: Mon, 30 Nov 2026 11:00:00 +0800
Content-Type: text/plain; charset="utf-8"

Second.
"""


def _account(db, email="sales@example.com", provider=MailProvider.IMAP_SMTP):
    account = MailAccount(
        name="Sales",
        provider=provider,
        email=email,
        can_send=True,
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    return account


# ---- Reproduction: same provider id twice in one batch ----

def test_same_provider_id_twice_in_one_batch_is_noop():
    """Production crash: one Gmail id listed twice, no commit between."""
    db = SessionLocal()
    account = _account(db)
    parsed = mail_parse.parse_mime(RAW_TORY)
    _upsert_message(
        db, account, parsed, "1a22dd52dd3fe301", "INBOX",
        MessageDirection.INCOMING, False,
    )
    # Second listing of the same message, same batch, no commit yet.
    _upsert_message(
        db, account, parsed, "1a22dd52dd3fe301", "INBOX",
        MessageDirection.INCOMING, False,
    )
    db.commit()  # must not raise UniqueViolation
    rows = db.query(Message).filter(Message.account_id == account.id).all()
    assert len(rows) == 1
    assert rows[0].provider_id == "1a22dd52dd3fe301"
    assert rows[0].subject == "You're invited: Tory Burch Foundation webinar"
    # A later message in the same batch still lands.
    parsed2 = mail_parse.parse_mime(RAW_SECOND)
    _upsert_message(
        db, account, parsed2, "1a22dd52dd3fe302", "INBOX",
        MessageDirection.INCOMING, False,
    )
    db.commit()
    rows = db.query(Message).filter(Message.account_id == account.id).all()
    assert len(rows) == 2
    db.close()


def test_gmail_history_duplicate_listing_is_noop(monkeypatch):
    """End-to-end repro: history lists the same gid twice."""
    db = SessionLocal()
    account = _account(db, "dsarewkopmn@gmail.com", MailProvider.GMAIL)
    account.gmail_history_id = "100"
    mail_sync.save_credentials(
        db, account, {"access_token": "tok", "expires_at": 9999999999}
    )
    db.commit()

    def _history(access, start_history_id, page_token=None):
        return {
            "history": [
                {"messagesAdded": [{"message": {"id": "1a22dd52dd3fe301"}}]},
                {"messagesAdded": [{"message": {"id": "1a22dd52dd3fe301"}}]},
            ],
            "historyId": "102",
        }

    def _get_raw(access, message_id):
        return {
            "raw": RAW_TORY,
            "history_id": "101",
            "label_ids": ["INBOX"],
            "thread_id": "thread-1",
        }

    monkeypatch.setattr(mail_sync.gmail_api, "history_list", _history)
    monkeypatch.setattr(mail_sync.gmail_api, "get_message_raw", _get_raw)
    result = mail_sync.sync_gmail_account(db, account)
    assert result["ok"] is True
    assert account.gmail_history_id == "102"
    assert account.last_sync_error == ""
    rows = db.query(Message).filter(Message.account_id == account.id).all()
    assert len(rows) == 1
    assert rows[0].provider_id == "1a22dd52dd3fe301"
    db.close()


def test_imap_duplicate_uid_in_one_batch_is_noop(monkeypatch):
    """IMAP path: the same UID listed twice in one search result."""
    db = SessionLocal()
    account = _account(db, "sales@gnker.com")
    mail_sync.save_credentials(db, account, {"email": "sales@gnker.com"})
    db.commit()

    monkeypatch.setattr(
        mail_sync.imap_client, "list_folders",
        lambda creds: [{"flags": [], "name": "INBOX"}],
    )
    monkeypatch.setattr(
        mail_sync.imap_client, "open_connection", lambda creds: object()
    )
    monkeypatch.setattr(
        mail_sync.imap_client, "folder_uidvalidity", lambda conn, folder: 123
    )
    monkeypatch.setattr(
        mail_sync.imap_client, "search_uids", lambda conn, folder, criteria: [5, 5]
    )
    monkeypatch.setattr(
        mail_sync.imap_client, "fetch_message",
        lambda conn, folder, uid: (RAW_TORY, set()),
    )
    monkeypatch.setattr(
        mail_sync.imap_client, "fetch_all_flags", lambda conn, folder: {5: set()}
    )
    result = mail_sync.sync_imap_account(db, account)
    assert result["ok"] is True
    rows = db.query(Message).filter(Message.account_id == account.id).all()
    assert len(rows) == 1
    assert rows[0].provider_id == "INBOX:5"
    db.close()


# ---- "Moved folders" reassignment must not collide ----

def test_moved_folders_reassignment_collision_is_skipped():
    """Reassigning a row onto a provider id another row owns: refuse."""
    db = SessionLocal()
    account = _account(db)
    row_a = Message(
        account_id=account.id, provider_id="INBOX:1",
        message_id_header="<m1@example.com>",
        direction=MessageDirection.INCOMING, subject="a", sender="a@x",
    )
    row_b = Message(
        account_id=account.id, provider_id="Trash:5",
        message_id_header="<m2@example.com>",
        direction=MessageDirection.INCOMING, subject="b", sender="b@x",
    )
    db.add_all([row_a, row_b])
    db.commit()
    assert mail_sync._try_reassign_provider_id(db, account, row_a, "Trash:5") is False
    assert row_a.provider_id == "INBOX:1"
    # A free target still works.
    assert mail_sync._try_reassign_provider_id(db, account, row_a, "Trash:9") is True
    assert row_a.provider_id == "Trash:9"
    db.close()


def test_upsert_collision_via_moved_message_does_not_raise():
    """A message claiming a provider id another row already owns: no crash,
    no duplicate row, the original rows stay intact."""
    db = SessionLocal()
    account = _account(db)
    parsed_a = mail_parse.parse_mime(RAW_A)
    _upsert_message(
        db, account, parsed_a, "INBOX:1", "INBOX",
        MessageDirection.INCOMING, False,
    )
    db.commit()
    # A different message lands on Trash:5 first in this batch...
    parsed_b = mail_parse.parse_mime(RAW_B)
    _upsert_message(
        db, account, parsed_b, "Trash:5", "Trash",
        MessageDirection.INCOMING, False,
    )
    # ...then the first message is seen again claiming Trash:5.
    _upsert_message(
        db, account, parsed_a, "Trash:5", "Trash",
        MessageDirection.INCOMING, False,
    )
    db.commit()  # must not raise UniqueViolation
    rows = db.query(Message).filter(Message.account_id == account.id).all()
    assert len(rows) == 2
    by_msgid = {r.message_id_header: r for r in rows}
    assert by_msgid["<m1@example.com>"].provider_id == "INBOX:1"
    assert by_msgid["<m2@example.com>"].provider_id == "Trash:5"
    db.close()


# ---- Worker: one bad account must not kill the cycle or the process ----

def _connected_account(db, email):
    account = MailAccount(
        name="Live",
        provider=MailProvider.IMAP_SMTP,
        email=email,
        can_send=True,
        credentials_encrypted="x",
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    return account


def test_sync_all_once_records_error_and_continues(monkeypatch):
    from app import worker as worker_module

    db = SessionLocal()
    bad = _connected_account(db, "bad@example.com")
    bad_id = bad.id
    good = _connected_account(db, "good@example.com")
    db.close()
    calls = []

    def _fake_sync(db, account):
        if account.email == "bad@example.com":
            raise RuntimeError("provider exploded")
        calls.append(account.email)
        return {"ok": True}

    monkeypatch.setattr(worker_module, "sync_account", _fake_sync)
    worker_module.sync_all_once()  # must not raise
    assert calls == ["good@example.com"]
    db = SessionLocal()
    bad_row = db.query(MailAccount).filter(MailAccount.id == bad_id).first()
    assert bad_row.last_sync_error != ""
    assert "provider exploded" in bad_row.last_sync_error
    db.close()


def test_sync_all_once_survives_failed_session_state(monkeypatch):
    """Production chain: UniqueViolation leaves the session failed, then
    the error handler's own commit raised PendingRollbackError and the
    process died. The handler must roll back first."""
    from app import worker as worker_module

    db = SessionLocal()
    bad = _connected_account(db, "bad@example.com")
    bad_id = bad.id
    good = _connected_account(db, "good@example.com")
    db.add(Message(
        account_id=bad_id, provider_id="dup:1",
        direction=MessageDirection.INCOMING, subject="existing", sender="a@x",
    ))
    db.commit()
    db.close()
    calls = []

    def _fail_with_dirty_session(db, account):
        if account.email == "bad@example.com":
            # Duplicate INSERT + flush: IntegrityError, session now broken.
            db.add(Message(
                account_id=account.id, provider_id="dup:1",
                direction=MessageDirection.INCOMING, subject="boom", sender="a@x",
            ))
            db.flush()
        else:
            calls.append(account.email)
            return {"ok": True}

    monkeypatch.setattr(worker_module, "sync_account", _fail_with_dirty_session)
    worker_module.sync_all_once()  # must not raise, must not die
    assert calls == ["good@example.com"]
    db = SessionLocal()
    bad_row = db.query(MailAccount).filter(MailAccount.id == bad_id).first()
    assert bad_row.last_sync_error != ""
    # The failed duplicate never landed.
    rows = db.query(Message).filter(
        Message.account_id == bad_id, Message.provider_id == "dup:1"
    ).all()
    assert len(rows) == 1
    assert rows[0].subject == "existing"
    db.close()


def test_sync_all_once_never_raises_on_single_account_failure(monkeypatch):
    from app import worker as worker_module

    db = SessionLocal()
    only = _connected_account(db, "only@example.com")
    only_id = only.id
    db.close()

    def _always_fail(db, account):
        raise RuntimeError("boom")

    monkeypatch.setattr(worker_module, "sync_account", _always_fail)
    worker_module.sync_all_once()  # must not raise
    db = SessionLocal()
    row = db.query(MailAccount).filter(MailAccount.id == only_id).first()
    assert row.last_sync_error != ""
    db.close()
