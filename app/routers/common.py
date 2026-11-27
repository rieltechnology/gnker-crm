"""Shared helpers for the page routers."""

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
