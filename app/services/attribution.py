"""UTM / source attribution (zapflow borrow, 2026-12-25).

First-touch attribution stamped onto the contact (Person) and the
conversation that brought them in, so a lead can be traced back to
the campaign / page that produced it:

- website inquiry + quote-request forms: utm_* fields in the
  payload, or utm_* query params on the source page URL;
- web chat: utm_* query params on the page the visitor opened the
  chat from (widget sends the full page URL);
- WhatsApp: a wa.me prefill that carries utm_* (e.g. a landing page
  link ``wa.me/…?text=Hi utm_source=google&utm_campaign=k400``) —
  parsed out of the inbound text, never guessed.

First touch wins: existing attribution is never overwritten, so a
returning customer keeps the source that originally acquired them.
Values are truncated, control characters stripped.
"""

import re
from urllib.parse import parse_qsl, urlparse

UTM_FIELDS = ("utm_source", "utm_medium", "utm_campaign")
_LIMIT = 120


def _clean(value) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip()
    return text[:_LIMIT]


def parse_utm(*sources) -> dict:
    """Extract utm_source/medium/campaign from dicts, URLs or text.

    Later sources only fill gaps left by earlier ones. Returns a
    dict with only the fields actually found (possibly empty)."""
    found: dict = {}
    for source in sources:
        if not source:
            continue
        pairs: list[tuple[str, str]] = []
        if isinstance(source, dict):
            pairs = [(str(k).lower(), str(v)) for k, v in source.items()]
        else:
            text = str(source)
            if "://" in text or text.startswith("/"):
                try:
                    pairs = parse_qsl(urlparse(text).query)
                except ValueError:
                    pairs = []
            if not pairs:
                # Free text (WhatsApp prefill): utm_source=google etc.
                pairs = re.findall(
                    r"(utm_source|utm_medium|utm_campaign)=([^\s&]+)",
                    text,
                    flags=re.IGNORECASE,
                )
        for key, value in pairs:
            key = key.lower()
            if key in UTM_FIELDS and key not in found:
                cleaned = _clean(value)
                if cleaned:
                    found[key] = cleaned
    return found


def stamp(obj, utm: dict) -> bool:
    """First-touch stamp utm_* onto an object with those columns.
    Only fills empty fields; returns True when something changed."""
    changed = False
    for field in UTM_FIELDS:
        value = (utm or {}).get(field) or ""
        if value and not (getattr(obj, field, "") or ""):
            setattr(obj, field, value)
            changed = True
    return changed


def describe(obj) -> str:
    """Human label, e.g. 'google / cpc / k400-launch'. '' if none."""
    parts = [
        (getattr(obj, field, "") or "").strip() for field in UTM_FIELDS
    ]
    return " / ".join(p for p in parts if p)
