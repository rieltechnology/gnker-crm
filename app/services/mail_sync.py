"""Mail sync: Gmail (history.list incremental, full-list fallback) and
IMAP (per-folder UID tracking), plus read/trash propagation back to the
provider.

Dedup is by (account, provider_id); when a message moves folders on the
provider (e.g. into Trash) the Message-ID header matches it back to the
same local row instead of creating a duplicate.
"""

import json
import time
from datetime import datetime, timezone
from email.utils import getaddresses
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from app.models import Company, MailAccount, MailProvider, Message, MessageDirection, Person
from app.services import gmail as gmail_api
from app.services import imap_client
from app.services.crypto import decrypt_str, encrypt_str
from app.services.mail_parse import parse_mime, thread_key


# ---- Credentials ----

def get_credentials(account: MailAccount) -> dict:
    if not account.credentials_encrypted:
        return {}
    try:
        return json.loads(decrypt_str(account.credentials_encrypted))
    except (ValueError, TypeError):
        return {}


def save_credentials(db: Session, account: MailAccount, creds: dict) -> None:
    account.credentials_encrypted = encrypt_str(json.dumps(creds))
    db.add(account)


# ---- Matching mail to CRM records ----

def _domain_of(address: str) -> str:
    address = (address or "").strip().lower()
    if "@" in address:
        return address.split("@", 1)[1]
    return ""


def _website_domain(website: str) -> str:
    website = (website or "").strip()
    if not website:
        return ""
    if "://" not in website:
        website = "https://" + website
    host = urlparse(website).hostname or ""
    return host[4:] if host.startswith("www.") else host


def match_company_person(db: Session, addresses: list[str]) -> tuple[int | None, int | None]:
    """Best-guess link: exact person email first, then company domain."""
    emails = [a for a in addresses if "@" in a]
    for addr in emails:
        person = (
            db.query(Person)
            .filter(Person.email.ilike(addr))
            .first()
        )
        if person is not None:
            return person.company_id, person.id
    for addr in emails:
        domain = _domain_of(addr)
        if not domain:
            continue
        for company in db.query(Company).all():
            if _website_domain(company.website) and _website_domain(company.website) == domain:
                return company.id, None
    return None, None


def _addresses_from_headers(parsed: dict) -> list[str]:
    addrs = []
    for header in (parsed.get("sender", ""), parsed.get("recipients", ""), parsed.get("cc", "")):
        addrs.extend(email for _, email in getaddresses([header]) if email)
    return addrs


# ---- Upsert ----

def _try_reassign_provider_id(
    db: Session, account: MailAccount, msg: Message, provider_id: str
) -> bool:
    """Move a message row to a new provider id ("moved folders").

    Returns False — and changes nothing — when another row already owns
    (account, provider_id): a blind reassignment would violate
    uq_message_account_provider. Callers treat False as "skip this
    message", never as an error.
    """
    conflict = (
        db.query(Message)
        .filter(
            Message.account_id == account.id,
            Message.provider_id == provider_id,
        )
        .first()
    )
    if conflict is not None and conflict.id != msg.id:
        return False
    msg.provider_id = provider_id
    return True


def _upsert_message(
    db: Session,
    account: MailAccount,
    parsed: dict,
    provider_id: str,
    folder: str,
    direction: MessageDirection,
    is_read: bool,
    thread_id: str = "",
) -> Message:
    # Flush pending work from earlier in this batch FIRST: the session
    # runs with autoflush=False, so without this the lookups below are
    # blind to rows inserted earlier in the same sync. A message the
    # provider lists twice in one batch (e.g. twice in one Gmail
    # history page) would then INSERT twice and violate
    # uq_message_account_provider at the batch-end commit — the
    # 2026-12-01 worker restart loop.
    db.flush()
    msg = (
        db.query(Message)
        .filter(Message.account_id == account.id, Message.provider_id == provider_id)
        .first()
    )
    if msg is None and parsed.get("message_id"):
        msg = (
            db.query(Message)
            .filter(
                Message.account_id == account.id,
                Message.message_id_header == parsed["message_id"],
            )
            .first()
        )
        if msg is not None and msg.provider_id != provider_id:
            # Moved folders on the provider — but only when no other
            # row already owns the target provider id. A colliding
            # reassignment is skipped outright: the message is already
            # represented in the DB under that provider id, so
            # skipping loses nothing and never raises.
            if not _try_reassign_provider_id(db, account, msg, provider_id):
                return msg
    company_id, person_id = match_company_person(db, _addresses_from_headers(parsed))
    received_at = parsed.get("date")
    if received_at is not None:
        # Store naive UTC: SQLite returns naive datetimes, and the rest
        # of the app uses naive UTC everywhere.
        received_at = received_at.astimezone(timezone.utc).replace(tzinfo=None)
    if msg is None:
        msg = Message(
            site_id=getattr(account, "site_id", 1) or 1,
            account_id=account.id,
            provider_id=provider_id,
            direction=direction,
            subject=parsed.get("subject", "")[:500],
            sender=parsed.get("sender", "")[:255],
            recipients=parsed.get("recipients", "")[:1000],
            cc=parsed.get("cc", "")[:1000],
            body_text=parsed.get("body_text", ""),
            body_html=parsed.get("body_html", ""),
            folder=folder,
            is_read=is_read,
            is_deleted=False,
            thread_id=thread_id or thread_key(parsed),
            message_id_header=parsed.get("message_id", "")[:255],
            in_reply_to=parsed.get("in_reply_to", "")[:255],
            references_header=" ".join(parsed.get("references", []))[:2000],
            attachments_json=json.dumps(parsed.get("attachments", []), ensure_ascii=False),
            company_id=company_id,
            person_id=person_id,
            received_at=received_at,
        )
        db.add(msg)
        # Web-chat offline continuity: a reply to a [WC-<id>] email
        # threads back into that chat conversation (new messages
        # only, so re-syncs never duplicate).
        if direction == MessageDirection.INCOMING:
            try:
                from app.services.web_chat import ingest_email_reply

                ingest_email_reply(
                    db, parsed.get("subject", ""), parsed.get("body_text", "")
                )
            except Exception:
                pass  # mail sync must never break on the chat hook
    else:
        # Re-sync of a known message: refresh the mutable fields.
        msg.subject = parsed.get("subject", "")[:500]
        msg.sender = parsed.get("sender", "")[:255]
        msg.recipients = parsed.get("recipients", "")[:1000]
        msg.cc = parsed.get("cc", "")[:1000]
        msg.body_text = parsed.get("body_text", "")
        msg.body_html = parsed.get("body_html", "")
        msg.attachments_json = json.dumps(parsed.get("attachments", []), ensure_ascii=False)
        msg.folder = folder
        # Local read state is monotonic: once read in the workbench,
        # a re-sync must never resurrect it as unread (provider
        # write-back is best-effort and may have failed, e.g. Exmail
        # \Seen store rejected). Provider read still propagates.
        msg.is_read = msg.is_read or is_read
        msg.is_deleted = False
        if received_at and (msg.received_at is None or received_at > msg.received_at):
            msg.received_at = received_at
        if company_id is not None and msg.company_id is None:
            msg.company_id = company_id
            msg.person_id = person_id
        db.add(msg)
    return msg


# ---- Gmail ----

def _gmail_access_token(db: Session, account: MailAccount, creds: dict) -> str:
    """Return a valid access token, refreshing (and saving) when needed."""
    expires_at = int(creds.get("expires_at") or 0)
    if creds.get("access_token") and expires_at > int(time.time()) + 60:
        return creds["access_token"]
    if not creds.get("refresh_token"):
        raise gmail_api.GmailApiError("Gmail 账号没有 refresh token，请重新连接账号")
    refreshed = gmail_api.refresh_access_token(creds["refresh_token"])
    creds["access_token"] = refreshed["access_token"]
    creds["expires_at"] = refreshed["expires_at"]
    save_credentials(db, account, creds)
    db.commit()
    return creds["access_token"]


def _gmail_folder(label_ids: list[str]) -> str:
    if "TRASH" in label_ids:
        return "Trash"
    if "SENT" in label_ids:
        return "Sent"
    if "SPAM" in label_ids:
        return "Spam"
    return "INBOX"


def _gmail_fetch_and_store(db: Session, account: MailAccount, access: str, gmail_id: str) -> str:
    """Fetch one Gmail message and upsert it. Returns its historyId."""
    data = gmail_api.get_message_raw(access, gmail_id)
    parsed = parse_mime(data["raw"])
    labels = data.get("label_ids", [])
    direction = (
        MessageDirection.OUTGOING
        if "SENT" in labels
        else MessageDirection.INCOMING
    )
    _upsert_message(
        db,
        account,
        parsed,
        provider_id=gmail_id,
        folder=_gmail_folder(labels),
        direction=direction,
        is_read="UNREAD" not in labels,
        thread_id=data.get("thread_id", ""),
    )
    return data.get("history_id", "")


def _gmail_full_list(db: Session, account: MailAccount, access: str) -> str:
    """List-based sync (also the fallback when historyId is stale).

    Walks INBOX / SENT / TRASH newest-first and stops a label's paging
    once a message id already in the DB is seen. Returns the largest
    historyId seen, or "" when nothing was fetched.
    """
    max_history = ""
    known = {
        row[0]
        for row in db.query(Message.provider_id)
        .filter(Message.account_id == account.id)
        .all()
    }
    for label in ("INBOX", "SENT", "TRASH"):
        page_token = None
        while True:
            page = gmail_api.list_messages(access, [label], page_token=page_token)
            for item in page.get("messages", []):
                gid = item["id"]
                if gid in known:
                    page_token = None
                    break
                history = _gmail_fetch_and_store(db, account, access, gid)
                known.add(gid)
                if history and (not max_history or history > max_history):
                    max_history = history
            else:
                page_token = page.get("nextPageToken")
                if not page_token:
                    break
                continue
            break
    return max_history


def sync_gmail_account(db: Session, account: MailAccount) -> dict:
    creds = get_credentials(account)
    access = _gmail_access_token(db, account, creds)
    history_id = account.gmail_history_id or ""
    new_history_id = history_id
    try:
        if history_id:
            page_token = None
            while True:
                page = gmail_api.history_list(access, history_id, page_token=page_token)
                for record in page.get("history", []):
                    for added in record.get("messagesAdded", []):
                        gid = added["message"]["id"]
                        history = _gmail_fetch_and_store(db, account, access, gid)
                        if history and (not new_history_id or history > new_history_id):
                            new_history_id = history
                    for deleted in record.get("messagesDeleted", []):
                        gid = deleted["message"]["id"]
                        msg = (
                            db.query(Message)
                            .filter(Message.account_id == account.id, Message.provider_id == gid)
                            .first()
                        )
                        if msg is not None:
                            msg.is_deleted = True
                            db.add(msg)
                    # labelsAdded UNREAD is deliberately NOT applied:
                    # local read state wins (see _upsert_message). A
                    # message read in the workbench whose provider
                    # write-back failed would otherwise flip back to
                    # unread on every sync. Marking unread externally
                    # in Gmail therefore does not re-unread it here;
                    # the workbench's own 标为未读 still works locally.
                    pass
                    for changed in record.get("labelsRemoved", []):
                        if "UNREAD" not in changed.get("labelIds", []):
                            continue
                        gid = changed["message"]["id"]
                        msg = (
                            db.query(Message)
                            .filter(Message.account_id == account.id, Message.provider_id == gid)
                            .first()
                        )
                        if msg is not None:
                            msg.is_read = True
                            db.add(msg)
                if page.get("historyId"):
                    new_history_id = page["historyId"]
                page_token = page.get("nextPageToken")
                if not page_token:
                    break
        else:
            new_history_id = _gmail_full_list(db, account, access)
    except gmail_api.GmailApiError as e:
        if e.status == 404 and history_id:
            # historyId expired — fall back to a full list.
            new_history_id = _gmail_full_list(db, account, access)
        else:
            raise
    account.gmail_history_id = new_history_id or ""
    account.last_sync_at = datetime.utcnow()
    account.last_sync_error = ""
    db.add(account)
    db.commit()
    return {"ok": True, "history_id": account.gmail_history_id}


# ---- IMAP ----

def sync_imap_account(db: Session, account: MailAccount) -> dict:
    creds = get_credentials(account)
    if not creds:
        raise imap_client.ImapError("账号没有保存的 IMAP 凭据，请重新连接")
    warnings: list[str] = []
    folders = imap_client.pick_folders(imap_client.list_folders(creds))
    conn = imap_client.open_connection(creds)
    try:
        try:
            state = json.loads(account.sync_state or "{}")
        except ValueError:
            state = {}
        for role, folder in folders.items():
            uidvalidity = imap_client.folder_uidvalidity(conn, folder)
            saved = state.get(folder, {})
            if saved.get("uidvalidity") != uidvalidity:
                saved = {"uidvalidity": uidvalidity, "last_uid": 0}
                state[folder] = saved
            last_uid = int(saved.get("last_uid") or 0)
            new_uids = imap_client.search_uids(conn, folder, f"UID {last_uid + 1}:*")
            for uid in sorted(new_uids):
                raw, flags = imap_client.fetch_message(conn, folder, uid)
                parsed = parse_mime(raw)
                direction = (
                    MessageDirection.OUTGOING
                    if role == "Sent"
                    else MessageDirection.INCOMING
                )
                _upsert_message(
                    db,
                    account,
                    parsed,
                    provider_id=f"{folder}:{uid}",
                    folder=role,
                    direction=direction,
                    is_read="\\Seen" in flags,
                )
            if new_uids:
                saved["last_uid"] = max(new_uids)
            # Flags refresh + provider-side deletions. A failed flags
            # fetch must NEVER read as "everything deleted": skip this
            # folder's delete reconciliation, warn, and let the next
            # cycle retry. (2026-11-28: fetch_all_flags returned {} on
            # Exmail and mass-marked 270 messages deleted.)
            try:
                flags_by_uid = imap_client.fetch_all_flags(conn, folder)
            except imap_client.ImapError as e:
                warning = f"{account.email} {folder}：删除对账已跳过（{e}）"
                warnings.append(warning)
                print(f"[worker] {warning}", flush=True)
                continue
            local = (
                db.query(Message)
                .filter(
                    Message.account_id == account.id,
                    Message.folder == role,
                    Message.is_deleted == False,  # noqa: E712
                )
                .all()
            )
            for msg in local:
                if not msg.provider_id or ":" not in msg.provider_id:
                    continue
                try:
                    uid = int(msg.provider_id.rsplit(":", 1)[1])
                except ValueError:
                    continue
                if uid not in flags_by_uid:
                    msg.is_deleted = True
                    db.add(msg)
                else:
                    seen = "\\Seen" in flags_by_uid[uid]
                    # Monotonic local read: provider \Seen propagates
                    # to read, but a missing \Seen never resurrects a
                    # locally-read message as unread.
                    if seen and not msg.is_read:
                        msg.is_read = True
                        db.add(msg)
        account.sync_state = json.dumps(state)
        account.last_sync_at = datetime.utcnow()
        account.last_sync_error = ""
        db.add(account)
        db.commit()
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return {"ok": True, "warnings": warnings}


# ---- Dispatcher + provider write-back ----

def sync_account(db: Session, account: MailAccount) -> dict:
    if account.provider == MailProvider.GMAIL:
        return sync_gmail_account(db, account)
    return sync_imap_account(db, account)


def mark_message_read(db: Session, account: MailAccount, message: Message, read: bool) -> None:
    """Mark read/unread in the app and on the provider."""
    message.is_read = read
    db.add(message)
    db.commit()
    try:
        if account.provider == MailProvider.GMAIL:
            creds = get_credentials(account)
            access = _gmail_access_token(db, account, creds)
            if read:
                gmail_api.modify_message(access, message.provider_id, [], ["UNREAD"])
            else:
                gmail_api.modify_message(access, message.provider_id, ["UNREAD"], [])
        else:
            creds = get_credentials(account)
            conn = imap_client.open_connection(creds)
            try:
                folder, _, uid = (message.provider_id or "").rpartition(":")
                if folder and uid.isdigit():
                    imap_client.mark_seen(conn, folder, int(uid), read)
            finally:
                try:
                    conn.logout()
                except Exception:
                    pass
    except Exception:
        # Provider write-back is best-effort; the local state already stands.
        pass


def mark_all_read(db: Session, account: MailAccount) -> dict:
    """Mark every unread, non-deleted message of one account as read.

    Local state first (bulk update + commit), then best-effort provider
    write-back: Gmail batchModify (one call per 1000 ids, UNREAD
    removed), IMAP one connection with one UID STORE per folder.
    Provider failures never roll back the local state — the return
    dict reports them instead: {"marked": n, "provider_ok": bool,
    "provider_error": str}.
    """
    unread = (
        db.query(Message)
        .filter(
            Message.account_id == account.id,
            Message.is_read == False,  # noqa: E712
            Message.is_deleted == False,  # noqa: E712
        )
        .all()
    )
    if not unread:
        return {"marked": 0, "provider_ok": True, "provider_error": ""}
    for msg in unread:
        msg.is_read = True
        db.add(msg)
    db.commit()
    provider_ok = True
    provider_error = ""
    try:
        if account.provider == MailProvider.GMAIL:
            creds = get_credentials(account)
            access = _gmail_access_token(db, account, creds)
            # Skip legacy rows whose provider_id is a bare Message-ID
            # (never a Gmail id) — sending one would fail the batch.
            gids = [m.provider_id for m in unread if m.provider_id and not m.provider_id.startswith("<")]
            for i in range(0, len(gids), 1000):
                gmail_api.batch_modify(access, gids[i:i + 1000], [], ["UNREAD"])
        else:
            creds = get_credentials(account)
            conn = imap_client.open_connection(creds)
            try:
                by_folder: dict[str, list[int]] = {}
                for msg in unread:
                    folder, _, uid = (msg.provider_id or "").rpartition(":")
                    if folder and uid.isdigit():
                        by_folder.setdefault(folder, []).append(int(uid))
                for folder, uids in by_folder.items():
                    imap_client.mark_seen_many(conn, folder, uids)
            finally:
                try:
                    conn.logout()
                except Exception:
                    pass
    except Exception as e:
        provider_ok = False
        provider_error = str(e)[:300]
    return {"marked": len(unread), "provider_ok": provider_ok, "provider_error": provider_error}


def trash_message(db: Session, account: MailAccount, message: Message) -> None:
    """Move to the provider's Trash and mark deleted locally."""
    try:
        if account.provider == MailProvider.GMAIL:
            creds = get_credentials(account)
            access = _gmail_access_token(db, account, creds)
            gmail_api.trash_message(access, message.provider_id)
        else:
            creds = get_credentials(account)
            folders = imap_client.pick_folders(imap_client.list_folders(creds))
            trash_folder = folders.get("Trash")
            if trash_folder:
                conn = imap_client.open_connection(creds)
                try:
                    folder, _, uid = (message.provider_id or "").rpartition(":")
                    if folder and uid.isdigit():
                        new_uid = imap_client.move_to_folder(conn, folder, int(uid), trash_folder)
                        if new_uid is not None:
                            message.provider_id = f"{trash_folder}:{new_uid}"
                finally:
                    try:
                        conn.logout()
                    except Exception:
                        pass
    except Exception:
        pass
    message.folder = "Trash"
    message.is_deleted = True
    db.add(message)
    db.commit()


def restore_message(db: Session, account: MailAccount, message: Message) -> None:
    """Move back to INBOX on the provider and un-delete locally."""
    try:
        if account.provider == MailProvider.GMAIL:
            creds = get_credentials(account)
            access = _gmail_access_token(db, account, creds)
            gmail_api.untrash_message(access, message.provider_id)
        else:
            creds = get_credentials(account)
            conn = imap_client.open_connection(creds)
            try:
                folder, _, uid = (message.provider_id or "").rpartition(":")
                if folder and uid.isdigit():
                    new_uid = imap_client.move_to_folder(conn, folder, int(uid), "INBOX")
                    if new_uid is not None:
                        message.provider_id = f"INBOX:{new_uid}"
            finally:
                try:
                    conn.logout()
                except Exception:
                    pass
    except Exception:
        pass
    message.folder = "INBOX"
    message.is_deleted = False
    db.add(message)
    db.commit()
