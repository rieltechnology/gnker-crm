"""Settings — editable fee rates + per-user API tokens (phase 4).

Fee rates are data, not code: platforms change them often, so the admin
edits them here instead of waiting for a code change. Every row carries
its version, effective date and source so a number can always be traced
back to where it came from.

API tokens authenticate the collector browser extension. A token's raw
value is shown exactly once, at creation; only its SHA-256 hash is stored.
"""

from datetime import date

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import ApiToken, FeeRate, User
from app.models.platform_export import TARGET_PLATFORMS, generate_api_token
from app.rendering import templates
from app.routers.common import page_ctx, parse_date, parse_decimal
from app.services import app_settings
from app.services.api_tokens import hash_token
from app.services.auth import get_admin_user

router = APIRouter(tags=["settings"])


# ---- Fee rates ----

@router.get("/settings/fees")
def fees_page(request: Request, db: Session = Depends(get_db)):
    rates = (
        db.query(FeeRate)
        .order_by(FeeRate.platform.asc(), FeeRate.category.asc(), FeeRate.id.asc())
        .all()
    )
    return templates.TemplateResponse(
        request, "settings/fees.html",
        page_ctx(request, "fees", rates=rates, platforms=TARGET_PLATFORMS),
    )


@router.post("/settings/fees/new")
def fees_new(
    platform: str = Form(...),
    category: str = Form(""),
    fulfillment_mode: str = Form(""),
    commission_pct: str = Form(""),
    commission_min: str = Form(""),
    transaction_fee_pct: str = Form(""),
    fixed_fee: str = Form(""),
    fulfillment_fee: str = Form(""),
    currency: str = Form("USD"),
    tiers_json: str = Form("[]"),
    version: str = Form("2026-11-28"),
    effective_date: str = Form(""),
    source: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
):
    rate = FeeRate(
        platform=platform.strip(),
        category=category.strip(),
        fulfillment_mode=fulfillment_mode.strip(),
        commission_pct=parse_decimal(commission_pct),
        commission_min=parse_decimal(commission_min),
        transaction_fee_pct=parse_decimal(transaction_fee_pct),
        fixed_fee=parse_decimal(fixed_fee),
        fulfillment_fee=parse_decimal(fulfillment_fee),
        currency=(currency or "USD").strip().upper()[:3],
        tiers_json=(tiers_json or "[]").strip(),
        version=(version or "").strip(),
        effective_date=parse_date(effective_date),
        source=source.strip(),
        notes=notes.strip(),
        is_active=True,
    )
    db.add(rate)
    db.commit()
    return RedirectResponse(url="/settings/fees", status_code=303)


@router.post("/settings/fees/{rate_id}/edit")
def fees_edit(
    rate_id: int,
    platform: str = Form(...),
    category: str = Form(""),
    fulfillment_mode: str = Form(""),
    commission_pct: str = Form(""),
    commission_min: str = Form(""),
    transaction_fee_pct: str = Form(""),
    fixed_fee: str = Form(""),
    fulfillment_fee: str = Form(""),
    currency: str = Form("USD"),
    tiers_json: str = Form("[]"),
    version: str = Form(""),
    effective_date: str = Form(""),
    source: str = Form(""),
    notes: str = Form(""),
    is_active: str = Form("on"),
    db: Session = Depends(get_db),
):
    rate = db.get(FeeRate, rate_id)
    if rate is None:
        return RedirectResponse(url="/settings/fees", status_code=303)
    rate.platform = platform.strip()
    rate.category = category.strip()
    rate.fulfillment_mode = fulfillment_mode.strip()
    rate.commission_pct = parse_decimal(commission_pct)
    rate.commission_min = parse_decimal(commission_min)
    rate.transaction_fee_pct = parse_decimal(transaction_fee_pct)
    rate.fixed_fee = parse_decimal(fixed_fee)
    rate.fulfillment_fee = parse_decimal(fulfillment_fee)
    rate.currency = (currency or "USD").strip().upper()[:3]
    rate.tiers_json = (tiers_json or "[]").strip()
    rate.version = (version or "").strip()
    rate.effective_date = parse_date(effective_date)
    rate.source = source.strip()
    rate.notes = notes.strip()
    rate.is_active = is_active == "on"
    db.commit()
    return RedirectResponse(url="/settings/fees", status_code=303)


@router.post("/settings/fees/{rate_id}/delete")
def fees_delete(rate_id: int, db: Session = Depends(get_db)):
    rate = db.get(FeeRate, rate_id)
    if rate is not None:
        db.delete(rate)
        db.commit()
    return RedirectResponse(url="/settings/fees", status_code=303)


# ---- API tokens (per user, for the collector extension) ----

@router.get("/settings/api-tokens")
def tokens_page(request: Request, db: Session = Depends(get_db)):
    user = getattr(request.state, "user", None)
    tokens = (
        db.query(ApiToken)
        .filter(ApiToken.user_id == user.id)
        .order_by(ApiToken.id.desc())
        .all()
    )
    return templates.TemplateResponse(
        request, "settings/api_tokens.html",
        page_ctx(request, "tokens", tokens=tokens, new_token=None),
    )


@router.post("/settings/api-tokens/new")
def tokens_new(
    request: Request, name: str = Form(""), db: Session = Depends(get_db)
):
    user = getattr(request.state, "user", None)
    raw, digest = generate_api_token()
    token = ApiToken(
        user_id=user.id,
        name=(name or "采集插件").strip(),
        token_hash=digest,
        prefix=raw[:8],
    )
    db.add(token)
    db.commit()
    tokens = (
        db.query(ApiToken)
        .filter(ApiToken.user_id == user.id)
        .order_by(ApiToken.id.desc())
        .all()
    )
    return templates.TemplateResponse(
        request, "settings/api_tokens.html",
        page_ctx(request, "tokens", tokens=tokens, new_token=raw),
    )


@router.post("/settings/api-tokens/{token_id}/revoke")
def tokens_revoke(
    request: Request, token_id: int, db: Session = Depends(get_db)
):
    user = getattr(request.state, "user", None)
    token = db.get(ApiToken, token_id)
    if token is not None and token.user_id == user.id:
        token.revoked = True
        db.commit()
    return RedirectResponse(url="/settings/api-tokens", status_code=303)


# ---- Search-source API keys (admin only) ----
#
# Candidate mining used to read its keys only from the deployment
# .env. The admin now sets them here instead, so swapping a key
# never needs a redeploy. A DB key always beats the env key of the
# same provider; the env key stays as a fallback. Keys are shown
# masked (last 4 chars only) and an empty input keeps the stored
# value — the mask is never written back as a value.

@router.get("/settings/search-keys")
def search_keys_page(
    request: Request,
    saved: str = "",
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    from app.services import candidate_mining

    masked = {
        key: app_settings.mask_key(app_settings.get_setting(db, key))
        for key in app_settings.SEARCH_SETTING_KEYS
    }
    configured = {
        key: bool(app_settings.get_setting(db, key))
        for key in app_settings.SEARCH_SETTING_KEYS
    }
    return templates.TemplateResponse(
        request, "settings/search_keys.html",
        page_ctx(
            request, "search_keys",
            saved=saved == "1",
            active_source=candidate_mining.active_source_display(db),
            masked=masked,
            configured=configured,
        ),
    )


@router.post("/settings/search-keys")
def search_keys_save(
    request: Request,
    serper_api_key: str = Form(""),
    serper_api_key_2: str = Form(""),
    brave_api_key: str = Form(""),
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    for key, value in (
        ("serper_api_key", serper_api_key),
        ("serper_api_key_2", serper_api_key_2),
        ("brave_api_key", brave_api_key),
    ):
        value = (value or "").strip()
        if value:
            app_settings.set_setting(db, key, value)
    return RedirectResponse(url="/settings/search-keys?saved=1", status_code=303)
