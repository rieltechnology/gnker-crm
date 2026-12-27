"""External link platforms (backlink / directory registry) — pages + JSON API."""

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import ExternalLinkPlatform, LinkSiteAccount, User
from app.services.auth import get_manager_or_admin
from app.services.security_guards import clean_http_url
from app.models.external_link import ACCOUNT_SITES, LinkSite, LinkStatus, LinkValue
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query

router = APIRouter(tags=["links"])

STATUSES = list(LinkStatus)
VALUES = list(LinkValue)
SITES = list(LinkSite)


def _parse_site(raw: str | None) -> LinkSite:
    """Form/API site value -> LinkSite; unknown or empty means CSOMALL."""
    try:
        return LinkSite(raw) if raw else LinkSite.CSOMALL
    except ValueError:
        return LinkSite.CSOMALL


def _account_site(raw: str | None) -> str:
    """Account-panel site value; unknown/empty means CSOMALL."""
    domains = {domain for domain, _label in ACCOUNT_SITES}
    return raw if raw in domains else "csomall.com"


def _accounts_by_site(db: Session) -> dict:
    return {a.site: a for a in db.query(LinkSiteAccount).all()}


def _serialize_account(site: str, account: LinkSiteAccount | None) -> dict:
    return {
        "site": site,
        "reg_email": account.reg_email if account else "",
        "reg_username": account.reg_username if account else "",
        "vault_ref": account.vault_ref if account else "",
        "password_status": account.password_status if account else "未存",
    }


def _upsert_account(db: Session, site: str, reg_email: str,
                    reg_username: str, vault_ref: str) -> LinkSiteAccount:
    account = db.query(LinkSiteAccount).filter_by(site=site).first()
    if account is None:
        account = LinkSiteAccount(site=site)
        db.add(account)
    account.reg_email = (reg_email or "").strip()
    account.reg_username = (reg_username or "").strip()
    account.vault_ref = (vault_ref or "").strip()
    db.commit()
    db.refresh(account)
    return account


def _serialize(p: ExternalLinkPlatform) -> dict:
    return {
        "id": p.id,
        "name": p.name,
        "url": p.url,
        "status": p.status.value,
        "value": p.value.value,
        "site": p.site.value,
        "notes": p.notes,
        "reg_email": p.reg_email,
        "reg_username": p.reg_username,
        "vault_ref": p.vault_ref,
        "password_status": p.password_status,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


def _apply_filters(
    db: Session,
    q: str | None,
    status: str | None,
    value: str | None,
    site: str | None = None,
):
    query = db.query(ExternalLinkPlatform)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (ExternalLinkPlatform.name.ilike(like))
            | (ExternalLinkPlatform.url.ilike(like))
        )
    if status:
        try:
            query = query.filter(ExternalLinkPlatform.status == LinkStatus(status))
        except ValueError:
            pass
    if value:
        try:
            query = query.filter(ExternalLinkPlatform.value == LinkValue(value))
        except ValueError:
            pass
    if site:
        try:
            query = query.filter(ExternalLinkPlatform.site == LinkSite(site))
        except ValueError:
            pass
    return query.order_by(ExternalLinkPlatform.name.asc())



def _clean_url_or_400(raw) -> str:
    """Only http/https URLs are stored (javascript:/data: rejected)."""
    cleaned = clean_http_url(raw)
    if cleaned is None:
        raise HTTPException(
            status_code=400, detail="链接只允许 http/https 地址"
        )
    return cleaned

# ---- Pages ----

@router.get("/links")
def list_page(
    request: Request,
    q: str | None = None,
    status: str | None = None,
    value: str | None = None,
    site: str | None = None,
    account_site: str | None = None,
    db: Session = Depends(get_db),
):
    # Owner ruling 2026-12-24: the account panel site and the platform
    # list are linked — switching the account site switches the list
    # to that site's platforms only (default CSOMALL). WagNest has an
    # account slot but no platform rows yet, so its list is empty.
    effective_site = _account_site(account_site or site)
    try:
        list_site = LinkSite(effective_site)
    except ValueError:
        list_site = None
    if list_site is None:
        platforms, pagination = [], None
    else:
        # 744-row registry: paginate 20/page like every other list.
        pagination = paginate_query(
            _apply_filters(db, q, status, value, effective_site), request)
        platforms = pagination.items
    # Status cards count the selected site only, so they update when
    # the account site switches; filtering by one status never zeroes
    # the other cards within that site.
    counts = {
        s.value: (
            db.query(ExternalLinkPlatform)
            .filter(ExternalLinkPlatform.status == s)
            .filter(ExternalLinkPlatform.site == list_site)
            .count()
            if list_site is not None else 0
        )
        for s in STATUSES
    }
    # Site cards stay global per-site counts (incl. WagNest = 0), so
    # switching site never hides another site's total.
    site_counts = {
        domain: (
            db.query(ExternalLinkPlatform)
            .filter(ExternalLinkPlatform.site == LinkSite(domain))
            .count()
            if domain in {s.value for s in SITES} else 0
        )
        for domain, _label in ACCOUNT_SITES
    }
    return templates.TemplateResponse(
        request,
        "links/list.html",
        page_ctx(
            request,
            "links",
            platforms=platforms,
            pagination=pagination,
            counts=counts,
            site_counts=site_counts,
            statuses=STATUSES,
            values=VALUES,
            sites=SITES,
            q=q or "",
            status=status or "",
            value=value or "",
            site=effective_site,
            account_sites=ACCOUNT_SITES,
            accounts=_accounts_by_site(db),
            account_site=effective_site,
        ),
    )


@router.post("/links/account")
def save_account_page(
    site: str = Form("csomall.com"),
    reg_email: str = Form(""),
    reg_username: str = Form(""),
    vault_ref: str = Form(""),
    db: Session = Depends(get_db),
):
    domain = _account_site(site)
    _upsert_account(db, domain, reg_email, reg_username, vault_ref)
    return RedirectResponse(url=f"/links?account_site={domain}", status_code=303)


@router.get("/links/new")
def new_page(request: Request):
    return templates.TemplateResponse(
        request,
        "links/form.html",
        page_ctx(
            request, "links", platform=None, statuses=STATUSES, values=VALUES,
            sites=SITES,
        ),
    )


@router.post("/links/new")
def create_page(
    name: str = Form(...),
    url: str = Form(""),
    status: str = Form(LinkStatus.QUEUED.value),
    value: str = Form(LinkValue.MEDIUM.value),
    site: str = Form(LinkSite.CSOMALL.value),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    try:
        status_value = LinkStatus(status)
    except ValueError:
        status_value = LinkStatus.QUEUED
    try:
        value_value = LinkValue(value)
    except ValueError:
        value_value = LinkValue.MEDIUM
    platform = ExternalLinkPlatform(
        name=name.strip(),
        url=_clean_url_or_400(url),
        status=status_value,
        value=value_value,
        site=_parse_site(site),
        notes=notes.strip(),
    )
    db.add(platform)
    db.commit()
    return RedirectResponse(url="/links", status_code=303)


@router.get("/links/{platform_id}/edit")
def edit_page(request: Request, platform_id: int, db: Session = Depends(get_db)):
    platform = db.get(ExternalLinkPlatform, platform_id)
    if platform is None:
        return RedirectResponse(url="/links", status_code=303)
    return templates.TemplateResponse(
        request,
        "links/form.html",
        page_ctx(
            request, "links", platform=platform, statuses=STATUSES, values=VALUES,
            sites=SITES,
        ),
    )


@router.post("/links/{platform_id}/edit")
def update_page(
    platform_id: int,
    name: str = Form(...),
    url: str = Form(""),
    status: str = Form(...),
    value: str = Form(...),
    site: str = Form(...),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    platform = db.get(ExternalLinkPlatform, platform_id)
    if platform is None:
        return RedirectResponse(url="/links", status_code=303)
    try:
        platform.status = LinkStatus(status)
    except ValueError:
        pass
    try:
        platform.value = LinkValue(value)
    except ValueError:
        pass
    platform.site = _parse_site(site)
    platform.name = name.strip()
    platform.url = _clean_url_or_400(url)
    platform.notes = notes.strip()
    db.commit()
    return RedirectResponse(url="/links", status_code=303)


@router.post("/links/{platform_id}/delete")
def delete_page(
    platform_id: int, db: Session = Depends(get_db),
    _manager: User = Depends(get_manager_or_admin),
):
    platform = db.get(ExternalLinkPlatform, platform_id)
    if platform is not None:
        db.delete(platform)
        db.commit()
    return RedirectResponse(url="/links", status_code=303)


# ---- JSON API ----

@router.get("/api/links")
def api_list(
    q: str | None = None,
    status: str | None = None,
    value: str | None = None,
    site: str | None = None,
    db: Session = Depends(get_db),
):
    return [_serialize(p) for p in _apply_filters(db, q, status, value, site).all()]


@router.get("/api/links/account")
def api_get_account(site: str | None = None, db: Session = Depends(get_db)):
    domain = _account_site(site)
    return _serialize_account(domain, _accounts_by_site(db).get(domain))


@router.put("/api/links/account")
def api_put_account(payload: dict, db: Session = Depends(get_db)):
    domain = _account_site(payload.get("site"))
    # A "password" key in the payload is ignored on purpose: the
    # password itself only ever lives in the Secure Vault.
    account = _upsert_account(
        db, domain,
        payload.get("reg_email") or "",
        payload.get("reg_username") or "",
        payload.get("vault_ref") or "",
    )
    return _serialize_account(domain, account)


@router.get("/api/links/{platform_id}")
def api_get(platform_id: int, db: Session = Depends(get_db)):
    platform = db.get(ExternalLinkPlatform, platform_id)
    if platform is None:
        raise HTTPException(status_code=404, detail="not found")
    return _serialize(platform)


@router.post("/api/links", status_code=201)
def api_create(payload: dict, db: Session = Depends(get_db)):
    if not (payload.get("name") or "").strip():
        raise HTTPException(status_code=400, detail="name is required")
    status_value = LinkStatus.QUEUED
    if payload.get("status"):
        try:
            status_value = LinkStatus(payload["status"])
        except ValueError:
            pass
    value_value = LinkValue.MEDIUM
    if payload.get("value"):
        try:
            value_value = LinkValue(payload["value"])
        except ValueError:
            pass
    platform = ExternalLinkPlatform(
        name=payload["name"].strip(),
        url=_clean_url_or_400(payload.get("url")),
        status=status_value,
        value=value_value,
        site=_parse_site(payload.get("site")),
        notes=(payload.get("notes") or "").strip(),
        reg_email=(payload.get("reg_email") or "").strip(),
        reg_username=(payload.get("reg_username") or "").strip(),
        vault_ref=(payload.get("vault_ref") or "").strip(),
    )
    db.add(platform)
    db.commit()
    db.refresh(platform)
    return _serialize(platform)


@router.put("/api/links/{platform_id}")
def api_update(platform_id: int, payload: dict, db: Session = Depends(get_db)):
    platform = db.get(ExternalLinkPlatform, platform_id)
    if platform is None:
        raise HTTPException(status_code=404, detail="not found")
    if "name" in payload:
        platform.name = (payload["name"] or "").strip()
    if "url" in payload:
        platform.url = _clean_url_or_400(payload["url"])
    if "status" in payload:
        try:
            platform.status = LinkStatus(payload["status"])
        except ValueError:
            pass
    if "value" in payload:
        try:
            platform.value = LinkValue(payload["value"])
        except ValueError:
            pass
    if "site" in payload:
        try:
            platform.site = LinkSite(payload["site"])
        except ValueError:
            pass
    if "notes" in payload:
        platform.notes = (payload["notes"] or "").strip()
    for key in ("reg_email", "reg_username", "vault_ref"):
        if key in payload:
            setattr(platform, key, (payload[key] or "").strip())
    db.commit()
    return _serialize(platform)


@router.delete("/api/links/{platform_id}")
def api_delete(
    platform_id: int, db: Session = Depends(get_db),
    _manager: User = Depends(get_manager_or_admin),
):
    platform = db.get(ExternalLinkPlatform, platform_id)
    if platform is None:
        raise HTTPException(status_code=404, detail="not found")
    db.delete(platform)
    db.commit()
    return {"deleted": platform_id}
