"""Shared helpers for the page routers."""

import math
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from fastapi import Request

from app.config import settings


DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
PAGE_WINDOW = 7  # max page numbers shown in the pager (besides first/last)


def _ai_enabled() -> bool:
    """True when any AI chain leg is configured. Falls back to the
    Agnes env key alone if the chain check itself fails, so a page
    never breaks on this flag."""
    try:
        from app.services import ai_chain

        return ai_chain.is_configured()
    except Exception:
        return bool(settings.agnes_api_key)


def page_ctx(request: Request, active: str, **extra):
    """Template context every page needs: request, names, active nav item."""
    ctx = {
        "request": request,
        "app_name": settings.app_name,
        "company_name": settings.company_name,
        "active": active,
        "current_user": getattr(request.state, "user", None),
        "mail_unread_total": getattr(request.state, "mail_unread_total", 0),
        "sequence_replies_unread_total": getattr(
            request.state, "sequence_replies_unread_total", 0
        ),
        "whatsapp_unread_total": getattr(request.state, "whatsapp_unread_total", 0),
        "web_chat_unread_total": getattr(
            request.state, "web_chat_unread_total", 0
        ),
        "messenger_unread_total": getattr(
            request.state, "messenger_unread_total", 0
        ),
        # AI availability: any leg of the AI chain configured (a
        # custom slot key in the settings store, the Agnes key, or
        # the DeepSeek key). Templates show the AI buttons only when
        # True; otherwise they render disabled with a hint. Never
        # exposes any key itself. The name stays `agnes_enabled`
        # because the templates use it; it now means "any AI".
        "agnes_enabled": _ai_enabled(),
        "accessible_sites": getattr(request.state, "accessible_sites", []),
        "current_site_id": getattr(request.state, "current_site_id", 1),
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


def parse_page(value) -> int:
    """Query-string page number: 1-based; garbage / negative / 0 -> 1."""
    try:
        page = int(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return 1
    return max(1, page)


def parse_per_page(value) -> int:
    """Query-string page size: default 20, clamped to 1..100."""
    if value is None:
        return DEFAULT_PAGE_SIZE
    try:
        per_page = int(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return DEFAULT_PAGE_SIZE
    return min(MAX_PAGE_SIZE, max(1, per_page))


class Pagination:
    """One page of a list, plus everything the pager partial needs.

    `query_params` are the current request params minus the page
    param — pager links keep the filters/search and only change the
    page number. Empty values are dropped (the server defaults, e.g.
    folder=INBOX or category="", match, so the link stays clean).
    """

    def __init__(self, items, total, page, per_page, base_path, query_params,
                 page_param="page"):
        self.items = items
        self.total = total
        self.per_page = per_page
        self.page_param = page_param
        self.base_path = base_path
        self.query_params = dict(query_params)
        self.total_pages = max(1, math.ceil(total / per_page))
        # Clamp an out-of-range page to the last page, so a stale
        # bookmark or hand-typed number still lands on real rows.
        self.page = min(max(1, page), self.total_pages)
        self.has_prev = self.page > 1
        self.has_next = self.page < self.total_pages
        self.prev_page = self.page - 1 if self.has_prev else None
        self.next_page = self.page + 1 if self.has_next else None
        self.pages = self._page_window()

    def _page_window(self):
        """Page numbers to show: up to 7, with "…" gaps and first/last."""
        total, page = self.total_pages, self.page
        if total <= PAGE_WINDOW:
            return list(range(1, total + 1))
        if page <= 4:
            start, end = 2, PAGE_WINDOW - 1
        elif page >= total - 3:
            start, end = total - (PAGE_WINDOW - 2), total - 1
        else:
            start, end = page - 2, page + 2
        pages = [1]
        if start > 2:
            pages.append("…")
        pages.extend(range(start, end + 1))
        if end < total - 1:
            pages.append("…")
        pages.append(total)
        return pages

    def url(self, page_no: int) -> str:
        """Link to another page, keeping the current filters/search."""
        params = {self.page_param: str(page_no)}
        params.update(self.query_params)
        return f"{self.base_path}?{urlencode(params)}"


def _kept_params(request: Request, page_param: str) -> dict:
    kept = {}
    for key, value in request.query_params.items():
        if key == page_param or value in ("", None):
            continue
        kept[key] = value
    return kept


def paginate_query(query, request: Request, page_param: str = "page") -> Pagination:
    """Paginate a SQLAlchemy query (filters already applied).

    Counts once, then fetches only the current page. An out-of-range
    page is clamped to the last page; a bad page value falls back to 1.
    """
    page = parse_page(request.query_params.get(page_param))
    per_page = parse_per_page(request.query_params.get("per_page"))
    total = query.count()
    total_pages = max(1, math.ceil(total / per_page))
    page = min(page, total_pages)
    items = query.offset((page - 1) * per_page).limit(per_page).all()
    return Pagination(
        items, total, page, per_page,
        request.url.path, _kept_params(request, page_param), page_param,
    )


def paginate_list(items: list, request: Request, page_param: str = "page") -> Pagination:
    """Paginate an already-materialized list (e.g. the grouped WhatsApp
    conversations, which are built in Python, not SQL)."""
    page = parse_page(request.query_params.get(page_param))
    per_page = parse_per_page(request.query_params.get("per_page"))
    total = len(items)
    total_pages = max(1, math.ceil(total / per_page))
    page = min(page, total_pages)
    start = (page - 1) * per_page
    return Pagination(
        items[start:start + per_page], total, page, per_page,
        request.url.path, _kept_params(request, page_param), page_param,
    )



# ---- Console queue context (batch2 2026-12-28) ----
# The four channel consoles (mail / WhatsApp / Messenger / web chat)
# keep their queue state — filters, search, account, page — across
# row clicks, sends and management actions. The queue travels in the
# query string; only allow-listed keys survive, values are
# urlencoded, and page/per_page are normalised to sane ints.

def queue_params(request: Request, allowed, overrides=None) -> dict:
    """Allow-listed queue params from the request, in `allowed` order.

    Empty values drop out. `overrides` (dict) wins over the request;
    an override value of None/"" removes the key (e.g. a data-strip
    chip switching filter also resets the page).
    """
    params = {}
    for key in allowed:
        value = request.query_params.get(key)
        if value not in (None, ""):
            params[key] = value
    for key, value in (overrides or {}).items():
        if value in (None, ""):
            params.pop(key, None)
        else:
            params[key] = str(value)
    if "page" in params:
        params["page"] = str(parse_page(params["page"]))
    if "per_page" in params:
        params["per_page"] = str(parse_per_page(params["per_page"]))
    return params


def queue_qs(request: Request, allowed, overrides=None) -> str:
    """Urlencoded queue query string (no leading '?'), '' when empty."""
    return urlencode(queue_params(request, allowed, overrides))


def with_queue(path: str, request: Request, allowed, overrides=None) -> str:
    """`path` plus the preserved queue query string."""
    qs = queue_qs(request, allowed, overrides)
    if not qs:
        return path
    sep = "&" if "?" in path else "?"
    return f"{path}{sep}{qs}"


def queue_neighbors(order, selected_path, request, allowed, per_page):
    """Prev/next hrefs inside the current filtered queue.

    `order` is every filtered row's detail path in display order;
    the neighbour link keeps the queue and moves `page` to the
    neighbour's page so the left list lands on the right slice.
    Returns (prev_href, next_href), either may be None.
    """
    if not selected_path or selected_path not in order:
        return None, None
    idx = order.index(selected_path)
    per_page = parse_per_page(per_page)

    def _href(i):
        return with_queue(
            order[i], request, allowed,
            {"page": str(i // per_page + 1)},
        )

    prev_href = _href(idx - 1) if idx > 0 else None
    next_href = _href(idx + 1) if idx < len(order) - 1 else None
    return prev_href, next_href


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
