"""Shared Jinja2 templates object.

Kept in its own module so page routers can import it without importing
app.main (which would be a circular import: main includes the routers).
"""

from datetime import timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.templating import Jinja2Templates

from app.routers.common import whatsapp_needs_country_code, whatsapp_url

BASE_DIR = Path(__file__).resolve().parent

_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _to_shanghai(value, fmt="%m-%d %H:%M"):
    """Naive-UTC datetime -> Asia/Shanghai string.

    last_sync_at / received_at are stored as naive UTC (datetime.utcnow
    / UTC converted at sync time); the pages used to strftime them raw,
    so 22:45 local showed as 14:45. Use as ``{{ dt | shanghai }}`` or
    ``{{ dt | shanghai('%Y-%m-%d %H:%M') }}``.
    """
    if value is None:
        return ""
    dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return dt.astimezone(_SHANGHAI).strftime(fmt)


templates = Jinja2Templates(directory=BASE_DIR / "templates")
templates.env.globals["whatsapp_url"] = whatsapp_url
templates.env.globals["whatsapp_needs_country_code"] = whatsapp_needs_country_code
templates.env.filters["shanghai"] = _to_shanghai


def _money(amount, currency: str = "USD") -> str:
    """Amount as shown on pages: USD gets a $ prefix (the quote
    currency), any other currency keeps its code. None renders as —."""
    if amount is None:
        return "—"
    if (currency or "USD") == "USD":
        return f"${float(amount):,.2f}"
    return f"{currency} {float(amount):,.2f}"


templates.env.globals["money"] = _money

_static_versions: dict[str, str] = {}


def static_url(path: str) -> str:
    """Versioned static URL: /static/<path>?v=<mtime>.

    The version is the file's mtime. Docker COPY preserves mtimes from
    the build context, and the server checkout updates mtimes on git
    pull, so any deploy that changes a static file changes its URL —
    browsers and CDNs fetch fresh instead of serving a stale cached
    copy, with no manual cache clearing and no hardcoded number to
    maintain. Cached per process (the container is recreated on every
    deploy, so the value is recomputed then).
    """
    version = _static_versions.get(path)
    if version is None:
        try:
            version = str(int((BASE_DIR / "static" / path).stat().st_mtime))
        except OSError:
            version = ""
        _static_versions[path] = version
    return f"/static/{path}?v={version}" if version else f"/static/{path}"


templates.env.globals["static_url"] = static_url
