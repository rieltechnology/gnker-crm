"""MIME parsing and threading helpers for synced mail.

Pure functions over raw message bytes / headers — no network, no DB —
so they are unit-testable with fixture messages.
"""

import email
import email.policy
import email.utils
import re
from datetime import datetime, timezone

SUBJECT_PREFIX_RE = re.compile(r"^(re|fw|fwd)\s*:\s*", re.IGNORECASE)


def normalize_subject(subject: str) -> str:
    """Strip Re:/Fw: prefixes and whitespace for thread grouping."""
    s = (subject or "").strip()
    while True:
        m = SUBJECT_PREFIX_RE.match(s)
        if not m:
            return s
        s = s[m.end():].strip()


def _decode_header(value) -> str:
    if value is None:
        return ""
    return str(value)


def parse_mime(raw: bytes) -> dict:
    """Parse raw RFC 5322 bytes into a plain dict.

    Returns subject, sender, recipients, cc, date (aware datetime or
    None), message_id, in_reply_to, references (list), body_text,
    body_html and attachments [{filename, size, content_type}].
    """
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    body_text = ""
    body_html = ""
    attachments = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disp = (part.get_content_disposition() or "").lower()
        if disp == "attachment" or part.get_filename():
            payload = part.get_payload(decode=True) or b""
            attachments.append(
                {
                    "filename": part.get_filename() or "attachment",
                    "size": len(payload),
                    "content_type": ctype,
                }
            )
            continue
        if ctype == "text/plain" and not body_text:
            try:
                body_text = part.get_content()
            except Exception:
                body_text = ""
        elif ctype == "text/html" and not body_html:
            try:
                body_html = part.get_content()
            except Exception:
                body_html = ""
    date = None
    date_hdr = msg.get("Date")
    if date_hdr:
        try:
            date = email.utils.parsedate_to_datetime(str(date_hdr))
            if date is not None and date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            date = None
    references = []
    refs_hdr = msg.get("References")
    if refs_hdr:
        references = re.findall(r"<[^>]+>", str(refs_hdr))
    return {
        "subject": _decode_header(msg.get("Subject")),
        "sender": _decode_header(msg.get("From")),
        "recipients": _decode_header(msg.get("To")),
        "cc": _decode_header(msg.get("Cc")),
        "date": date,
        "message_id": _decode_header(msg.get("Message-ID")),
        "in_reply_to": _decode_header(msg.get("In-Reply-To")),
        "references": references,
        "body_text": body_text or "",
        "body_html": body_html or "",
        "attachments": attachments,
    }


def thread_key(parsed: dict, fallback_participants: str = "") -> str:
    """Stable thread key for grouping messages.

    The key is the root Message-ID of the thread: the first id in the
    References chain, else In-Reply-To, else the message's own
    Message-ID — so a reply and the message it answers share one key.
    Messages without any id fall back to normalized subject + participants.
    """
    refs = parsed.get("references") or []
    if refs:
        return refs[0]
    if parsed.get("in_reply_to"):
        return parsed["in_reply_to"]
    if parsed.get("message_id"):
        return parsed["message_id"]
    subject = normalize_subject(parsed.get("subject", "")).lower()
    return f"subj:{subject}|{fallback_participants.lower()}"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
