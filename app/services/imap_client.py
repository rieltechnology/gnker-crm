"""IMAP / SMTP client for generic mailboxes (Exmail, etc.).

All functions take a plain credentials dict:
  {imap_host, imap_port, imap_ssl, smtp_host, smtp_port, smtp_ssl,
   email, password}
and raise ImapError with a human-readable message on failure. No
credentials are logged.
"""

import imaplib
import re
import smtplib
import socket
from email.message import EmailMessage

TIMEOUT = 20


class ImapError(Exception):
    pass


# Characters that are safe to send bare in an IMAP mailbox argument.
_SAFE_MAILBOX_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-/"
)


def _quote_mailbox(name: str) -> str:
    """Quote a mailbox name for the IMAP wire when needed.

    imaplib sends mailbox arguments verbatim (no quoting), so a name
    with a space — e.g. Exmail's "Sent Messages" — goes out as
    ``STATUS Sent Messages (UIDVALIDITY)`` and the server rejects it
    with ``BAD ... parameters!``. A quoted-string is the correct form
    there; plain ASCII names (INBOX) stay bare.
    """
    if name and all(ch in _SAFE_MAILBOX_CHARS for ch in name):
        return name
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _imap_connect(creds: dict) -> imaplib.IMAP4:
    host = creds.get("imap_host", "")
    port = int(creds.get("imap_port") or 993)
    ssl = bool(creds.get("imap_ssl", True))
    try:
        if ssl:
            conn = imaplib.IMAP4_SSL(host, port, timeout=TIMEOUT)
        else:
            conn = imaplib.IMAP4(host, port, timeout=TIMEOUT)
    except (OSError, socket.timeout) as e:
        raise ImapError(f"连不上 IMAP 服务器 {host}:{port}（{e}）")
    try:
        conn.login(creds.get("email", ""), creds.get("password", ""))
    except imaplib.IMAP4.error as e:
        raise ImapError(f"IMAP 登录失败（{e}）")
    return conn


def _smtp_connect(creds: dict) -> smtplib.SMTP:
    host = creds.get("smtp_host", "")
    port = int(creds.get("smtp_port") or 465)
    ssl = bool(creds.get("smtp_ssl", True))
    try:
        if ssl:
            server = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT)
        else:
            server = smtplib.SMTP(host, port, timeout=TIMEOUT)
            try:
                server.starttls()
            except smtplib.SMTPException:
                pass
        server.login(creds.get("email", ""), creds.get("password", ""))
    except (OSError, socket.timeout, smtplib.SMTPException) as e:
        raise ImapError(f"连不上 SMTP 服务器 {host}:{port}（{e}）")
    return server


def test_connection(creds: dict) -> tuple[bool, str]:
    """Check IMAP login + folder list and SMTP login. Returns (ok, error)."""
    try:
        conn = _imap_connect(creds)
        try:
            typ, _ = conn.list()
            if typ != "OK":
                return False, "IMAP 登录成功，但读取文件夹列表失败"
        finally:
            try:
                conn.logout()
            except Exception:
                pass
        server = _smtp_connect(creds)
        try:
            server.quit()
        except Exception:
            pass
        return True, ""
    except ImapError as e:
        return False, str(e)


def list_folders(creds: dict) -> list[dict]:
    """Return [{flags, name}] for every folder on the server."""
    conn = _imap_connect(creds)
    try:
        typ, data = conn.list()
        if typ != "OK":
            raise ImapError("读取文件夹列表失败")
        folders = []
        for item in data:
            if not item:
                continue
            text = item.decode("utf-8", "replace")
            m = re.match(r'\(([^)]*)\)\s+"[^"]*"\s+(.*)$', text)
            if not m:
                continue
            flags = m.group(1).split()
            name = m.group(2).strip().strip('"')
            folders.append({"flags": flags, "name": name})
        return folders
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def pick_folders(folders: list[dict]) -> dict[str, str]:
    """Map roles to real folder names. Returns {INBOX|Sent|Trash: name}."""
    names = [f["name"] for f in folders]
    picked: dict[str, str] = {}
    if "INBOX" in names:
        picked["INBOX"] = "INBOX"

    def _find(flag: str, candidates: list[str]) -> str | None:
        for f in folders:
            if flag in f["flags"]:
                return f["name"]
        for cand in candidates:
            if cand in names:
                return cand
        return None

    sent = _find("\\Sent", ["Sent", "Sent Items", "已发送", "Sent Messages"])
    if sent:
        picked["Sent"] = sent
    trash = _find("\\Trash", ["Trash", "Deleted Items", "Deleted Messages", "已删除", "垃圾箱"])
    if trash:
        picked["Trash"] = trash
    return picked


def open_connection(creds: dict) -> imaplib.IMAP4:
    return _imap_connect(creds)


def folder_uidvalidity(conn: imaplib.IMAP4, folder: str) -> int | None:
    typ, data = conn.status(_quote_mailbox(folder), "(UIDVALIDITY)")
    if typ != "OK" or not data or not data[0]:
        return None
    m = re.search(rb"UIDVALIDITY\s+(\d+)", data[0])
    return int(m.group(1)) if m else None


def search_uids(conn: imaplib.IMAP4, folder: str, criteria: str) -> list[int]:
    typ, _ = conn.select(_quote_mailbox(folder))
    if typ != "OK":
        raise ImapError(f"打不开文件夹 {folder}")
    typ, data = conn.uid("search", None, criteria)
    if typ != "OK":
        return []
    raw = data[0].decode("ascii", "replace").split() if data and data[0] else []
    return [int(x) for x in raw if x.isdigit()]


def fetch_message(conn: imaplib.IMAP4, folder: str, uid: int) -> tuple[bytes, set[str]]:
    """Return (raw RFC 822 bytes, flags) for one UID."""
    typ, _ = conn.select(_quote_mailbox(folder))
    if typ != "OK":
        raise ImapError(f"打不开文件夹 {folder}")
    typ, data = conn.uid("fetch", str(uid), "(RFC822 FLAGS)")
    if typ != "OK" or not data:
        raise ImapError(f"读取邮件 {uid} 失败")
    raw = b""
    flags: set[str] = set()
    for item in data:
        if isinstance(item, tuple):
            header, payload = item
            if isinstance(payload, bytes):
                raw = payload
            m = re.search(rb"FLAGS \(([^)]*)\)", header if isinstance(header, bytes) else b"")
            if m:
                flags = {f.decode("ascii", "replace") for f in m.group(1).split()}
    return raw, flags


def fetch_all_flags(conn: imaplib.IMAP4, folder: str) -> dict[int, set[str]]:
    """{uid: flags} for every message in the folder (flags only, cheap).

    NOTE: a FLAGS-only FETCH carries no literals, so imaplib returns
    the response lines as plain bytes, not (header, payload) tuples.
    An earlier version read tuples only and always returned {} on
    Exmail — the sync then read that as "everything deleted" and
    mass-marked 270 messages is_deleted (2026-11-28). Both shapes are
    parsed here, and a non-empty folder that yields no flags raises
    instead of returning an empty set: an empty set must never mean
    "all gone".
    """
    typ, data = conn.select(_quote_mailbox(folder))
    if typ != "OK":
        raise ImapError(f"打不开文件夹 {folder}")
    exists = int(data[0]) if data and data[0] and data[0].isdigit() else 0
    typ, data = conn.uid("fetch", "1:*", "(UID FLAGS)")
    if typ != "OK":
        raise ImapError(f"读取文件夹 {folder} 的邮件列表失败")
    result: dict[int, set[str]] = {}
    for item in data or []:
        if isinstance(item, tuple):
            header = item[0] if isinstance(item[0], bytes) else b""
        elif isinstance(item, bytes):
            header = item
        else:
            continue
        m_uid = re.search(rb"UID (\d+)", header)
        m_flags = re.search(rb"FLAGS \(([^)]*)\)", header)
        if m_uid:
            flags = {f.decode("ascii", "replace") for f in m_flags.group(1).split()} if m_flags else set()
            result[int(m_uid.group(1))] = flags
    if exists > 0 and not result:
        raise ImapError(
            f"文件夹 {folder} 有 {exists} 封信，但 FLAGS 拉取返回为空，已跳过删除对账"
        )
    return result


def fetch_message_ids(conn: imaplib.IMAP4, folder: str) -> dict[int, str]:
    """{uid: Message-ID header} for every message in the folder.

    Used by the one-off deleted-mail repair (2026-11-28): rows whose
    provider_id is a bare Message-ID have no UID to reconcile with,
    so they are matched back to the server through this map.
    """
    typ, _ = conn.select(_quote_mailbox(folder))
    if typ != "OK":
        raise ImapError(f"打不开文件夹 {folder}")
    typ, data = conn.uid("fetch", "1:*", "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
    if typ != "OK":
        raise ImapError(f"读取文件夹 {folder} 的 Message-ID 失败")
    result: dict[int, str] = {}
    for item in data or []:
        if not isinstance(item, tuple):
            continue
        header = item[0] if isinstance(item[0], bytes) else b""
        payload = item[1] if len(item) > 1 and isinstance(item[1], bytes) else b""
        m_uid = re.search(rb"UID (\d+)", header)
        m_mid = re.search(rb"Message-ID:\s*(.+)", payload, re.IGNORECASE)
        if m_uid and m_mid:
            result[int(m_uid.group(1))] = m_mid.group(1).decode("utf-8", "replace").strip()
    return result


def find_uid_by_message_id(conn: imaplib.IMAP4, folder: str, message_id: str) -> list[int]:
    """UIDs whose Message-ID header contains message_id (substring).

    IMAP HEADER search is a substring match. That matters because
    Exmail rewrites the Message-ID when a message is appended to Sent
    (it prefixes a token, e.g. ``<4711D834...+<local-id>@gnker.com>``),
    so the locally generated Message-ID only survives as a substring
    of the server copy.
    """
    typ, _ = conn.select(_quote_mailbox(folder))
    if typ != "OK":
        raise ImapError(f"打不开文件夹 {folder}")
    fragment = (message_id or "").strip().strip("<>")
    if not fragment:
        return []
    quoted = '"' + fragment.replace("\\", "\\\\").replace('"', '\\"') + '"'
    typ, data = conn.uid("search", None, "HEADER", "Message-ID", quoted)
    if typ != "OK" or not data or not data[0]:
        return []
    raw = data[0].decode("ascii", "replace").split() if data and data[0] else []
    return [int(x) for x in raw if x.isdigit()]


def mark_seen(conn: imaplib.IMAP4, folder: str, uid: int, seen: bool) -> None:
    typ, _ = conn.select(_quote_mailbox(folder))
    if typ != "OK":
        raise ImapError(f"打不开文件夹 {folder}")
    op = "+FLAGS" if seen else "-FLAGS"
    conn.uid("store", str(uid), op, "(\\Seen)")


def mark_seen_many(conn: imaplib.IMAP4, folder: str, uids) -> int:
    """Mark several UIDs Seen in one folder with a single UID STORE.

    One select + one store for the whole set (mark-all-read), instead
    of a select + store per message.
    """
    uid_list = sorted({int(u) for u in uids})
    if not uid_list:
        return 0
    typ, _ = conn.select(_quote_mailbox(folder))
    if typ != "OK":
        raise ImapError(f"打不开文件夹 {folder}")
    uid_set = ",".join(str(u) for u in uid_list)
    typ, _ = conn.uid("store", uid_set, "+FLAGS", "(\\Seen)")
    if typ != "OK":
        raise ImapError(f"标记已读失败 {folder}")
    return len(uid_list)


def move_to_folder(conn: imaplib.IMAP4, from_folder: str, uid: int, to_folder: str) -> int | None:
    """Move one message; returns the new UID in the target folder (if the
    server reports COPYUID) so the local row can be updated."""
    typ, _ = conn.select(_quote_mailbox(from_folder))
    if typ != "OK":
        raise ImapError(f"打不开文件夹 {from_folder}")
    typ, data = conn.uid("copy", str(uid), _quote_mailbox(to_folder))
    if typ != "OK":
        raise ImapError(f"移动邮件到 {to_folder} 失败")
    new_uid = None
    if data and data[0]:
        m = re.search(rb"COPYUID \d+ \d+ (\d+)", data[0])
        if m:
            new_uid = int(m.group(1))
    conn.uid("store", str(uid), "+FLAGS", "(\\Deleted)")
    conn.expunge()
    return new_uid


def send_and_append(creds: dict, message: EmailMessage, sent_folder: str | None) -> None:
    """Send via SMTP, then append the sent copy to the Sent folder."""
    from_addr = creds.get("email", "")
    to_addrs = [a.strip() for a in (message.get_all("To", []) + message.get_all("Cc", [])) if a.strip()]
    server = _smtp_connect(creds)
    try:
        server.send_message(message, from_addr=from_addr, to_addrs=to_addrs)
    finally:
        try:
            server.quit()
        except Exception:
            pass
    if sent_folder:
        conn = _imap_connect(creds)
        try:
            typ, _ = conn.select(_quote_mailbox(sent_folder))
            if typ == "OK":
                conn.append(_quote_mailbox(sent_folder), "\\Seen", None, message.as_bytes())
        finally:
            try:
                conn.logout()
            except Exception:
                pass
