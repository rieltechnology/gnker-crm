"""FastAPI entrypoint.

Serves the workbench pages (Jinja2) and the JSON APIs. Static assets are
plain CSS/JS with Chart.js loaded from a CDN — no Node build step.

Every route except /login, /setup, /health, /auth/google/callback and
/static requires a signed session cookie (see app/services/sessions.py).
Unauthenticated page visits redirect to /login; API calls get a 401.
"""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

from app.api import dashboard as dashboard_api
from app.config import settings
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
    products,
    quotes,
    reports,
    samples,
    sourcing,
    tasks,
)
from app.services.auth import current_user_from_request

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title=settings.app_name)

app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

PUBLIC_PATHS = {"/login", "/setup", "/health", "/auth/google/callback"}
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
    mail,
    misc,
):
    app.include_router(module.router)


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
        {
            "company_name": settings.company_name,
            "app_name": settings.app_name,
            "active": "dashboard",
            "current_user": getattr(request.state, "user", None),
        },
    )
