"""Settings — editable fee rates + per-user API tokens (phase 4).

Fee rates are data, not code: platforms change them often, so the admin
edits them here instead of waiting for a code change. Every row carries
its version, effective date and source so a number can always be traced
back to where it came from.

API tokens authenticate the collector browser extension. A token's raw
value is shown exactly once, at creation; only its SHA-256 hash is stored.
"""

from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import (
    AcquisitionCandidate,
    ApiToken,
    CandidateStatus,
    FeeRate,
    OutreachTemplate,
    PriceTier,
    User,
)
from app.models.platform_export import TARGET_PLATFORMS, generate_api_token
from app.rendering import templates
from app.routers.common import page_ctx, parse_date, parse_decimal
from app.services import app_settings
from app.services.api_tokens import hash_token
from app.services.auth import get_admin_user, get_current_user
from app.services.permissions import log_audit

router = APIRouter(tags=["settings"])


# ---- Settings home (index; top 设置 tab lands here) ----

@router.get("/settings")
def settings_home(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Settings index: five groups with live status summaries.

    Any signed-in user may open it; admin-only entries (and their
    status numbers) render only for admins, so a sales account sees
    its own account entries instead of a 403. The manual keeps its
    own /help entry in the sidebar and in the 系统 group here.
    """
    from app.services import acquisition as acq
    from app.services import company_atlas, wp_sync

    is_admin = bool(user.is_admin)
    wp_config = wp_sync.get_config(db) if is_admin else None
    return templates.TemplateResponse(
        request, "settings/index.html",
        page_ctx(
            request, "settings_home",
            is_admin=is_admin,
            user_count=db.query(User).count() if is_admin else 0,
            token_count=(
                db.query(ApiToken)
                .filter(ApiToken.user_id == user.id,
                        ApiToken.revoked.is_(False))
                .count()
            ),
            outreach_enabled=acq.outreach_enabled(db) if is_admin else False,
            outreach_daily_cap=(
                acq.outreach_daily_cap(db) if is_admin else 0
            ),
            pending_candidates=(
                db.query(AcquisitionCandidate)
                .filter(
                    AcquisitionCandidate.status == CandidateStatus.PENDING
                )
                .count()
                if is_admin else 0
            ),
            price_tier_count=(
                db.query(PriceTier).count() if is_admin else 0
            ),
            fee_rate_count=db.query(FeeRate).count() if is_admin else 0,
            quote_requests_pending=getattr(
                request.state, "quote_requests_pending", 0
            ) or 0,
            atlas_connected=(
                company_atlas.is_connected(db) if is_admin else False
            ),
            atlas_plan_credits=company_atlas.PLAN_CREDITS,
            atlas_monthly_credits=company_atlas.MONTHLY_CREDITS,
            wp_configured=bool(wp_config and wp_config.configured),
            wp_site_url=wp_config.site_url if wp_config else "",
        ),
    )


# ---- Fee rates (admin only; every change is audited) ----

_PCT_FIELDS = ("commission_pct", "transaction_fee_pct")
_MONEY_FIELDS = ("commission_min", "fixed_fee", "fulfillment_fee")


def _validated_fee_values(form_values: dict) -> dict:
    """Parse + range-check fee numbers. Percent fields must be
    0-100, money fields >= 0; a non-empty unparseable value is a
    400, never silently stored as NULL."""
    parsed = {}
    for field in _PCT_FIELDS + _MONEY_FIELDS:
        raw = form_values.get(field, "")
        if raw is None or str(raw).strip() == "":
            parsed[field] = None
            continue
        value = parse_decimal(raw)
        if value is None:
            raise HTTPException(status_code=400, detail=f"{field} 不是有效数字")
        if field in _PCT_FIELDS and not (0 <= value <= 100):
            raise HTTPException(
                status_code=400, detail=f"{field} 必须在 0-100 之间（百分比）"
            )
        if field in _MONEY_FIELDS and value < 0:
            raise HTTPException(status_code=400, detail=f"{field} 不能为负数")
        parsed[field] = value
    tiers_raw = (form_values.get("tiers_json") or "[]").strip() or "[]"
    try:
        import json as _json

        tiers = _json.loads(tiers_raw)
    except Exception:
        raise HTTPException(status_code=400, detail="tiers_json 不是有效 JSON")
    if isinstance(tiers, list):
        for tier in tiers:
            if isinstance(tier, dict) and tier.get("pct") is not None:
                try:
                    pct = float(tier["pct"])
                except (TypeError, ValueError):
                    raise HTTPException(
                        status_code=400, detail="tiers_json 里的 pct 不是有效数字"
                    )
                if not (0 <= pct <= 100):
                    raise HTTPException(
                        status_code=400,
                        detail="tiers_json 里的 pct 必须在 0-100 之间",
                    )
    parsed["tiers_json"] = tiers_raw
    return parsed

@router.get("/settings/fees")
def fees_page(
    request: Request, notice: str = "", error: str = "",
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    rates = (
        db.query(FeeRate)
        .order_by(FeeRate.platform.asc(), FeeRate.category.asc(), FeeRate.id.asc())
        .all()
    )
    return templates.TemplateResponse(
        request, "settings/fees.html",
        page_ctx(request, "fees", rates=rates, platforms=TARGET_PLATFORMS,
                 notice=notice, error=error),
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
    admin: User = Depends(get_admin_user),
):
    try:
        values = _validated_fee_values({
            "commission_pct": commission_pct,
            "commission_min": commission_min,
            "transaction_fee_pct": transaction_fee_pct,
            "fixed_fee": fixed_fee,
            "fulfillment_fee": fulfillment_fee, "tiers_json": tiers_json,
        })
    except HTTPException as exc:
        from urllib.parse import quote as _q

        return RedirectResponse(
            url=f"/settings/fees?error={_q(str(exc.detail))}",
            status_code=303)
    if not platform.strip():
        return RedirectResponse(
            url="/settings/fees?error=%E5%B9%B3%E5%8F%B0%E4%B8%8D%E8%83%BD%E4%B8%BA%E7%A9%BA",
            status_code=303)
    rate = FeeRate(
        platform=platform.strip(),
        category=category.strip(),
        fulfillment_mode=fulfillment_mode.strip(),
        commission_pct=values["commission_pct"],
        commission_min=values["commission_min"],
        transaction_fee_pct=values["transaction_fee_pct"],
        fixed_fee=values["fixed_fee"],
        fulfillment_fee=values["fulfillment_fee"],
        currency=(currency or "USD").strip().upper()[:3],
        tiers_json=values["tiers_json"],
        version=(version or "").strip(),
        effective_date=parse_date(effective_date),
        source=source.strip(),
        notes=notes.strip(),
        is_active=True,
    )
    db.add(rate)
    db.commit()
    db.refresh(rate)
    log_audit(db, admin, "fee_rate_create", "fee_rate", rate.id,
              f"{rate.platform}/{rate.category} commission_pct={rate.commission_pct}")
    return RedirectResponse(url="/settings/fees?notice=created",
                            status_code=303)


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
    admin: User = Depends(get_admin_user),
):
    rate = db.get(FeeRate, rate_id)
    if rate is None:
        return RedirectResponse(url="/settings/fees", status_code=303)
    try:
        values = _validated_fee_values({
            "commission_pct": commission_pct,
            "commission_min": commission_min,
            "transaction_fee_pct": transaction_fee_pct,
            "fixed_fee": fixed_fee,
            "fulfillment_fee": fulfillment_fee, "tiers_json": tiers_json,
        })
    except HTTPException as exc:
        from urllib.parse import quote as _q

        return RedirectResponse(
            url=f"/settings/fees?error={_q(str(exc.detail))}",
            status_code=303)
    if not platform.strip():
        return RedirectResponse(
            url="/settings/fees?error=%E5%B9%B3%E5%8F%B0%E4%B8%8D%E8%83%BD%E4%B8%BA%E7%A9%BA",
            status_code=303)
    rate.platform = platform.strip()
    rate.category = category.strip()
    rate.fulfillment_mode = fulfillment_mode.strip()
    rate.commission_pct = values["commission_pct"]
    rate.commission_min = values["commission_min"]
    rate.transaction_fee_pct = values["transaction_fee_pct"]
    rate.fixed_fee = values["fixed_fee"]
    rate.fulfillment_fee = values["fulfillment_fee"]
    rate.currency = (currency or "USD").strip().upper()[:3]
    rate.tiers_json = values["tiers_json"]
    rate.version = (version or "").strip()
    rate.effective_date = parse_date(effective_date)
    rate.source = source.strip()
    rate.notes = notes.strip()
    rate.is_active = is_active == "on"
    db.commit()
    log_audit(db, admin, "fee_rate_edit", "fee_rate", rate.id,
              f"{rate.platform}/{rate.category} commission_pct={rate.commission_pct}")
    return RedirectResponse(url="/settings/fees?notice=saved",
                            status_code=303)


@router.post("/settings/fees/{rate_id}/delete")
def fees_delete(
    rate_id: int, db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
):
    rate = db.get(FeeRate, rate_id)
    if rate is not None:
        detail = f"{rate.platform}/{rate.category}"
        db.delete(rate)
        db.commit()
        log_audit(db, admin, "fee_rate_delete", "fee_rate", rate_id, detail)
    return RedirectResponse(url="/settings/fees?notice=deleted",
                            status_code=303)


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
    kept: str = "",
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    from app.services import candidate_mining, custom_ai

    managed_keys = (
        app_settings.SEARCH_SETTING_KEYS
        + app_settings.AI_SETTING_KEYS
        + app_settings.ENRICHMENT_SETTING_KEYS
        + ("custom_ai_api_key",)
        + app_settings.CUSTOM_AI_EXTRA_SETTING_KEYS
    )
    masked = {
        key: app_settings.mask_key(app_settings.get_setting(db, key))
        for key in managed_keys
    }
    configured = {
        key: bool(app_settings.get_setting(db, key))
        for key in managed_keys
    }
    return templates.TemplateResponse(
        request, "settings/search_keys.html",
        page_ctx(
            request, "search_keys",
            saved=saved == "1",
            kept=_kept_labels(kept),
            active_source=candidate_mining.active_source_display(db),
            masked=masked,
            configured=configured,
            custom_ai_base_url=custom_ai.resolve_base_url(db),
            custom_ai_model=custom_ai.resolve_model(db),
            custom_ai_2_base_url=custom_ai.resolve_base_url(db, slot=2),
            custom_ai_2_model=custom_ai.resolve_model(db, slot=2),
            custom_ai_3_base_url=custom_ai.resolve_base_url(db, slot=3),
            custom_ai_3_model=custom_ai.resolve_model(db, slot=3),
            custom_ai_4_base_url=custom_ai.resolve_base_url(db, slot=4),
            custom_ai_4_model=custom_ai.resolve_model(db, slot=4),
            custom_ai_5_base_url=custom_ai.resolve_base_url(db, slot=5),
            custom_ai_5_model=custom_ai.resolve_model(db, slot=5),
            guide_sections=_SEARCH_KEYS_GUIDE_SECTIONS,
        ),
    )


# Right-hand guide for /settings/search-keys: where to register
# each free search API, and the acquisition workflow in order.
# Static help text (author-written HTML, rendered as-is by the
# guide_panel macro) — no routes, no settings keys, no migration.
_SEARCH_KEYS_GUIDE_SECTIONS = [
    {
        "title": "免费 API 注册网站",
        "body": (
            "<p><strong>Serper</strong> — 注册网站 "
            '<a href="https://serper.dev" target="_blank" rel="noopener">serper.dev</a>'
            "，登录后在后台（Dashboard / API Key）复制 key。"
            "免费额度：每个账号 <strong>2,500 次</strong>，一次性额度，"
            "<strong>不用绑卡</strong>。</p>"
            "<p><strong>Tavily</strong> — 注册网站 "
            '<a href="https://tavily.com" target="_blank" rel="noopener">tavily.com</a>'
            "，登录后在后台 Dashboard 复制 API Key。"
            "免费额度：<strong>每月 1,000 次</strong>，每月 1 号重置，"
            "<strong>不用绑卡</strong>。</p>"
            "<p><strong>Brave</strong> — 注册网站 "
            '<a href="https://api.search.brave.com" target="_blank" rel="noopener">api.search.brave.com</a>'
            "，在后台 Subscriptions / API keys 里拿 key。"
            "免费额度：每月 <strong>$5（约 1,000 次）</strong>，"
            "<strong>注册时必须绑卡</strong>（防滥用；免费额度内不扣费，"
            "超了才按 $5 / 1,000 次计费）。</p>"
            "<p>key 填到左边的输入框，点保存就生效，换 key 不用重新部署。"
            "Serper 额度用完可以再注册一个账号，把新 key 填到“备用 key”里。</p>"
        ),
    },
    {
        "title": "DeepSeek Key 注册",
        "body": (
            "<p><strong>DeepSeek</strong> — 注册网站 "
            '<a href="https://platform.deepseek.com" target="_blank" rel="noopener">platform.deepseek.com</a>'
            "，登录后在左侧 API Keys 里创建 key，粘贴到本页下方的“AI 引擎密钥”。"
            "DeepSeek 是<strong>按量计费</strong>（没有免费额度，用多少算多少，单价很低），"
            "只在点“DeepSeek 重跑”或把预审引擎切到 DeepSeek 时才花钱；不填就不产生费用，预审默认走免费的 Agnes。</p>"
        ),
    },
    {
        "title": "Hunter Key 注册（邮箱富化用）",
        "body": (
            "<p><strong>Hunter</strong> — 注册网站 "
            '<a href="https://hunter.io" target="_blank" rel="noopener">hunter.io</a>'
            "，登录后在后台 API Keys 里创建 key，粘贴到本页下方的"
            "“邮箱富化（Hunter）”。"
            "免费额度：<strong>每月 50 次</strong>（找邮箱 1 次/个，"
            "验证 0.5 次/个），<strong>不用绑卡</strong>。</p>"
            "<p>只给 AI 预审高分的候选补邮箱，一个月个位数到十几个，"
            "50 次够用。不填也能富化（爬官网 + 猜常用邮箱），只是"
            "结果都标“未验证”。</p>"
        ),
    },
    {
        "title": "海外获客操作步骤",
        "body": (
            "<ol>"
            "<li><strong>挖矿</strong> — worker 每天自动跑 6 个轮换搜索词"
            "（23 个词轮着来），用本页显示的“当前生效的搜索源”；"
            "找到的公司进 <strong>/acquisition/candidates</strong> 待审队列，"
            "从不自动导入。</li>"
            "<li><strong>审核候选</strong> — 打开候选，看 AI 预审分数、"
            "公司名、国家、联系邮箱和证据摘要；产品不对、不是分销商的"
            "直接点“忽略”。</li>"
            "<li><strong>批准导入</strong> — 点“批准”就建公司 + 联系人 + "
            "商机（询盘阶段）；如果 AI 找到了联系邮箱，邮箱会一起带进去。</li>"
            "<li><strong>三封开发信</strong> — 批准后序列自动开始："
            "第 1 封立即发，第 2 封 +4 天，第 3 封 +7 天；都从 "
            "sales@mail.gnker.com 发；买家一回复，序列自动停。</li>"
            "<li><strong>回复处理</strong> — 回复会自动停序列、商机变"
            "“已确认”；之后人工从 sales@gnker.com 跟进回信"
            "（系统不会自动回）。</li>"
            "<li><strong>报价成单</strong> — 商机里建报价单，再走 PI / "
            "销售合同。</li>"
            "</ol>"
            "<p><strong>注意：发信前必须用户点头。</strong>"
            "现在还在暖号期（sales@mail.gnker.com 才养了几天），"
            "名单和模板没过目之前一封都不发。</p>"
            "<p><strong>本页没配 key 时</strong>，挖矿走 DuckDuckGo 兜底——"
            "现在基本挖不到东西，先把 Serper 或 Tavily 的 key 填上。</p>"
        ),
    },
]


@router.post("/settings/search-keys")
def search_keys_save(
    request: Request,
    serper_api_key: str = Form(""),
    serper_api_key_2: str = Form(""),
    tavily_api_key: str = Form(""),
    brave_api_key: str = Form(""),
    deepseek_api_key: str = Form(""),
    hunter_api_key: str = Form(""),
    brightdata_api_key: str = Form(""),
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    for key, value in (
        ("serper_api_key", serper_api_key),
        ("serper_api_key_2", serper_api_key_2),
        ("tavily_api_key", tavily_api_key),
        ("brave_api_key", brave_api_key),
        ("deepseek_api_key", deepseek_api_key),
        ("hunter_api_key", hunter_api_key),
        ("brightdata_api_key", brightdata_api_key),
    ):
        value = (value or "").strip()
        if value:
            app_settings.set_setting(db, key, value)
    return RedirectResponse(url="/settings/search-keys?saved=1", status_code=303)


# ---------------------------------------------------------------------
# Shared helpers for the settings pages below
# ---------------------------------------------------------------------

_KEPT_LABELS = {
    "from_email": "发件邮箱",
    "mining_interval": "挖矿间隔",
    "mining_per_run": "每次搜索词数",
    "mining_queries": "搜索词清单",
    "ai_engine": "预审引擎",
    "ai_max": "每轮预审上限",
    "enrich_max": "每轮富化上限",
    "custom_ai_base_url": "自定义 AI 地址",
    "custom_ai_2_base_url": "自定义 AI 2 地址",
    "custom_ai_3_base_url": "自定义 AI 3 地址",
    "custom_ai_4_base_url": "自定义 AI 4 地址",
    "custom_ai_5_base_url": "自定义 AI 5 地址",
}


def _kept_labels(codes: str) -> list[str]:
    """Map kept-field codes from the redirect query string (?kept=a,b)
    to Chinese labels for the "kept the old value" note. Unknown
    codes are dropped. Delay codes are per-step: "delay_2"."""
    out: list[str] = []
    for code in (codes or "").split(","):
        code = code.strip()
        if not code:
            continue
        if code.startswith("delay_"):
            out.append(f"第 {code[6:]} 封间隔")
        elif code in _KEPT_LABELS:
            out.append(_KEPT_LABELS[code])
    return out


def _save_or_clear(db: Session, key: str, value: str, env_default) -> None:
    """Store a workbench override only when it differs from the env
    default; an equal value deletes the override row, so a later env
    change keeps working. `value` is already stripped."""
    if value == env_default:
        app_settings.delete_setting(db, key)
    else:
        app_settings.set_setting(db, key, value)


def _parse_int_or_none(raw: str) -> int | None:
    """int(raw) or None when blank/unparseable. Callers decide the
    valid range and whether to keep the old value."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


# ---- Custom AI (generic OpenAI-compatible entries, slots 1-5) ----
#
# Same page as the search keys, its own card and its own save route
# (separate from /settings/search-keys): the base URL and model are
# visible text fields, so "empty" means "clear the override, back
# to the default" — which the shared search-keys handler cannot
# express (its empty fields mean "keep the stored value"). All five
# slots submit in ONE form so saving one slot never clears another.

def _save_custom_ai_slot(db, slot: int, key: str, base_url: str, model: str,
                         env_settings, kept: list) -> None:
    """Save one custom-AI slot: a filled key overwrites (empty keeps
    the stored key); a filled base URL / model is stored unless it
    equals the env default (then the override row is deleted); an
    empty base URL / model deletes the override (back to the
    default); a base URL without http(s) is kept (old value stays).
    ``key`` / ``base_url`` / ``model`` are already stripped."""
    from app.services import custom_ai

    key_setting, base_setting, model_setting = custom_ai.slot_keys(slot)
    env_key, env_base, env_model = custom_ai.slot_env(slot)
    if key:
        app_settings.set_setting(db, key_setting, key)
    if base_url:
        if base_url.startswith(("http://", "https://")):
            _save_or_clear(
                db, base_setting, base_url,
                env_base.strip() or custom_ai.CUSTOM_AI_DEFAULT_BASE,
            )
        else:
            kept.append(base_setting)
    else:
        app_settings.delete_setting(db, base_setting)
    if model:
        _save_or_clear(
            db, model_setting, model,
            env_model.strip() or custom_ai.CUSTOM_AI_DEFAULT_MODEL,
        )
    else:
        app_settings.delete_setting(db, model_setting)


@router.post("/settings/search-keys/custom-ai")
def search_keys_custom_ai_save(
    request: Request,
    custom_ai_api_key: str = Form(""),
    custom_ai_base_url: str = Form(""),
    custom_ai_model: str = Form(""),
    custom_ai_2_api_key: str = Form(""),
    custom_ai_2_base_url: str = Form(""),
    custom_ai_2_model: str = Form(""),
    custom_ai_3_api_key: str = Form(""),
    custom_ai_3_base_url: str = Form(""),
    custom_ai_3_model: str = Form(""),
    custom_ai_4_api_key: str = Form(""),
    custom_ai_4_base_url: str = Form(""),
    custom_ai_4_model: str = Form(""),
    custom_ai_5_api_key: str = Form(""),
    custom_ai_5_base_url: str = Form(""),
    custom_ai_5_model: str = Form(""),
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    from app.config import settings as env_settings

    kept: list[str] = []
    for slot, key, base_url, model in (
        (1, custom_ai_api_key, custom_ai_base_url, custom_ai_model),
        (2, custom_ai_2_api_key, custom_ai_2_base_url, custom_ai_2_model),
        (3, custom_ai_3_api_key, custom_ai_3_base_url, custom_ai_3_model),
        (4, custom_ai_4_api_key, custom_ai_4_base_url, custom_ai_4_model),
        (5, custom_ai_5_api_key, custom_ai_5_base_url, custom_ai_5_model),
    ):
        _save_custom_ai_slot(
            db, slot,
            (key or "").strip(),
            (base_url or "").strip()[:500],
            (model or "").strip()[:200],
            env_settings, kept,
        )
    url = "/settings/search-keys?saved=1"
    if kept:
        url += "&kept=" + ",".join(kept)
    return RedirectResponse(url=url, status_code=303)


# ---- Acquisition settings (admin only) ----
#
# One page for the whole outbound-acquisition setup: the 3 outreach
# templates, the sender mailbox, mining, and AI screening. Every
# value is read at runtime by the worker (templates at send time,
# sender at each hourly outreach run, mining/screening settings at
# each run), so changes take effect without a restart or redeploy.
# A value stored here always beats the env default; clearing a
# field deletes the override (back to the env/shipped default).
# Empty template subject/body keeps the stored text (a template
# with an empty subject cannot be sent); the per-template reset
# button restores the shipped wording.

@router.get("/settings/acquisition")
def acquisition_settings_page(
    request: Request,
    saved: str = "",
    kept: str = "",
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    from app.config import settings as env_settings
    from app.services import acquisition as acq
    from app.services import agnes, candidate_ai, candidate_mining, custom_ai, deepseek, enrichment, hunter

    acq.ensure_templates(db)
    # NOTE: the local name must not be `templates` — the module-level
    # `templates` is the Jinja2Templates instance used below.
    template_rows = (
        db.query(OutreachTemplate)
        .order_by(OutreachTemplate.step.asc())
        .all()
    )
    return templates.TemplateResponse(
        request, "settings/acquisition.html",
        page_ctx(
            request, "acquisition_settings",
            saved=saved == "1",
            kept=_kept_labels(kept),
            templates=template_rows,
            from_email=acq.resolve_from_email(db),
            from_email_override=app_settings.has_setting(
                db, "acquisition_from_email"
            ),
            from_email_env_default=env_settings.acquisition_from_email,
            mining_enabled=candidate_mining.effective_mining_enabled(db),
            mining_interval_hours=candidate_mining.effective_mining_interval_hours(db),
            mining_queries_per_run=candidate_mining.effective_mining_queries_per_run(db),
            mining_queries_text=candidate_mining.queries_as_text(
                candidate_mining.effective_queries(db)
            ),
            mining_queries_count=len(candidate_mining.effective_queries(db)),
            mining_queries_custom=app_settings.has_setting(
                db, "candidate_mining_queries"
            ),
            ai_enabled=candidate_ai.effective_screening_enabled(db),
            ai_engine=candidate_ai.effective_screening_engine(db),
            ai_max_per_run=candidate_ai.effective_screening_max_per_run(db),
            ai_engines=candidate_ai.ENGINES,
            ai_engine_labels=candidate_ai.ENGINE_LABELS,
            agnes_configured=agnes.is_configured(),
            deepseek_configured=deepseek.is_configured(),
            custom_configured=custom_ai.is_configured(db),
            enrich_max_per_run=enrichment.effective_enrichment_max_per_run(db),
            icp_profile=_icp_profile(db),
            outreach_enabled=acq.outreach_enabled(db),
            outreach_daily_cap=acq.outreach_daily_cap(db),
            auto_approve=candidate_mining.auto_approve_settings(db),
            auto_approved_today=candidate_mining.auto_approved_today(db),
            hunter_configured=hunter.is_configured(),
            guide_sections=_ACQUISITION_GUIDE_SECTIONS,
        ),
    )


def _icp_profile(db):
    from app.services import icp as icp_service

    return icp_service.load_icp(db)


_ACQUISITION_GUIDE_SECTIONS = [
    {
        "title": "改动什么时候生效",
        "body": (
            "<p><strong>模板、发件邮箱</strong> — 下一次发信就用新的"
            "（主题、正文、间隔、启用状态都在发送那一刻读取）。</p>"
            "<p><strong>挖矿开关、间隔、词数、词清单</strong> — worker "
            "下一次循环时生效（默认每 5 分钟一轮）。</p>"
            "<p><strong>AI 预审开关、引擎、上限</strong> — 下一轮挖矿的"
            "预审就用新的；已经出过结论的不重跑。</p>"
            "<p>改间隔不改已排好的当前这封；停用某一封后，序列走到"
            "那封就结束，不会跳过它发下一封。</p>"
        ),
    },
]


@router.post("/settings/acquisition")
async def acquisition_settings_save(
    request: Request,
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    import json

    from app.config import settings as env_settings
    from app.services import acquisition as acq
    from app.services import candidate_ai, candidate_mining, enrichment

    form = await request.form()
    kept: list[str] = []

    # --- Outreach templates (steps 1-3) ---
    acq.ensure_templates(db)
    template_rows = (
        db.query(OutreachTemplate)
        .order_by(OutreachTemplate.step.asc())
        .all()
    )
    for t in template_rows:
        subject = (form.get(f"subject_{t.step}") or "").strip()
        if subject:
            t.subject = subject[:500]
        if f"subject_b_{t.step}" in form:
            t.subject_b = (form.get(f"subject_b_{t.step}") or "").strip()[:500]
        body = (form.get(f"body_{t.step}") or "").strip()
        if body:
            t.body = body
        # Step 1's delay input is rendered disabled (never sent):
        # its delay stays as stored — step 1 always sends at once.
        # A non-numeric or out-of-range delay is kept (old value
        # stays, note shown) instead of being silently ignored.
        delay_raw = (form.get(f"delay_{t.step}") or "").strip()
        delay = _parse_int_or_none(delay_raw)
        if delay is not None:
            if 0 <= delay <= 365:
                t.delay_days = delay
            else:
                kept.append(f"delay_{t.step}")
        elif delay_raw != "":
            kept.append(f"delay_{t.step}")
        t.is_active = form.get(f"active_{t.step}") == "on"
        db.add(t)
    db.commit()

    # --- Sender mailbox (empty = clear override, back to env) ---
    sender = (form.get("from_email") or "").strip()
    if sender:
        if "@" not in sender or "." not in sender.split("@", 1)[1]:
            kept.append("from_email")
        else:
            _save_or_clear(
                db, "acquisition_from_email", sender,
                (env_settings.acquisition_from_email or "").strip(),
            )
    else:
        app_settings.delete_setting(db, "acquisition_from_email")

    # --- Mining ---
    mining_on = form.get("mining_enabled") == "on"
    _save_or_clear(
        db, "candidate_mining_enabled",
        "true" if mining_on else "false",
        "true" if env_settings.candidate_mining_enabled else "false",
    )
    interval = _parse_int_or_none(form.get("mining_interval_hours") or "")
    if interval is None and (form.get("mining_interval_hours") or "").strip():
        kept.append("mining_interval")
    elif interval is not None:
        if 1 <= interval <= 720:
            _save_or_clear(
                db, "candidate_mining_interval_hours", str(interval),
                str(env_settings.candidate_mining_interval_hours),
            )
        else:
            kept.append("mining_interval")
    else:
        app_settings.delete_setting(db, "candidate_mining_interval_hours")
    per_run = _parse_int_or_none(form.get("mining_queries_per_run") or "")
    if per_run is None and (form.get("mining_queries_per_run") or "").strip():
        kept.append("mining_per_run")
    elif per_run is not None:
        if 1 <= per_run <= 50:
            _save_or_clear(
                db, "candidate_mining_queries_per_run", str(per_run),
                str(env_settings.candidate_mining_queries_per_run),
            )
        else:
            kept.append("mining_per_run")
    else:
        app_settings.delete_setting(db, "candidate_mining_queries_per_run")
    queries_text = (form.get("mining_queries") or "").strip()
    if queries_text:
        parsed = candidate_mining.parse_query_text(queries_text)
        if parsed is None:
            kept.append("mining_queries")
        elif parsed == list(candidate_mining.MINING_QUERIES):
            app_settings.delete_setting(db, "candidate_mining_queries")
        else:
            app_settings.set_setting(
                db, "candidate_mining_queries",
                json.dumps(parsed, ensure_ascii=False),
            )
    else:
        app_settings.delete_setting(db, "candidate_mining_queries")

    # --- ICP profile + outreach guardrails ---
    from app.services import icp as icp_service

    def _lines(name):
        return [
            line.strip()
            for line in (form.get(name) or "").splitlines()
            if line.strip()
        ]

    icp_data = {}
    if _lines("icp_keywords"):
        icp_data["keywords"] = _lines("icp_keywords")
    if _lines("icp_tier1"):
        icp_data["tier1_countries"] = _lines("icp_tier1")
    if _lines("icp_tier2"):
        icp_data["tier2_countries"] = _lines("icp_tier2")
    for field, key in (
        ("icp_buyer_types", "buyer_types"),
        ("icp_exclude", "exclude"),
        ("icp_profile_text", "profile"),
        ("icp_signals", "signals"),
        ("icp_contact", "contact_target"),
    ):
        value = (form.get(field) or "").strip()
        if value:
            icp_data[key] = value
    weights = {}
    for key in ("category", "email", "import_records", "catalogue", "size"):
        w = _parse_int_or_none(form.get(f"icp_w_{key}") or "")
        if w is not None and 0 <= w <= 10:
            weights[key] = w
        elif (form.get(f"icp_w_{key}") or "").strip():
            kept.append(f"icp_w_{key}")
    if weights:
        icp_data["weights"] = weights
    for field, key in (
        ("icp_auto_enrich", "auto_enrich_threshold"),
        ("icp_approve", "approve_threshold"),
    ):
        v = _parse_int_or_none(form.get(field) or "")
        if v is not None and 0 <= v <= 100:
            icp_data[key] = v
        elif (form.get(field) or "").strip():
            kept.append(field)
    if icp_data:
        icp_service.save_icp(db, icp_data)
        try:
            icp_service.rescore_pending(db)
        except Exception:
            pass
    outreach_on = form.get("outreach_enabled") == "on"
    _save_or_clear(
        db, "outreach_enabled",
        "true" if outreach_on else "false", "false",
    )
    cap = _parse_int_or_none(form.get("outreach_daily_cap") or "")
    if cap is not None and 0 <= cap <= 200:
        _save_or_clear(db, "outreach_daily_cap", str(cap), "10")
    elif (form.get("outreach_daily_cap") or "").strip():
        kept.append("outreach_daily_cap")

    # --- Auto-approve (ICP>=threshold + verified email) ---
    aa_on = form.get("auto_approve_enabled") == "on"
    _save_or_clear(
        db, candidate_mining.AUTO_APPROVE_ENABLED_KEY,
        "1" if aa_on else "0", "1",
    )
    aa_min = _parse_int_or_none(form.get("auto_approve_min_icp") or "")
    if aa_min is not None and 0 <= aa_min <= 100:
        _save_or_clear(
            db, candidate_mining.AUTO_APPROVE_MIN_ICP_KEY, str(aa_min),
            str(candidate_mining.AUTO_APPROVE_DEFAULT_MIN_ICP),
        )
    elif (form.get("auto_approve_min_icp") or "").strip():
        kept.append("auto_approve_min_icp")
    aa_cap = _parse_int_or_none(form.get("auto_approve_daily_cap") or "")
    if aa_cap is not None and 0 <= aa_cap <= 200:
        _save_or_clear(
            db, candidate_mining.AUTO_APPROVE_DAILY_CAP_KEY, str(aa_cap),
            str(candidate_mining.AUTO_APPROVE_DEFAULT_DAILY_CAP),
        )
    elif (form.get("auto_approve_daily_cap") or "").strip():
        kept.append("auto_approve_daily_cap")

    # --- AI screening ---
    ai_on = form.get("ai_enabled") == "on"
    _save_or_clear(
        db, "candidate_ai_screening_enabled",
        "true" if ai_on else "false",
        "true" if env_settings.candidate_ai_screening_enabled else "false",
    )
    engine = (form.get("ai_engine") or "").strip().lower()
    if engine:
        if engine in candidate_ai.ENGINES:
            _save_or_clear(
                db, "candidate_ai_engine", engine,
                (env_settings.candidate_ai_engine or "auto").strip().lower(),
            )
        else:
            kept.append("ai_engine")
    ai_max = _parse_int_or_none(form.get("ai_max_per_run") or "")
    if ai_max is None and (form.get("ai_max_per_run") or "").strip():
        kept.append("ai_max")
    elif ai_max is not None:
        if 0 <= ai_max <= 20:
            _save_or_clear(
                db, "candidate_ai_max_per_run", str(ai_max),
                str(env_settings.candidate_ai_max_per_run),
            )
        else:
            kept.append("ai_max")
    else:
        app_settings.delete_setting(db, "candidate_ai_max_per_run")

    # --- Enrichment (customs pipeline): per-run cap ---
    enrich_max = _parse_int_or_none(form.get("enrich_max_per_run") or "")
    if enrich_max is None and (form.get("enrich_max_per_run") or "").strip():
        kept.append("enrich_max")
    elif enrich_max is not None:
        if 0 <= enrich_max <= 20:
            _save_or_clear(
                db, "candidate_enrichment_max_per_run", str(enrich_max),
                str(env_settings.candidate_enrichment_max_per_run),
            )
        else:
            kept.append("enrich_max")
    else:
        app_settings.delete_setting(db, "candidate_enrichment_max_per_run")

    url = "/settings/acquisition?saved=1"
    if kept:
        url += "&kept=" + ",".join(kept)
    return RedirectResponse(url=url, status_code=303)


@router.post("/settings/acquisition/reset-template")
async def acquisition_reset_template(
    request: Request,
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    """Restore one template step to its shipped wording (subject,
    body, delay) and re-enable it. Other unsaved edits on the page
    are discarded — the reset button submits the form, but only the
    step is acted on."""
    from app.services import acquisition as acq

    form = await request.form()
    try:
        step = int((form.get("step") or "").strip())
    except ValueError:
        step = 0
    acq.ensure_templates(db)
    target = next(
        (d for d in acq.TEMPLATE_DEFINITIONS if d["step"] == step), None
    )
    if target is not None:
        row = (
            db.query(OutreachTemplate)
            .filter(OutreachTemplate.step == step)
            .first()
        )
        if row is not None:
            row.subject = target["subject"]
            row.body = target["body"]
            row.delay_days = target["delay_days"]
            row.is_active = True
            db.add(row)
            db.commit()
    return RedirectResponse(url="/settings/acquisition?saved=1", status_code=303)


# ---- WordPress connection (product-assets sync, admin only) ----

def _wordpress_ctx(request, db, saved=False, error="", test_result=None):
    from app.services import wp_sync

    return page_ctx(
        request, "wordpress_settings",
        config=wp_sync.get_config(db),
        masked_password=wp_sync.masked_password(db),
        saved=saved, error=error, test_result=test_result,
    )


@router.get("/settings/wordpress")
def wordpress_settings_page(
    request: Request,
    saved: str = "",
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    return templates.TemplateResponse(
        request, "settings/wordpress.html",
        _wordpress_ctx(request, db, saved=(saved == "1")),
    )


@router.post("/settings/wordpress")
def wordpress_settings_save(
    request: Request,
    wp_site_url: str = Form(""),
    wp_username: str = Form(""),
    wp_app_password: str = Form(""),
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    from app.services import wp_sync

    try:
        wp_sync.save_config(db, wp_site_url, wp_username, wp_app_password)
    except wp_sync.WpSyncError as exc:
        return templates.TemplateResponse(
            request, "settings/wordpress.html",
            _wordpress_ctx(request, db, error=str(exc)),
            status_code=400,
        )
    return RedirectResponse(url="/settings/wordpress?saved=1", status_code=303)


@router.post("/settings/wordpress/test")
def wordpress_settings_test(
    request: Request,
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    from app.services import wp_sync

    return templates.TemplateResponse(
        request, "settings/wordpress.html",
        _wordpress_ctx(request, db, test_result=wp_sync.test_connection(db)),
    )


# ---- Company Atlas customs source (OAuth connect, admin only) ----
#
# The owner connects once here (Google authorization); tokens are
# stored Fernet-encrypted by app.services.company_atlas and never
# rendered. After that the monthly pull runs automatically from
# customs_auto_pull (24 of 50 free credits). The manual pull
# button forces one pull now and also spends 24 credits.

def _company_atlas_ctx(request, db, connected_flash=False, error="",
                       pulled=""):
    from app.services import company_atlas, customs_sources

    card = next(
        (c for c in customs_sources.registry(db)
         if c["key"] == company_atlas.SOURCE_KEY), {})
    return page_ctx(
        request, "company_atlas_settings",
        connected=company_atlas.is_connected(db),
        connected_at=company_atlas.connected_at(db)[:10],
        connected_flash=connected_flash,
        error=error, pulled=pulled,
        markets=company_atlas.MARKETS,
        plan_credits=company_atlas.PLAN_CREDITS,
        monthly_credits=company_atlas.MONTHLY_CREDITS,
        max_per_market_line=company_atlas.MAX_PER_MARKET_LINE,
        card=card,
    )


@router.get("/settings/company-atlas")
def company_atlas_page(
    request: Request,
    connected: str = "",
    error: str = "",
    pulled: str = "",
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    return templates.TemplateResponse(
        request, "settings/company_atlas.html",
        _company_atlas_ctx(request, db,
                           connected_flash=(connected == "1"),
                           error=error, pulled=pulled),
    )


@router.post("/settings/company-atlas/connect")
def company_atlas_connect(
    request: Request,
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    from app.services import company_atlas

    try:
        url = company_atlas.build_authorization_url(
            db, base_url=str(request.base_url))
    except Exception as exc:  # page-safe message, no secrets
        from urllib.parse import quote

        return RedirectResponse(
            url="/settings/company-atlas?error=" + quote(str(exc)),
            status_code=303)
    return RedirectResponse(url=url, status_code=303)


@router.get("/settings/company-atlas/callback")
def company_atlas_callback(
    request: Request,
    code: str = "",
    state: str = "",
    error: str = "",
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
):
    from urllib.parse import quote

    from app.services import company_atlas

    if error:
        return RedirectResponse(
            url="/settings/company-atlas?error="
            + quote(f"Google 授权未完成（{error}），请重新点连接"),
            status_code=303)
    try:
        company_atlas.handle_callback(
            db, code, state, base_url=str(request.base_url))
    except company_atlas.CompanyAtlasError as exc:
        return RedirectResponse(
            url="/settings/company-atlas?error=" + quote(str(exc)),
            status_code=303)
    log_audit(db, admin, "company_atlas_connect", "customs_source", None,
              "Company Atlas OAuth connected")
    return RedirectResponse(
        url="/settings/company-atlas?connected=1", status_code=303)


@router.post("/settings/company-atlas/disconnect")
def company_atlas_disconnect(
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
):
    from app.services import company_atlas

    company_atlas.disconnect(db)
    log_audit(db, admin, "company_atlas_disconnect", "customs_source",
              None, "Company Atlas tokens removed")
    return RedirectResponse(url="/settings/company-atlas", status_code=303)


@router.post("/settings/company-atlas/pull")
def company_atlas_pull_now(
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
):
    """Force one pull now (spends the 24-credit plan). Admin only;
    not connected / failure comes back as a page message."""
    from urllib.parse import quote

    from app.services import company_atlas, customs_auto_pull

    try:
        stats = customs_auto_pull.pull_company_atlas(db)
    except company_atlas.NotConnected:
        return RedirectResponse(
            url="/settings/company-atlas?error="
            + quote("还没连接：先点「连接 Company Atlas」完成 Google 授权一次"),
            status_code=303)
    except Exception as exc:
        return RedirectResponse(
            url="/settings/company-atlas?error=" + quote(str(exc)),
            status_code=303)
    log_audit(db, admin, "company_atlas_pull", "customs_source", None,
              f"manual pull credits={stats['credits']} "
              f"created={stats['created']}")
    return RedirectResponse(
        url=f"/settings/company-atlas?pulled={stats['created']}",
        status_code=303)
