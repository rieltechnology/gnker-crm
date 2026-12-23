"""MIME parsing and threading helpers for synced mail.

Pure functions over raw message bytes / headers — no network, no DB —
so they are unit-testable with fixture messages.
"""

import email
import email.policy
import email.utils
import html as _html
import re
from datetime import datetime, timezone
from html.parser import HTMLParser

SUBJECT_PREFIX_RE = re.compile(r"^(re|fw|fwd)\s*:\s*", re.IGNORECASE)

# ---- HTML body sanitising (stored XSS guard) ----
# Inbound mail HTML is attacker-controlled and rendered with |safe in
# the console, so it goes through a stdlib whitelist sanitiser both
# at parse time (new mail) and at render time (legacy rows).

_ALLOWED_TAGS = {
    "a", "b", "strong", "i", "em", "u", "s", "strike", "small", "sub",
    "sup", "br", "p", "div", "span", "ul", "ol", "li", "dl", "dt", "dd",
    "table", "thead", "tbody", "tfoot", "tr", "td", "th", "caption",
    "blockquote", "pre", "code", "h1", "h2", "h3", "h4", "h5", "h6",
    "img", "hr",
}
_VOID_TAGS = {"br", "hr", "img"}
# Tags whose *contents* are dropped too (not just unwrapped).
_DROP_CONTENT_TAGS = {
    "script", "style", "iframe", "object", "embed", "form", "noscript",
    "template", "svg", "math", "title", "head", "link", "meta", "base",
    "frame", "frameset", "applet", "audio", "video", "source", "track",
    "input", "button", "select", "textarea", "option",
}
# Drop-listed tags that never have an end tag / contents.
_DROP_VOID_TAGS = {
    "embed", "link", "meta", "base", "frame", "source", "track", "input",
}
_ALLOWED_ATTRS = {
    "a": {"href", "title"},
    "img": {"src", "alt", "title", "width", "height"},
    "td": {"colspan", "rowspan"},
    "th": {"colspan", "rowspan"},
    "ol": {"start"},
    "li": {"value"},
}
_SAFE_SCHEMES = {"http", "https", "mailto", "tel"}
_SAFE_DATA_IMAGE = re.compile(
    r"^data:image/(png|jpe?g|gif|webp);base64,[a-z0-9+/=\s]+$", re.IGNORECASE
)


def _safe_url(value: str, *, image: bool = False) -> str | None:
    """Return the URL if its scheme is safe, else None.

    Control/whitespace characters are stripped first so tricks like
    ``java\\tscript:`` or leading spaces cannot smuggle a scheme past
    the check. Relative URLs (``/path``, ``#frag``, ``?q``) are kept.
    """
    url = re.sub(r"[\x00-\x20\x7f]", "", value or "")
    if not url:
        return None
    if image and _SAFE_DATA_IMAGE.match(url):
        return url
    m = re.match(r"^([a-z][a-z0-9+.-]*):", url, re.IGNORECASE)
    if m:
        return url if m.group(1).lower() in _SAFE_SCHEMES else None
    if url.startswith("//"):
        return "https:" + url
    return url


class _Sanitiser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._drop_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _DROP_CONTENT_TAGS:
            if tag not in _VOID_TAGS and tag not in _DROP_VOID_TAGS:
                self._drop_depth += 1
            return
        if self._drop_depth or tag not in _ALLOWED_TAGS:
            return
        allowed = _ALLOWED_ATTRS.get(tag, set())
        parts = []
        for name, value in attrs:
            name = (name or "").lower()
            if name not in allowed or value is None:
                continue
            if name in ("href", "src"):
                value = _safe_url(value, image=(tag == "img"))
                if value is None:
                    continue
            parts.append(
                f' {name}="{_html.escape(str(value), quote=True)}"'
            )
        if tag == "a":
            parts.append(' rel="noopener noreferrer" target="_blank"')
        self.out.append(f"<{tag}{''.join(parts)}>")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() in _ALLOWED_TAGS and tag.lower() not in _VOID_TAGS:
            self.out.append(f"</{tag.lower()}>")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _DROP_CONTENT_TAGS:
            if self._drop_depth and tag not in _DROP_VOID_TAGS:
                self._drop_depth -= 1
            return
        if self._drop_depth or tag not in _ALLOWED_TAGS or tag in _VOID_TAGS:
            return
        self.out.append(f"</{tag}>")

    def handle_data(self, data):
        if not self._drop_depth:
            self.out.append(_html.escape(data))

    # Comments, doctypes, PIs: dropped by default (no handlers).


def sanitize_html(raw: str | None) -> str:
    """Whitelist-clean an HTML mail body for ``|safe`` rendering.

    Drops script/style/iframe/... (with contents), every ``on*``
    handler, ``style`` and other non-whitelisted attributes, and
    ``javascript:``/``vbscript:``/unsafe ``data:`` URLs. Unknown
    tags are unwrapped, keeping their text.
    """
    if not raw:
        return ""
    parser = _Sanitiser()
    try:
        parser.feed(str(raw))
        parser.close()
    except Exception:
        # Never let a malformed body break the inbox: fall back to
        # fully escaped text.
        return _html.escape(re.sub(r"<[^>]+>", " ", str(raw)))
    return "".join(parser.out)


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
        "body_html": sanitize_html(body_html or ""),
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
