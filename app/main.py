"""FastAPI entrypoint.

Serves the workbench pages (Jinja2) and the JSON APIs. Static assets are
plain CSS/JS with Chart.js loaded from a CDN — no Node build step.

Every route except /login, /setup, /health, /auth/google/callback,
/api/sourcing/collect and /api/collect/ping (token-authenticated collector
endpoints) and /static requires a signed session cookie (see
app/services/sessions.py). Unauthenticated page visits redirect to /login;
API calls get a 401.
"""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

from app.api import dashboard as dashboard_api
from app.config import settings as app_settings
from app.database import SessionLocal
from app.rendering import templates
from app.routers import (
    auth,
    companies,
    exports,
    links,
    mail,
    misc,
    opportunities,
    people,
    platform_export,
    products,
    quotes,
    reports,
    samples,
    settings,
    sourcing,
    tasks,
    workflows,
)
from app.services.auth import current_user_from_request

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title=app_settings.app_name)

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

PUBLIC_PATHS = {"/login", "/setup", "/health", "/auth/google/callback",
                 "/api/sourcing/collect", "/api/collect/ping"}
PUBLIC_PREFIXES = ("/static",)


class AuthMiddleware(BaseHTTPMiddleware):
    """Attach request.state.user and enforce login on protected routes."""

    async def dispatch(self, request, call_next):
        path = request.url.path
        if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
            return await call_next(request)
        db = SessionLocal()
        try:
            user = current_user_from_request(request, db)
        finally:
            db.close()
        request.state.user = user
        if user is None:
            if path.startswith("/api/"):
                return JSONResponse({"detail": "login required"}, status_code=401)
            return RedirectResponse(url=f"/login?next={path}", status_code=303)
        return await call_next(request)


app.add_middleware(AuthMiddleware)

app.include_router(auth.router)
app.include_router(dashboard_api.router)
for module in (
    exports,
    companies,
    people,
    opportunities,
    quotes,
    samples,
    tasks,
    links,
    sourcing,
    products,
    reports,
    platform_export,
    settings,
    mail,
    misc,
    workflows,
):
    app.include_router(module.router)


@app.get("/health")
def health():
    return {"status": "ok", "app": app_settings.app_name}


@app.get("/")
def index():
    return RedirectResponse(url="/dashboard")


@app.get("/dashboard")
def dashboard_page(request: Request):
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "company_name": app_settings.company_name,
            "app_name": app_settings.app_name,
            "active": "dashboard",
            "current_user": getattr(request.state, "user", None),
        },
    )
