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

    managed_keys = app_settings.SEARCH_SETTING_KEYS + app_settings.AI_SETTING_KEYS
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
            active_source=candidate_mining.active_source_display(db),
            masked=masked,
            configured=configured,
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
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    for key, value in (
        ("serper_api_key", serper_api_key),
        ("serper_api_key_2", serper_api_key_2),
        ("tavily_api_key", tavily_api_key),
        ("brave_api_key", brave_api_key),
        ("deepseek_api_key", deepseek_api_key),
    ):
        value = (value or "").strip()
        if value:
            app_settings.set_setting(db, key, value)
    return RedirectResponse(url="/settings/search-keys?saved=1", status_code=303)
