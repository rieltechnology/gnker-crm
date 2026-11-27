"""Shared Jinja2 templates object.

Kept in its own module so page routers can import it without importing
app.main (which would be a circular import: main includes the routers).
"""

from pathlib import Path

from fastapi.templating import Jinja2Templates

from app.routers.common import whatsapp_needs_country_code, whatsapp_url

BASE_DIR = Path(__file__).resolve().parent

templates = Jinja2Templates(directory=BASE_DIR / "templates")
templates.env.globals["whatsapp_url"] = whatsapp_url
templates.env.globals["whatsapp_needs_country_code"] = whatsapp_needs_country_code
