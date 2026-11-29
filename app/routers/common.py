"""Shared helpers for the page routers."""

import re
from datetime import date
from decimal import Decimal, InvalidOperation

from fastapi import Request

from app.config import settings


def page_ctx(request: Request, active: str, **extra):
    """Template context every page needs: request, names, active nav item."""
    ctx = {
        "request": request,
        "app_name": settings.app_name,
        "company_name": settings.company_name,
        "active": active,
        "current_user": getattr(request.state, "user", None),
        "mail_unread_total": getattr(request.state, "mail_unread_total", 0),
        "whatsapp_unread_total": getattr(request.state, "whatsapp_unread_total", 0),
        # Agnes AI availability (key present in the deployment .env).
        # Templates show the AI buttons only when True; otherwise they
        # render disabled with a hint. Never exposes the key itself.
        "agnes_enabled": bool(settings.agnes_api_key),
    }
    ctx.update(extra)
    return ctx


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def parse_decimal(value: str | None):
    if value is None or str(value).strip() == "":
        return None
    try:
        return Decimal(str(value).strip())
    except InvalidOperation:
        return None


def parse_int(value: str | None, default: int | None = None):
    if value is None or str(value).strip() == "":
        return default
    try:
        return int(str(value).strip())
    except ValueError:
        return default


def money(amount, currency: str = "USD") -> str:
    if amount is None:
        return "—"
    return f"{currency} {float(amount):,.2f}"


def whatsapp_url(phone: str | None, text: str | None = None) -> str | None:
    """wa.me link for a phone number, or None when there is no number.

    Only digits are kept ('+' / spaces / dashes are stripped). When
    `text` is given it is URL-encoded as the prefilled message
    (?text=…). This only builds a link — no message is ever sent
    from here.
    """
    digits = re.sub(r"\D", "", phone or "")
    if not digits:
        return None
    url = f"https://wa.me/{digits}"
    if text:
        from urllib.parse import quote

        url += f"?text={quote(text)}"
    return url


def whatsapp_needs_country_code(phone: str | None) -> bool:
    """True when the stored number has no leading '+' (country code may be
    missing, so the wa.me link is built as-is and the UI says so)."""
    return not (phone or "").strip().startswith("+")
