"""FastAPI entrypoint.

Serves the workbench pages (Jinja2) and the JSON APIs. Static assets are
plain CSS/JS with Chart.js loaded from a CDN — no Node build step.
"""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.api import dashboard as dashboard_api
from app.config import settings

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title=settings.app_name)

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")

app.include_router(dashboard_api.router)


@app.get("/health")
def health():
    return {"status": "ok", "app": settings.app_name}


@app.get("/")
def index():
    return RedirectResponse(url="/dashboard")


@app.get("/dashboard")
def dashboard_page(request: Request):
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {"company_name": settings.company_name, "app_name": settings.app_name},
    )
