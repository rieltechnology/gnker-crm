"""Mail translation via the existing AI chain.

Two directions, both through app/services/ai_chain.py only — mail
content never goes anywhere else:

- Incoming mail -> Simplified Chinese for reading. The translation
  is cached on the message row (translated_subject / translated_body
  / translated_at) so re-opening never burns AI quota twice.
- Chinese draft -> business English for sending. Not cached: the
  draft is edited by the user before sending, so each click is a
  fresh text.

Prompts are faithful-translation only: model names, quantities,
emails, links and numbers stay verbatim; nothing is added, promised
or priced.
"""

import re
import time
from datetime import datetime

from sqlalchemy.orm import Session

from app.models.mail import Message


# Per-user click guard (single process, same spirit as the chat
# rate limits): enough for real work, stops double-click storms.
_rate_buckets: dict[str, list[float]] = {}
RATE_LIMIT = 30
RATE_WINDOW = 60


def rate_limited(user_key: str) -> bool:
    now = time.monotonic()
    bucket = [
        t for t in _rate_buckets.get(user_key, [])
        if now - t < RATE_WINDOW
    ]
    if len(bucket) >= RATE_LIMIT:
        _rate_buckets[user_key] = bucket
        return True
    bucket.append(now)
    _rate_buckets[user_key] = bucket
    return False


def reset_rate_limits() -> None:
    _rate_buckets.clear()


def mail_body_text(message: Message) -> str:
    """Readable plain text of a message, paragraph breaks kept."""
    body = (message.body_text or "").strip()
    if body:
        return body
    html = message.body_html or ""
    if not html.strip():
        return ""
    html = re.sub(r"(?i)<br\s*/?>", "\n", html)
    html = re.sub(r"(?i)</(p|div|li|tr|h[1-6])>", "\n\n", html)
    text = re.sub(r"<[^>]+>", " ", html)
    text = (
        text.replace("&nbsp;", " ")
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", '"')
    )
    lines = [line.strip() for line in text.splitlines()]
    out = []
    blank = False
    for line in lines:
        if line:
            out.append(line)
            blank = False
        elif not blank and out:
            out.append("")
            blank = True
    return "\n".join(out).strip()


from app.services.translation import (
    TranslateError,  # noqa: F401  (re-exported for routers/tests)
    translate_subject_body,
)


def translate_message(
    db: Session, message: Message
) -> tuple[str, str, bool]:
    """(subject_zh, body_zh, cached). Cache hit never calls the AI."""
    if (message.translated_body or "").strip() or (
        message.translated_subject or ""
    ).strip():
        return (
            message.translated_subject or "",
            message.translated_body or "",
            True,
        )
    subject = (message.subject or "").strip()
    body = mail_body_text(message)
    if not subject and not body:
        raise TranslateError("这封邮件没有可翻译的内容。")
    subject_zh, body_zh = translate_subject_body(db, subject, body, "zh")
    message.translated_subject = subject_zh
    message.translated_body = body_zh
    message.translated_at = datetime.utcnow()
    db.commit()
    return subject_zh, body_zh, False


def translate_draft(
    db: Session, subject: str, body: str
) -> tuple[str, str]:
    """Chinese draft -> business English (subject, body)."""
    subject = (subject or "").strip()
    body = (body or "").strip()
    if not subject and not body:
        raise TranslateError("编辑框是空的，先写中文草稿再翻译。")
    return translate_subject_body(db, subject, body, "en")
