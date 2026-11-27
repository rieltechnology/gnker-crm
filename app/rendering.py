"""Shared Jinja2 templates object.

Kept in its own module so page routers can import it without importing
app.main (which would be a circular import: main includes the routers).
"""

from pathlib import Path

from fastapi.templating import Jinja2Templates

BASE_DIR = Path(__file__).resolve().parent

templates = Jinja2Templates(directory=BASE_DIR / "templates")
