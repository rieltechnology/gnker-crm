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
