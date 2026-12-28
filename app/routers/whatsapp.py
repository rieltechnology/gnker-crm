"""WhatsApp module — chat, accounts, templates (Cloud API).

The webhook (GET/POST /api/whatsapp/webhook) is public: Meta calls it
directly, so it is listed in PUBLIC_PATHS in app/main.py and never
sees a session. Every other route requires login. The webhook POST
verifies X-Hub-Signature-256 against the raw request body before
anything is stored; with no App Secret configured it rejects
everything.
"""

import hashlib
import hmac
import json
import re
import secrets
import shutil
from pathlib import Path
from datetime import datetime

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import (
    Company,
    MessageDirection,
    Opportunity,
    Person,
    User,
    WhatsappAccount,
    WhatsappBroadcast,
    WhatsappBroadcastRecipient,
    WhatsappConversation,
    WhatsappMessage,
    WhatsappTemplate,
    WhatsappWebhookEvent,
)
from app.models.whatsapp import (
    BROADCAST_RECIPIENT_STATUS_LABELS,
    BROADCAST_STATUS_LABELS,
    CONVERSATION_STATUS_LABELS,
    CONVERSATION_STATUSES,
)
from app.rendering import templates
from app.services.profile_rail import build_profile_rail
from app.routers.common import (
    page_ctx,
    paginate_list,
    paginate_query,
    queue_neighbors,
    queue_qs,
    whatsapp_url,
    with_queue,
)

# Queue state preserved across row clicks / sends / actions (batch2).
QUEUE_KEYS = ("account_id", "status", "mine", "q", "unread",
              "overdue", "page", "per_page")
from app.services import (
    whatsapp_api,
    whatsapp_automation,
    whatsapp_broadcast,
    whatsapp_stats,
)
from app.services.whatsapp_pricing import RATE_CARD_DATE, market_for
from app.services.auth import get_admin_user, get_current_user
from app.services.image_store import uploads_dir
from app.services.whatsapp_sync import (
    CONVERSATION_SCAN_LIMIT,
    WAITING_ALERT_HOURS,
    access_token,
    app_secret_source,
    conversation_visible_to,
    download_media_for_message,
    get_app_id,
    get_credentials,
    get_or_create_conversation,
    list_conversations,
    masked_app_secret,
    parse_e164,
    process_webhook_payload,
    refresh_account_status,
    resolve_app_secret,
    save_app_config,
    save_credentials,
    touch_conversation_outbound,
    whatsapp_storage_usage,
    window_status,
)

router = APIRouter(tags=["whatsapp"])

# Prefilled text for the "continue on the phone" (wa.me) handoff. The
# 180 number is the Cloud API number; the chat continues on the 188
# phone, so the customer is told the number is changing.
HANDOFF_TEXT = "您好，我是 GNKER，换这个号码继续跟您聊。"


def _not_visible():
    return PlainTextResponse("会话不存在或无权查看", status_code=404)


# ---- Webhook (public) ----

def _signature_ok(
    raw: bytes, signature: str | None, db: Session | None = None
) -> bool:
    """HMAC-SHA256 of the raw body against the App Secret.

    The DB-stored secret (accounts page, admin-pasted) wins; the env
    WHATSAPP_APP_SECRET is the fallback. Neither set -> reject."""
    secret = resolve_app_secret(db)
    if not secret:
        return False
    if not signature or not signature.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature[len("sha256="):])


@router.get("/api/whatsapp/webhook")
def webhook_verify(request: Request):
    # Meta sends hub.mode / hub.verify_token / hub.challenge as dotted
    # query names, which do not bind to function params — read them
    # from the query string directly.
    params = dict(request.query_params)
    mode = params.get("hub.mode", "")
    token = params.get("hub.verify_token", "")
    challenge = params.get("hub.challenge", "")
    if mode == "subscribe" and token and token == settings.whatsapp_verify_token:
        # Plain text, not JSON — Meta expects the raw challenge back.
        return PlainTextResponse(challenge, status_code=200)
    return PlainTextResponse("forbidden", status_code=403)


@router.post("/api/whatsapp/webhook")
async def webhook_receive(request: Request):
    raw = await request.body()
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        if not _signature_ok(
            raw, request.headers.get("X-Hub-Signature-256"), db
        ):
            return JSONResponse(
                {"detail": "invalid signature"}, status_code=403
            )
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return JSONResponse({"detail": "invalid json"}, status_code=400)
        process_webhook_payload(db, payload)
    finally:
        db.close()
    # Always 200 after verification: a failed parse must not trigger
    # Meta's multi-day retry loop for a payload that will never parse.
    return JSONResponse({"ok": True})


# ---- Helpers ----

def _template_body_text(row: WhatsappTemplate) -> str:
    """The BODY component text of a template (with {{n}} variables)."""
    try:
        components = json.loads(row.components_json or "[]")
    except ValueError:
        return ""
    for component in components:
        if (component or {}).get("type") == "BODY":
            return str(component.get("text") or "")
    return ""


def _render_template_text(row: WhatsappTemplate, params: list[str]) -> str:
    text = _template_body_text(row)
    for i, value in enumerate(params, start=1):
        text = text.replace("{{%d}}" % i, value)
    return text


def _detail_context(
    request: Request,
    db: Session,
    account: WhatsappAccount,
    wa_id: str,
    error: str = "",
    ok: str = "",
) -> dict:
    messages = (
        db.query(WhatsappMessage)
        .filter(
            WhatsappMessage.account_id == account.id,
            WhatsappMessage.wa_id == wa_id,
        )
        # Chronological for the chat UI: incoming rows carry the
        # webhook timestamp (received_at), outgoing rows only have
        # created_at — coalesce so both directions interleave by
        # actual time. (The old received_at-desc + reverse put all
        # outgoing messages at the top of the thread.)
        .order_by(
            func.coalesce(
                WhatsappMessage.received_at, WhatsappMessage.created_at
            ).desc(),
            WhatsappMessage.id.desc(),
        )
        .limit(100)
        .all()
    )
    # Latest 100, shown oldest -> newest. Total kept for the
    # truncation note (共 N 条 · 仅显示最近 100 条).
    messages.reverse()
    messages_total = (
        db.query(WhatsappMessage)
        .filter(
            WhatsappMessage.account_id == account.id,
            WhatsappMessage.wa_id == wa_id,
        )
        .count()
    )
    translate_failed = _ensure_translations(db, messages)
    person = None
    company = None
    for msg in reversed(messages):
        if msg.person_id:
            person = db.get(Person, msg.person_id)
            company = db.get(Company, msg.company_id) if msg.company_id else None
            break
    if person is None:
        # No messages yet (a just-created outbound conversation) or
        # nothing linked: fall back to matching the number against
        # the CRM's contacts so the header still shows who this is.
        company_id, person_id = _match_for(db, wa_id)
        if person_id:
            person = db.get(Person, person_id)
            company = db.get(Company, company_id) if company_id else None
    open_, until = window_status(db, account.id, wa_id)
    approved = (
        db.query(WhatsappTemplate)
        .filter(
            WhatsappTemplate.account_id == account.id,
            WhatsappTemplate.status == "APPROVED",
        )
        .order_by(WhatsappTemplate.name.asc())
        .all()
    )
    people = db.query(Person).order_by(Person.name.asc()).limit(200).all()
    people_total = db.query(Person).count()
    # Opening (or re-rendering) the detail page materializes the
    # management row, so assignment/status/note always have a home.
    conversation = get_or_create_conversation(db, account.id, wa_id)
    users = (
        db.query(User)
        .filter(User.is_active == True)  # noqa: E712
        .order_by(User.display_name.asc(), User.email.asc())
        .all()
    )
    # Right-hand profile pane (three-pane console, batch A): linked
    # company's opportunities (newest first), the number's market
    # bucket as a country hint, and the last few messages as recent
    # activity. All read-only; empty when nothing is linked.
    profile_opportunities = []
    if company is not None:
        profile_opportunities = (
            db.query(Opportunity)
            .filter(Opportunity.company_id == company.id)
            .order_by(Opportunity.updated_at.desc(), Opportunity.id.desc())
            .limit(5)
            .all()
        )
    _bucket, market_label, calling_code = market_for(wa_id)
    return page_ctx(
        request,
        "whatsapp",
        account=account,
        wa_id=wa_id,
        conversation=conversation,
        auto_today=whatsapp_automation.conversation_auto_today(
            db, account.id, wa_id
        ),
        conversation_statuses=CONVERSATION_STATUSES,
        conversation_status_labels=CONVERSATION_STATUS_LABELS,
        users=users,
        messages=messages,
        messages_total=messages_total,
        translate_failed=translate_failed,
        buyer_language=_buyer_language(db, account.id, wa_id),
        person=person,
        company=company,
        profile_opportunities=profile_opportunities,
        profile_rail=build_profile_rail(
            db,
            company.id if company else None,
            person.id if person else None,
            phone_hint=wa_id,
        ),
        rail_next=with_queue(f"/whatsapp/{account.id}/{wa_id}", request, QUEUE_KEYS),
        rail_source="WhatsApp",
        profile_market_label=market_label,
        profile_calling_code=calling_code,
        recent_messages=list(reversed(messages[-5:])),
        window_open=open_,
        window_until=until,
        templates=approved,
        template_bodies={t.id: _template_body_text(t) for t in approved},
        people=people,
        people_total=people_total,
        wa_url=whatsapp_url(wa_id),
        handoff_url=(
            whatsapp_url(wa_id, HANDOFF_TEXT) if wa_id.isdigit() else None
        ),
        error=error,
        ok=ok,
    )


def _accounts_context(request: Request, db: Session, error: str = "", ok: str = "") -> dict:
    accounts = db.query(WhatsappAccount).order_by(WhatsappAccount.id.asc()).all()
    for account in accounts:
        account.template_count = (
            db.query(WhatsappTemplate)
            .filter(WhatsappTemplate.account_id == account.id)
            .count()
        )
    base = (settings.uploads_base_url or "").rstrip("/")
    callback_url = f"{base}/api/whatsapp/webhook" if base else "/api/whatsapp/webhook"
    secret_source = app_secret_source(db)
    return page_ctx(
        request,
        "whatsapp",
        accounts=accounts,
        webhook_callback_url=callback_url,
        verify_token_configured=bool(settings.whatsapp_verify_token),
        app_secret_configured=bool(secret_source),
        app_secret_source=secret_source,
        app_id=get_app_id(db),
        app_secret_masked=masked_app_secret(db),
        storage=whatsapp_storage_usage(db),
        error=error,
        ok=ok,
    )


# ---- Template broadcasts (batch 2, cost guardrails) ----
#
# Owner decision 2026-12-22: switch default OFF, monthly cap
# default $0. Settings + sending are admin-only; drafting and
# previewing are open to any logged-in user. The send button is
# disabled with an explicit reason whenever a guardrail blocks,
# and run_broadcast re-checks everything server-side regardless.

def _broadcast_settings_ctx(db: Session) -> dict:
    settings_ = whatsapp_broadcast.get_broadcast_settings(db)
    spent = whatsapp_broadcast.month_to_date_spend(db)
    return {
        "broadcast_settings": settings_,
        "month_spend_usd": spent,
        "month_remaining_usd": round(
            settings_["monthly_cap_usd"] - spent, 4
        ),
        "rate_card_date": RATE_CARD_DATE,
    }


# --- Official-channel composer upgrade (owner 2026-12-28) ----------
# Same as the QR phone frames: emoji panel (already in template),
# image sending via Meta Cloud API media, and two-way professional
# AI translation (buyer -> Chinese reading aid; Chinese typed ->
# buyer language with preview). 24h window / templates / broadcast
# cap / automation defaults are untouched.

_OFFICIAL_IMAGE_TYPES = (
    (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
)
# Meta Cloud API image messages accept JPEG/PNG, max 5MB.
_OFFICIAL_IMAGE_MAX = 5 * 1024 * 1024


def _sniff_official_image(data: bytes):
    for magic, mime, ext in _OFFICIAL_IMAGE_TYPES:
        if data.startswith(magic):
            return mime, ext
    return None


def _buyer_language(db: Session, account_id: int, wa_id: str) -> str:
    """Buyer language: detected from their messages, dial-code
    fallback (shared table with QR channel), English last."""
    from app.services.language import detect_from_text
    from app.services.whatsapp_qr import language_for_phone

    rows = (
        db.query(WhatsappMessage)
        .filter(
            WhatsappMessage.account_id == account_id,
            WhatsappMessage.wa_id == wa_id,
            WhatsappMessage.direction == MessageDirection.INCOMING,
        )
        .order_by(WhatsappMessage.id)
        .limit(5)
        .all()
    )
    for row in rows:
        code = detect_from_text(row.body_text or "")
        if code:
            return code
    return language_for_phone(wa_id) or "en"


def _chat_context(db: Session, account_id: int, wa_id: str, limit=6):
    rows = (
        db.query(WhatsappMessage)
        .filter(
            WhatsappMessage.account_id == account_id,
            WhatsappMessage.wa_id == wa_id,
        )
        .order_by(WhatsappMessage.id.desc())
        .limit(limit)
        .all()
    )
    out = []
    for row in reversed(rows):
        body = (row.body_zh or row.body_text or "").strip()
        if body:
            speaker = (
                "Buyer"
                if row.direction == MessageDirection.INCOMING
                else "Us"
            )
            out.append((speaker, body))
    return out


def _ensure_translations(db: Session, messages: list, limit=20) -> set:
    """Cache Chinese translations for incoming messages; failures
    return ids, UI shows original + note, reading never blocks."""
    from app.services.language import contains_cjk
    from app.services.translation import (
        TranslateError,
        translate_chat_text,
    )

    failed, done = set(), 0
    for msg in messages:
        if msg.direction != MessageDirection.INCOMING:
            continue
        if (msg.body_zh or "").strip() or not (msg.body_text or "").strip():
            continue
        if contains_cjk(msg.body_text) or msg.msg_type == "system":
            continue
        if done >= limit:
            break
        done += 1
        try:
            msg.body_zh = translate_chat_text(db, msg.body_text, "zh")
        except TranslateError:
            failed.add(msg.id)
    if done:
        db.commit()
    return failed


@router.get("/whatsapp/stats")
def stats_page(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return templates.TemplateResponse(
        request,
        "whatsapp/stats.html",
        page_ctx(
            request, "whatsapp",
            stats=whatsapp_stats.whatsapp_stats(db),
        ),
    )


@router.get("/whatsapp/broadcasts")
def broadcasts_page(
    request: Request,
    saved: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    pagination = paginate_query(
        db.query(WhatsappBroadcast).order_by(WhatsappBroadcast.id.desc()),
        request,
    )
    rows = pagination.items
    accounts = db.query(WhatsappAccount).order_by(WhatsappAccount.id.asc()).all()
    return templates.TemplateResponse(
        request,
        "whatsapp/broadcasts.html",
        page_ctx(
            request,
            "whatsapp",
            broadcasts=rows,
            pagination=pagination,
            account_by_id={a.id: a for a in accounts},
            status_labels=BROADCAST_STATUS_LABELS,
            ok="群发护栏设置已保存。" if saved else "",
            error="",
            **_broadcast_settings_ctx(db),
        ),
    )


@router.post("/whatsapp/broadcasts/settings")
def save_broadcast_settings_endpoint(
    enabled: str = Form(""),
    monthly_cap_usd: str = Form("0"),
    per_send_limit: str = Form("200"),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    try:
        cap = float(monthly_cap_usd or 0)
    except ValueError:
        cap = 0.0
    try:
        limit = int(per_send_limit or 200)
    except ValueError:
        limit = whatsapp_broadcast.DEFAULT_PER_SEND_LIMIT
    whatsapp_broadcast.save_broadcast_settings(
        db, enabled in ("on", "true", "1", "yes"), cap, limit
    )
    return RedirectResponse(url="/whatsapp/broadcasts?saved=1", status_code=303)


# ---- Automation + AI auto-reply (batch 3, default OFF) ----
#
# Master switch default OFF; welcome / keyword / AI separately
# switchable, all default OFF. Auto-replies are free-form text
# inside the 24h window only (never template sends, no spend).
# Settings changes are admin-only; the page itself is readable by
# any logged-in user so the team can see the state.

def _automation_context(request: Request, db: Session, ok: str = "") -> dict:
    settings_ = whatsapp_automation.get_automation_settings(db)
    # Prefill the KB editor from CRM product data on first open;
    # saving stores the edited text and wins from then on.
    if not settings_["kb_text"].strip():
        settings_["kb_text"] = whatsapp_automation.build_default_kb(db)
        settings_["kb_is_default"] = True
    else:
        settings_["kb_is_default"] = False
    return page_ctx(
        request,
        "whatsapp",
        auto_settings=settings_,
        today_counts=whatsapp_automation.today_counts(db),
        error="",
        ok=ok,
    )


@router.get("/whatsapp/automation")
def automation_page(
    request: Request,
    saved: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return templates.TemplateResponse(
        request,
        "whatsapp/automation.html",
        _automation_context(
            request, db, ok="自动化设置已保存。" if saved else ""
        ),
    )


@router.post("/whatsapp/automation/settings")
def save_automation_settings_endpoint(
    enabled: str = Form(""),
    welcome_enabled: str = Form(""),
    welcome_text: str = Form(""),
    ai_enabled: str = Form(""),
    ai_daily_cap: str = Form("5"),
    handoff_keywords: str = Form(""),
    kb_text: str = Form(""),
    burst_wait_seconds: str = Form("8"),
    human_pause_hours: str = Form("12"),
    offhours_enabled: str = Form(""),
    offhours_text: str = Form(""),
    work_start_hour: str = Form("9"),
    work_end_hour: str = Form("18"),
    offhours_interval_minutes: str = Form("60"),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    def _int(value, default):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    cap = _int(ai_daily_cap, whatsapp_automation.DEFAULT_AI_DAILY_CAP)
    whatsapp_automation.save_automation_settings(
        db,
        enabled=enabled in ("on", "true", "1", "yes"),
        welcome_enabled=welcome_enabled in ("on", "true", "1", "yes"),
        welcome_text=welcome_text,
        ai_enabled=ai_enabled in ("on", "true", "1", "yes"),
        ai_daily_cap=cap,
        handoff_keywords=handoff_keywords,
        kb_text=kb_text,
        burst_wait_seconds=_int(
            burst_wait_seconds,
            whatsapp_automation.DEFAULT_BURST_WAIT_SECONDS,
        ),
        human_pause_hours=_int(
            human_pause_hours,
            whatsapp_automation.DEFAULT_HUMAN_PAUSE_HOURS,
        ),
        offhours_enabled=offhours_enabled in ("on", "true", "1", "yes"),
        offhours_text=offhours_text,
        work_start_hour=_int(
            work_start_hour, whatsapp_automation.DEFAULT_WORK_START_HOUR
        ),
        work_end_hour=_int(
            work_end_hour, whatsapp_automation.DEFAULT_WORK_END_HOUR
        ),
        offhours_interval_minutes=_int(
            offhours_interval_minutes,
            whatsapp_automation.DEFAULT_OFFHOURS_INTERVAL_MINUTES,
        ),
    )
    return RedirectResponse(url="/whatsapp/automation?saved=1", status_code=303)


@router.post("/whatsapp/automation/rules")
def add_automation_rule_endpoint(
    keyword: str = Form(""),
    match: str = Form("contains"),
    reply: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    whatsapp_automation.add_rule(db, keyword, match, reply)
    return RedirectResponse(url="/whatsapp/automation?saved=1", status_code=303)


@router.post("/whatsapp/automation/rules/{index}/toggle")
def toggle_automation_rule_endpoint(
    index: int,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    whatsapp_automation.toggle_rule(db, index)
    return RedirectResponse(url="/whatsapp/automation?saved=1", status_code=303)


@router.post("/whatsapp/automation/rules/{index}/delete")
def delete_automation_rule_endpoint(
    index: int,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    whatsapp_automation.delete_rule(db, index)
    return RedirectResponse(url="/whatsapp/automation?saved=1", status_code=303)


def _approved_templates(db: Session, account_id: int) -> list[WhatsappTemplate]:
    return (
        db.query(WhatsappTemplate)
        .filter(
            WhatsappTemplate.account_id == account_id,
            WhatsappTemplate.status == "APPROVED",
        )
        .order_by(WhatsappTemplate.name.asc())
        .all()
    )


def _template_variable_count(row: WhatsappTemplate) -> int:
    numbers = [int(n) for n in re.findall(r"\{\{(\d+)\}\}", _template_body_text(row))]
    return max(numbers) if numbers else 0


def _broadcast_new_context(
    request: Request,
    db: Session,
    account_id: int | None = None,
    error: str = "",
    segment_id: int | None = None,
) -> dict:
    from app.models.engagement import Segment

    segment_rows = db.query(Segment).order_by(Segment.id.desc()).all()
    active_segment = db.get(Segment, segment_id) if segment_id else None
    accounts = db.query(WhatsappAccount).order_by(WhatsappAccount.id.asc()).all()
    account = None
    if account_id:
        account = db.get(WhatsappAccount, account_id)
    if account is None and accounts:
        account = accounts[0]
    approved = _approved_templates(db, account.id) if account else []
    conversations = []
    conversations_total = 0
    if account:
        conversations = (
            db.query(WhatsappConversation)
            .filter(WhatsappConversation.account_id == account.id)
            .order_by(WhatsappConversation.updated_at.desc())
            .limit(200)
            .all()
        )
        conversations_total = (
            db.query(WhatsappConversation)
            .filter(WhatsappConversation.account_id == account.id)
            .count()
        )
    return page_ctx(
        request,
        "whatsapp",
        accounts=accounts,
        account=account,
        templates=approved,
        template_bodies={t.id: _template_body_text(t) for t in approved},
        template_var_counts={t.id: _template_variable_count(t) for t in approved},
        conversations=conversations,
        conversations_total=conversations_total,
        segments=segment_rows,
        active_segment=active_segment,
        error=error,
        ok="",
        **_broadcast_settings_ctx(db),
    )


@router.get("/whatsapp/broadcasts/new")
def broadcast_new_page(
    request: Request,
    account_id: int | None = None,
    segment: int | None = None,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return templates.TemplateResponse(
        request,
        "whatsapp/broadcast_new.html",
        _broadcast_new_context(request, db, account_id, segment_id=segment),
    )


def _parse_broadcast_form(
    db: Session,
    account_id: int,
    template_id: int,
    variables_raw: str,
    conv_wa_ids: list[str],
    pasted_numbers: str,
    marketing_consent: str,
    segment_id: int | None = None,
) -> tuple[WhatsappAccount, WhatsappTemplate, list[str], list[str]]:
    """Validate the shared new/preview/create form fields.

    Raises ValueError with a user-facing message. Recipients are
    normalized to E.164 digits; unparseable pasted lines are
    reported, never silently dropped."""
    account = db.get(WhatsappAccount, account_id)
    if account is None:
        raise ValueError("请先选择发送号码。")
    template = db.get(WhatsappTemplate, template_id)
    if (
        template is None
        or template.account_id != account.id
        or template.status != "APPROVED"
    ):
        raise ValueError("请选择一个已批准（APPROVED）的模板。")
    if (template.category or "").upper() == "MARKETING" and marketing_consent not in (
        "on", "true", "1", "yes",
    ):
        raise ValueError("营销类模板需要客户事先同意接收营销消息，请确认已获得同意后再继续。")
    try:
        variables = json.loads(variables_raw or "[]")
        if not isinstance(variables, list):
            raise ValueError
        variables = [str(v) for v in variables]
    except ValueError:
        variables = []
    needed = _template_variable_count(template)
    variables = (variables + [""] * needed)[:needed] if needed else []
    if any(not v.strip() for v in variables):
        raise ValueError(f"这个模板有 {needed} 个变量，请全部填写。")
    wa_ids: list[str] = []
    for raw in conv_wa_ids or []:
        parsed = parse_e164(raw)
        if parsed:
            wa_ids.append(parsed)
    bad_lines = []
    for line in (pasted_numbers or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parsed = parse_e164(line)
        if parsed:
            wa_ids.append(parsed)
        else:
            bad_lines.append(line)
    if segment_id:
        from app.models.engagement import Segment
        from app.services import segments as segments_service

        segment = db.get(Segment, segment_id)
        if segment is not None:
            wa_ids.extend(segments_service.segment_wa_ids(db, segment))
    if bad_lines:
        raise ValueError(
            "这些号码无法识别（需要带国家区号，如 +49…）："
            + "、".join(bad_lines[:5])
        )
    if not wa_ids:
        raise ValueError("没有收件人，请从已有对话勾选或粘贴号码。")
    return account, template, variables, wa_ids


@router.post("/whatsapp/broadcasts/preview")
def broadcast_preview_page(
    request: Request,
    account_id: int = Form(...),
    template_id: int = Form(...),
    variables_json: str = Form("[]"),
    conv_wa_id: list[str] = Form([]),
    pasted_numbers: str = Form(""),
    marketing_consent: str = Form(""),
    segment_id: int | None = Form(None),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    try:
        account, template, variables, wa_ids = _parse_broadcast_form(
            db, account_id, template_id, variables_json,
            conv_wa_id, pasted_numbers, marketing_consent,
            segment_id=segment_id,
        )
    except ValueError as e:
        return templates.TemplateResponse(
            request,
            "whatsapp/broadcast_new.html",
            _broadcast_new_context(request, db, account_id, error=str(e)),
            status_code=400,
        )
    priced = whatsapp_broadcast.price_recipients(db, template.category, wa_ids)
    sendable = [p for p in priced if not p["skip_reason"]]
    settings_ = whatsapp_broadcast.get_broadcast_settings(db)
    block_reason = whatsapp_broadcast.preview_block_reason(db, priced)
    if len(sendable) > settings_["per_send_limit"]:
        block_reason = (
            f"可发送人数 {len(sendable)} 超过单次上限 "
            f"{settings_['per_send_limit']}，请拆分或调高上限。"
        )
    return templates.TemplateResponse(
        request,
        "whatsapp/broadcast_preview.html",
        page_ctx(
            request,
            "whatsapp",
            account=account,
            template=template,
            template_body=_render_template_text(template, variables),
            variables=variables,
            variables_json=json.dumps(variables, ensure_ascii=False),
            wa_ids=[p["wa_id"] for p in priced],
            priced=priced,
            sendable_count=len(sendable),
            skipped_count=len(priced) - len(sendable),
            opted_out_count=sum(
                1 for p in priced if "opt-out" in (p["skip_reason"] or "")
            ),
            segment_id=segment_id or "",
            breakdown=whatsapp_broadcast.market_breakdown(priced),
            estimated_cost_usd=whatsapp_broadcast.estimate_total(priced),
            block_reason=block_reason,
            marketing_consent=marketing_consent,
            error="",
            ok="",
            **_broadcast_settings_ctx(db),
        ),
    )


@router.post("/whatsapp/broadcasts")
def create_broadcast_endpoint(
    request: Request,
    account_id: int = Form(...),
    template_id: int = Form(...),
    variables_json: str = Form("[]"),
    wa_ids_json: str = Form("[]"),
    marketing_consent: str = Form(""),
    send_now: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    # Sending is admin-only even when bundled with creation; a
    # member asking to send now just gets the draft saved.
    wants_send = send_now in ("on", "true", "1", "yes")
    if wants_send and not user.is_admin:
        return templates.TemplateResponse(
            request,
            "whatsapp/broadcast_new.html",
            _broadcast_new_context(
                request, db, account_id,
                error="只有管理员可以发送群发。你可以先保存草稿，请管理员发送。",
            ),
            status_code=403,
        )
    try:
        wa_ids = json.loads(wa_ids_json or "[]")
        if not isinstance(wa_ids, list):
            raise ValueError
    except ValueError:
        wa_ids = []
    try:
        account, template, variables, parsed_ids = _parse_broadcast_form(
            db, account_id, template_id, variables_json,
            [str(w) for w in wa_ids], "", marketing_consent,
        )
        broadcast = whatsapp_broadcast.create_broadcast(
            db, account.id, template, variables, parsed_ids, user.id
        )
    except ValueError as e:
        return templates.TemplateResponse(
            request,
            "whatsapp/broadcast_new.html",
            _broadcast_new_context(request, db, account_id, error=str(e)),
            status_code=400,
        )
    if wants_send:
        whatsapp_broadcast.run_broadcast(db, broadcast.id)
    return RedirectResponse(
        url=f"/whatsapp/broadcasts/{broadcast.id}", status_code=303
    )


@router.get("/whatsapp/broadcasts/{broadcast_id}")
def broadcast_detail_page(
    request: Request,
    broadcast_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    broadcast = db.get(WhatsappBroadcast, broadcast_id)
    if broadcast is None:
        return RedirectResponse(url="/whatsapp/broadcasts", status_code=303)
    account = db.get(WhatsappAccount, broadcast.account_id)
    recipients = (
        db.query(WhatsappBroadcastRecipient)
        .filter(WhatsappBroadcastRecipient.broadcast_id == broadcast.id)
        .order_by(WhatsappBroadcastRecipient.id.asc())
        .all()
    )
    counts: dict[str, int] = {}
    for r in recipients:
        counts[r.status] = counts.get(r.status, 0) + 1
    try:
        variables = json.loads(broadcast.variables_json or "[]")
    except ValueError:
        variables = []
    return templates.TemplateResponse(
        request,
        "whatsapp/broadcast_detail.html",
        page_ctx(
            request,
            "whatsapp",
            broadcast=broadcast,
            account=account,
            recipients=recipients,
            counts=counts,
            variables=variables,
            status_labels=BROADCAST_STATUS_LABELS,
            recipient_status_labels=BROADCAST_RECIPIENT_STATUS_LABELS,
            block_reason=whatsapp_broadcast.send_block_reason(db, broadcast),
            error="",
            ok="",
            **_broadcast_settings_ctx(db),
        ),
    )


@router.post("/whatsapp/broadcasts/{broadcast_id}/send")
def send_broadcast_endpoint(
    broadcast_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    from app.services.permissions import log_audit
    log_audit(db, user, "broadcast", "whatsapp_broadcast", broadcast_id)
    whatsapp_broadcast.run_broadcast(db, broadcast_id)
    return RedirectResponse(
        url=f"/whatsapp/broadcasts/{broadcast_id}", status_code=303
    )


# ---- Conversation list ----

def _list_context(
    request: Request,
    db: Session,
    user,
    account_id: int | None = None,
    status: str | None = None,
    mine: int | None = None,
    q: str | None = None,
    unread: int | None = None,
    overdue: int | None = None,
) -> dict:
    """Left-pane conversation list context (three-pane console)."""
    accounts = db.query(WhatsappAccount).order_by(WhatsappAccount.id.asc()).all()
    filter_account = db.get(WhatsappAccount, account_id) if account_id else None
    # Unknown status values fall back to "all" instead of erroring —
    # a stale bookmark should still show the inbox.
    status_filter = status if status in CONVERSATION_STATUSES else None
    mine_filter = bool(mine)
    unread_filter = bool(unread)
    overdue_filter = bool(overdue)
    search_q = (q or "").strip()
    all_conversations = list_conversations(
        db, filter_account.id if filter_account else None
    )
    counts = {"all": len(all_conversations), "mine": 0,
              "unread_convs": 0, "unread_total": 0, "overdue": 0}
    for entry in all_conversations:
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
        if entry["unread"]:
            counts["unread_convs"] += 1
            counts["unread_total"] += entry["unread"]
        if entry.get("waiting_overdue"):
            counts["overdue"] += 1
        conv = entry["conversation"]
        if conv is not None and conv.assigned_user_id == user.id:
            counts["mine"] += 1
    filtered = all_conversations
    if status_filter:
        filtered = [e for e in filtered if e["status"] == status_filter]
    if mine_filter:
        filtered = [
            e
            for e in filtered
            if e["conversation"] is not None
            and e["conversation"].assigned_user_id == user.id
        ]
    if unread_filter:
        filtered = [e for e in filtered if e["unread"]]
    if overdue_filter:
        filtered = [e for e in filtered if e.get("waiting_overdue")]
    if search_q:
        needle = search_q.lower()

        def _matches(entry) -> bool:
            haystacks = [
                entry["wa_id"],
                entry["last_message"].customer_name or "",
                entry["person"].name if entry["person"] else "",
                entry["company"].name if entry["company"] else "",
            ]
            return any(needle in h.lower() for h in haystacks)

        filtered = [e for e in filtered if _matches(e)]
    # Conversations are grouped in Python (list_conversations), so the
    # in-memory list is paged, not the message query. Pagination
    # keeps account_id/status/mine/q in the page links.
    pagination = paginate_list(filtered, request)

    def _chip(label, count, overrides, active, alert=False):
        return {"label": label, "count": count, "active": active,
                "alert": alert,
                "href": with_queue("/whatsapp", request, QUEUE_KEYS,
                                   overrides)}

    # Data strip: counts from the same unfiltered-by-chip queue;
    # clicking filters (page resets, account/search kept).
    # Data strip: only what the status tabs do not already count
    # (unread / waiting-overdue), clickable to filter the queue.
    queue_strip = [
        _chip("未读会话", counts["unread_convs"],
              {"unread": "1", "overdue": None, "page": None},
              unread_filter, alert=True),
        _chip(f"超时{WAITING_ALERT_HOURS}h+", counts["overdue"],
              {"overdue": "1", "unread": None, "page": None},
              overdue_filter, alert=True),
    ]
    scan_q = db.query(WhatsappMessage)
    if filter_account:
        scan_q = scan_q.filter(
            WhatsappMessage.account_id == filter_account.id)
    messages_scanned_total = scan_q.count()
    return dict(
        accounts=accounts,
        queue_scan_limit=CONVERSATION_SCAN_LIMIT,
        queue_messages_total=messages_scanned_total,
        filter_account=filter_account,
        conversations=pagination.items,
        pagination=pagination,
        status_filter=status_filter,
        mine_filter=mine_filter,
        unread_filter=unread_filter,
        overdue_filter=overdue_filter,
        search_q=search_q,
        counts=counts,
        queue_qs=queue_qs(request, QUEUE_KEYS),
        queue_strip=queue_strip,
        queue_order=[f"/whatsapp/{e['account_id']}/{e['wa_id']}"
                     for e in filtered],
        conversation_status_labels=CONVERSATION_STATUS_LABELS,
        waiting_alert_hours=WAITING_ALERT_HOURS,
    )


def _console_context(
    request: Request,
    db: Session,
    user,
    selected_account: WhatsappAccount | None = None,
    selected_wa_id: str = "",
    error: str = "",
    ok: str = "",
) -> dict:
    """Three-pane console context: list + optional selected chat.

    Plain links + server render (no fetch partials): selecting a
    conversation is a normal navigation to /whatsapp/{account}/{wa_id},
    which renders the same console with that conversation in the
    center/right panes. Reliable with the existing form-post flows
    (send/status/assign/note all redirect back to the deep link).
    """
    params = request.query_params

    def _int_or_none(value):
        try:
            return int(value) if value else None
        except (TypeError, ValueError):
            return None

    ctx = _list_context(
        request,
        db,
        user,
        account_id=_int_or_none(params.get("account_id")),
        status=params.get("status"),
        mine=_int_or_none(params.get("mine")),
        q=params.get("q"),
        unread=_int_or_none(params.get("unread")),
        overdue=_int_or_none(params.get("overdue")),
    )
    ctx["selected"] = None
    if selected_account is not None and selected_wa_id:
        detail = _detail_context(
            request, db, selected_account, selected_wa_id, error=error, ok=ok
        )
        # Detail keys (account, wa_id, messages, person, ...) sit
        # alongside list keys; drop page_ctx's own keys so the outer
        # page_ctx call below does not get duplicates.
        for key in (
            "request", "app_name", "company_name", "active",
            "current_user", "mail_unread_total",
            "sequence_replies_unread_total", "whatsapp_unread_total",
            "web_chat_unread_total", "agnes_enabled",
        ):
            detail.pop(key, None)
        ctx.update(detail)
        ctx["selected"] = (selected_account.id, selected_wa_id)
        prev_href, next_href = queue_neighbors(
            ctx.pop("queue_order", []),
            f"/whatsapp/{selected_account.id}/{selected_wa_id}",
            request, QUEUE_KEYS,
            ctx["pagination"].per_page if ctx.get("pagination") else 20,
        )
        ctx.update(queue_prev=prev_href, queue_next=next_href,
                   queue_prev_label="上一会话",
                   queue_next_label="下一会话")
    else:
        ctx.pop("queue_order", None)
        ctx.update(error=error, ok=ok)
    return page_ctx(request, "whatsapp", **ctx)


@router.get("/whatsapp")
def chat_list_page(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    return templates.TemplateResponse(
        request,
        "whatsapp/console.html",
        _console_context(request, db, user),
    )


# ---- New outbound conversation ----

@router.get("/whatsapp/new")
def new_conversation_page(
    request: Request,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    accounts = db.query(WhatsappAccount).order_by(WhatsappAccount.id.asc()).all()
    return templates.TemplateResponse(
        request,
        "whatsapp/new.html",
        page_ctx(request, "whatsapp", accounts=accounts, error=""),
    )


@router.post("/whatsapp/new")
def new_conversation(
    request: Request,
    phone: str = Form(""),
    account_id: int | None = Form(None),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    accounts = db.query(WhatsappAccount).order_by(WhatsappAccount.id.asc()).all()

    def _error(message: str):
        return templates.TemplateResponse(
            request,
            "whatsapp/new.html",
            page_ctx(request, "whatsapp", accounts=accounts, error=message),
            status_code=400,
        )

    if not accounts:
        return _error("还没有接入任何 WhatsApp 号码，请先去号码设置加号码。")
    account = db.get(WhatsappAccount, account_id) if account_id else None
    if account is None:
        account = accounts[0]
    wa_id = parse_e164(phone)
    if wa_id is None:
        return _error(
            "号码格式不对：请输入 +86 138… 或其他带国家码的国际号码"
            "（11 位手机号默认 +86）。"
        )
    # Existing conversation for this number on this account? Open it.
    existing = (
        db.query(WhatsappMessage)
        .filter(
            WhatsappMessage.account_id == account.id,
            WhatsappMessage.wa_id == wa_id,
        )
        .first()
    )
    if existing is not None:
        if not conversation_visible_to(db, account.id, wa_id, user):
            return _not_visible()
        return RedirectResponse(
            url=f"/whatsapp/{account.id}/{wa_id}?existing=1", status_code=303
        )
    # No conversation yet: the detail page is the empty state — the
    # agent's first message goes from there (template-only until the
    # customer replies and opens the 24h window). The contact match
    # is resolved lazily by the detail page.
    return RedirectResponse(
        url=f"/whatsapp/{account.id}/{wa_id}?new=1", status_code=303
    )


# ---- Conversation detail ----

@router.get("/whatsapp/{account_id}/{wa_id}")
def chat_detail_page(
    request: Request,
    account_id: int,
    wa_id: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    account = db.get(WhatsappAccount, account_id)
    if account is None:
        return RedirectResponse(url="/whatsapp", status_code=303)
    if not conversation_visible_to(db, account.id, wa_id, user):
        return _not_visible()
    # Opening a conversation marks its incoming messages read.
    unread = (
        db.query(WhatsappMessage)
        .filter(
            WhatsappMessage.account_id == account.id,
            WhatsappMessage.wa_id == wa_id,
            WhatsappMessage.direction == MessageDirection.INCOMING,
            WhatsappMessage.is_read == False,  # noqa: E712
        )
        .all()
    )
    for msg in unread:
        msg.is_read = True
        db.add(msg)
    if unread:
        db.commit()
    ok = ""
    if request.query_params.get("new") == "1":
        ok = "新对话已创建：客户还没回消息，24 小时窗口未开启，只能先发已批准的模板消息。"
    elif request.query_params.get("existing") == "1":
        ok = "该号码已有对话，已直接打开。"
    return templates.TemplateResponse(
        request,
        "whatsapp/console.html",
        _console_context(request, db, user, account, wa_id, ok=ok),
    )


@router.post("/whatsapp/{account_id}/{wa_id}/send")
async def send_message(
    request: Request,
    account_id: int,
    wa_id: str,
    kind: str = Form("text"),
    body: str = Form(""),
    template_name: str = Form(""),
    template_language: str = Form("en_US"),
    param1: str = Form(""),
    param2: str = Form(""),
    param3: str = Form(""),
    param4: str = Form(""),
    marketing_consent: str = Form(""),
    auto_translate: str = Form(""),
    preview_text: str = Form(""),
    preview_source: str = Form(""),
    image: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    account = db.get(WhatsappAccount, account_id)
    if account is None:
        return RedirectResponse(url="/whatsapp", status_code=303)
    if not conversation_visible_to(db, account.id, wa_id, user):
        return _not_visible()
    url = with_queue(f"/whatsapp/{account.id}/{wa_id}", request, QUEUE_KEYS)

    def _error(message: str):
        return templates.TemplateResponse(
            request,
            "whatsapp/console.html",
            _console_context(request, db, user, account, wa_id, error=message),
            status_code=400,
        )

    token = access_token(account)
    if not token:
        return _error("这个号码没有保存 System User token，请先在号码设置页填写。")
    params = [p for p in (param1, param2, param3, param4) if p != ""]
    if kind == "template":
        template = (
            db.query(WhatsappTemplate)
            .filter(
                WhatsappTemplate.account_id == account.id,
                WhatsappTemplate.name == template_name.strip(),
                WhatsappTemplate.language == (template_language or "en_US"),
            )
            .first()
        )
        if template is None or template.status != "APPROVED":
            return _error("请选择一个已批准（APPROVED）的模板。")
        # Marketing templates additionally need the customer's prior
        # consent (WhatsApp policy). There is no consent ledger yet —
        # the sender confirms per send with the checkbox in the form;
        # the server refuses the send without it.
        if (template.category or "").upper() == "MARKETING" and marketing_consent not in (
            "on",
            "true",
            "1",
            "yes",
        ):
            return _error("营销类模板需要客户事先同意接收营销消息，请确认已获得同意后再发送。")
        try:
            wamid = whatsapp_api.send_template(
                account.phone_number_id, token, wa_id,
                template.name, template.language, params,
            )
        except whatsapp_api.WhatsAppApiError as e:
            row = WhatsappMessage(
                account_id=account.id,
                provider_id=None,
                direction=MessageDirection.OUTGOING,
                wa_id=wa_id,
                body_text=_render_template_text(template, params),
                msg_type="template",
                template_name=template.name,
                template_language=template.language,
                category=(template.category or "").lower(),
                status="failed",
                status_error=str(e)[:500],
                received_at=None,
            )
            company_id, person_id = _match_for(db, wa_id)
            row.company_id, row.person_id = company_id, person_id
            db.add(row)
            db.commit()
            return _error(str(e))
        row = WhatsappMessage(
            account_id=account.id,
            provider_id=wamid,
            direction=MessageDirection.OUTGOING,
            wa_id=wa_id,
            body_text=_render_template_text(template, params),
            msg_type="template",
            template_name=template.name,
            template_language=template.language,
            category=(template.category or "").lower(),
            status="sent",
            received_at=None,
        )
        company_id, person_id = _match_for(db, wa_id)
        row.company_id, row.person_id = company_id, person_id
        db.add(row)
        db.commit()
        # Successful reply: pending -> following on the management row.
        touch_conversation_outbound(db, account.id, wa_id)
        return RedirectResponse(url=url, status_code=303)

    # Free-form text/image: only inside the 24h window.
    open_, _until = window_status(db, account.id, wa_id)
    if not open_:
        return _error("24 小时窗口已关闭，不能发自由文本/图片，请用已批准的模板消息。")
    text = (body or "").strip()
    image_data = b""
    image_mime = image_ext = ""
    if image is not None and image.filename:
        image_data = await image.read()
        if len(image_data) > _OFFICIAL_IMAGE_MAX:
            return _error("图片超过 5MB（Meta 图片消息上限），请压缩后再发。")
        sniffed = _sniff_official_image(image_data)
        if sniffed is None:
            return _error("官方通道图片只支持 JPG / PNG（Meta 限制）。")
        image_mime, image_ext = sniffed
    if not text and not image_data:
        return _error("消息内容不能为空。")
    # Chinese typed -> buyer language (preview reviewed = sent as-is;
    # translation failure = not sent, never machine-send blind).
    sent_text, original_body = text, ""
    if auto_translate == "1" and text:
        from app.services.language import contains_cjk

        if contains_cjk(text):
            target = _buyer_language(db, account.id, wa_id)
            if target != "zh":
                if preview_text.strip() and preview_source.strip() == text:
                    sent_text = preview_text.strip()
                else:
                    from app.services.translation import (
                        TranslateError,
                        translate_chat_text,
                    )

                    try:
                        sent_text = translate_chat_text(
                            db, text, target,
                            context=_chat_context(db, account.id, wa_id),
                        )
                    except TranslateError:
                        return _error(
                            "自动翻译失败，消息未发送。请重试，或关掉"
                            "「翻译发送」改用外语直发。"
                        )
                original_body = text
    media_path = ""
    try:
        if image_data:
            media_id = whatsapp_api.upload_media(
                account.phone_number_id, token, image_data,
                image_mime, f"image{image_ext}",
            )
            wamid = whatsapp_api.send_image(
                account.phone_number_id, token, wa_id,
                media_id, sent_text,
            )
        else:
            media_id = ""
            wamid = whatsapp_api.send_text(
                account.phone_number_id, token, wa_id, sent_text
            )
    except whatsapp_api.WhatsAppApiError as e:
        status = "queued" if "网络错误" in str(e) else "failed"
        row = WhatsappMessage(
            account_id=account.id, provider_id=None,
            direction=MessageDirection.OUTGOING, wa_id=wa_id,
            body_text=sent_text, original_body=original_body,
            msg_type="image" if image_data else "text",
            category="service", status=status,
            status_error=str(e)[:500], received_at=None,
        )
        row.company_id, row.person_id = _match_for(db, wa_id)
        db.add(row)
        db.commit()
        return _error(str(e))
    if image_data:
        rel = (
            f"whatsapp/{account.id}/{wa_id}/"
            f"{secrets.token_hex(8)}{image_ext}"
        )
        dest = Path(settings.uploads_dir) / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(image_data)
        media_path = rel
    row = WhatsappMessage(
        account_id=account.id, provider_id=wamid,
        direction=MessageDirection.OUTGOING, wa_id=wa_id,
        body_text=sent_text, original_body=original_body,
        msg_type="image" if image_data else "text",
        media_id=media_id if image_data else "",
        media_mime=image_mime, media_path=media_path,
        category="service", status="sent", received_at=None,
    )
    row.company_id, row.person_id = _match_for(db, wa_id)
    db.add(row)
    db.commit()
    touch_conversation_outbound(db, account.id, wa_id)
    whatsapp_automation.pause_ai_for_human(db, account.id, wa_id)
    return RedirectResponse(url=url, status_code=303)


@router.post("/whatsapp/{account_id}/{wa_id}/translate-preview")
def translate_preview(
    account_id: int,
    wa_id: str,
    text: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """Preview buyer-language translation before sending."""
    from app.services.language import contains_cjk, language_name
    from app.services.translation import (
        TranslateError,
        translate_chat_text,
    )

    account = db.get(WhatsappAccount, account_id)
    if account is None or not conversation_visible_to(
        db, account.id, wa_id, user
    ):
        return JSONResponse(
            {"ok": False, "error": "会话不存在或无权查看"}, status_code=404
        )
    body = (text or "").strip()
    if not body:
        return JSONResponse(
            {"ok": False, "error": "先输入中文消息再预览译文。"},
            status_code=400,
        )
    target = _buyer_language(db, account.id, wa_id)
    if target == "zh" or not contains_cjk(body):
        return {"ok": True, "target": target,
                "target_name": language_name(target),
                "translated": body, "unchanged": True}
    try:
        translated = translate_chat_text(
            db, body, target,
            context=_chat_context(db, account.id, wa_id),
        )
    except TranslateError as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=502
        )
    return {"ok": True, "target": target,
            "target_name": language_name(target),
            "translated": translated, "unchanged": False}

@router.post("/whatsapp/{account_id}/{wa_id}/handoff")
def handoff_to_phone(
    request: Request,
    account_id: int,
    wa_id: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    """'在手机上继续聊' — record a system note in the conversation,
    then leave for wa.me so the chat continues on the 188 phone.

    The wa.me link addresses the CUSTOMER's number; the sender is
    whichever WhatsApp account opens the link (the 188 phone), so
    later messages no longer land in the workbench — the note is the
    trace that the conversation moved.
    """
    account = db.get(WhatsappAccount, account_id)
    if account is None or not wa_id.isdigit():
        return RedirectResponse(url="/whatsapp", status_code=303)
    if not conversation_visible_to(db, account.id, wa_id, user):
        return _not_visible()
    company_id, person_id = _match_for(db, wa_id)
    db.add(
        WhatsappMessage(
            account_id=account.id,
            provider_id=None,
            direction=MessageDirection.OUTGOING,
            wa_id=wa_id,
            body_text="已转手机继续聊",
            msg_type="system",
            status="system",
            is_read=True,
            company_id=company_id,
            person_id=person_id,
            received_at=datetime.utcnow(),
        )
    )
    db.commit()
    return RedirectResponse(
        url=whatsapp_url(wa_id, HANDOFF_TEXT), status_code=303
    )


def _match_for(db: Session, wa_id: str) -> tuple[int | None, int | None]:
    from app.services.whatsapp_sync import match_person_company

    return match_person_company(db, wa_id)


@router.post("/whatsapp/{account_id}/{wa_id}/read")
def mark_conversation_read(
    request: Request,
    account_id: int,
    wa_id: str,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not conversation_visible_to(db, account_id, wa_id, user):
        return _not_visible()
    unread = (
        db.query(WhatsappMessage)
        .filter(
            WhatsappMessage.account_id == account_id,
            WhatsappMessage.wa_id == wa_id,
            WhatsappMessage.direction == MessageDirection.INCOMING,
            WhatsappMessage.is_read == False,  # noqa: E712
        )
        .all()
    )
    for msg in unread:
        msg.is_read = True
        db.add(msg)
    if unread:
        db.commit()
    return RedirectResponse(url=with_queue(f"/whatsapp/{account_id}/{wa_id}", request, QUEUE_KEYS), status_code=303)


@router.post("/whatsapp/{account_id}/{wa_id}/link")
def link_conversation(
    request: Request,
    account_id: int,
    wa_id: str,
    person_id: int = Form(...),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    if not conversation_visible_to(db, account_id, wa_id, user):
        return _not_visible()
    person = db.get(Person, person_id)
    if person is not None:
        rows = (
            db.query(WhatsappMessage)
            .filter(
                WhatsappMessage.account_id == account_id,
                WhatsappMessage.wa_id == wa_id,
            )
            .all()
        )
        for row in rows:
            row.person_id = person.id
            row.company_id = person.company_id
            db.add(row)
        db.commit()
    return RedirectResponse(url=with_queue(f"/whatsapp/{account_id}/{wa_id}", request, QUEUE_KEYS), status_code=303)


# ---- Conversation management (assign / status / internal note) ----

def _management_conversation(
    db: Session, account_id: int, wa_id: str, user=None
) -> WhatsappConversation | None:
    """Conversation row for a management POST, or None when the
    account does not exist / the conversation is assigned to
    another salesperson (the caller answers 404)."""
    account = db.get(WhatsappAccount, account_id)
    if account is None:
        return None
    if not conversation_visible_to(db, account.id, wa_id, user):
        return None
    return get_or_create_conversation(db, account.id, wa_id)


@router.post("/whatsapp/{account_id}/{wa_id}/assign")
def assign_conversation(
    request: Request,
    account_id: int,
    wa_id: str,
    assigned_user_id: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    conversation = _management_conversation(db, account_id, wa_id, user)
    if conversation is None:
        return PlainTextResponse("会话不存在或无权查看", status_code=404)
    raw = (assigned_user_id or "").strip()
    if raw in ("", "0"):
        conversation.assigned_user_id = None
    else:
        try:
            target_id = int(raw)
        except ValueError:
            return PlainTextResponse("指派人无效", status_code=400)
        target = db.get(User, target_id)
        if target is None or not target.is_active:
            return PlainTextResponse("指派人无效", status_code=400)
        conversation.assigned_user_id = target.id
    conversation.updated_at = datetime.utcnow()
    db.add(conversation)
    db.commit()
    return RedirectResponse(url=with_queue(f"/whatsapp/{account_id}/{wa_id}", request, QUEUE_KEYS), status_code=303)


@router.post("/whatsapp/{account_id}/{wa_id}/status")
def set_conversation_status(
    request: Request,
    account_id: int,
    wa_id: str,
    status: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    conversation = _management_conversation(db, account_id, wa_id, user)
    if conversation is None:
        return PlainTextResponse("会话不存在或无权查看", status_code=404)
    if status not in CONVERSATION_STATUSES:
        return PlainTextResponse("状态无效", status_code=400)
    conversation.status = status
    conversation.updated_at = datetime.utcnow()
    db.add(conversation)
    db.commit()
    return RedirectResponse(url=with_queue(f"/whatsapp/{account_id}/{wa_id}", request, QUEUE_KEYS), status_code=303)


@router.post("/whatsapp/{account_id}/{wa_id}/note")
def save_conversation_note(
    request: Request,
    account_id: int,
    wa_id: str,
    internal_note: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    conversation = _management_conversation(db, account_id, wa_id, user)
    if conversation is None:
        return PlainTextResponse("会话不存在或无权查看", status_code=404)
    conversation.internal_note = internal_note or ""
    conversation.updated_at = datetime.utcnow()
    db.add(conversation)
    db.commit()
    return RedirectResponse(url=with_queue(f"/whatsapp/{account_id}/{wa_id}", request, QUEUE_KEYS), status_code=303)


@router.post("/whatsapp/{account_id}/{wa_id}/snooze")
def snooze_conversation(
    request: Request,
    account_id: int,
    wa_id: str,
    option: str = Form("tomorrow"),
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    from app.services import attention

    conversation = _management_conversation(db, account_id, wa_id, user)
    if conversation is None:
        return PlainTextResponse("会话不存在或无权查看", status_code=404)
    try:
        conversation.snoozed_until = attention.snooze_until(option)
    except ValueError:
        return PlainTextResponse("稍后处理选项无效", status_code=400)
    conversation.updated_at = datetime.utcnow()
    db.add(conversation)
    db.commit()
    return RedirectResponse(url=with_queue(f"/whatsapp/{account_id}/{wa_id}", request, QUEUE_KEYS), status_code=303)


@router.post("/whatsapp/messages/{message_id}/retry-media")
def retry_media(
    request: Request,
    message_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    msg = db.get(WhatsappMessage, message_id)
    if msg is not None and not conversation_visible_to(
        db, msg.account_id, msg.wa_id, user
    ):
        return _not_visible()
    if msg is not None and msg.media_id and not msg.media_path:
        account = db.get(WhatsappAccount, msg.account_id)
        if account is not None:
            download_media_for_message(db, msg, account)
            return RedirectResponse(
                url=with_queue(f"/whatsapp/{msg.account_id}/{msg.wa_id}",
                               request, QUEUE_KEYS),
                status_code=303,
            )
    return RedirectResponse(url="/whatsapp", status_code=303)


# ---- Accounts (settings) ----

@router.get("/whatsapp/qr-channel")
@router.post("/whatsapp/qr-channel/enable")
@router.post("/whatsapp/qr-channel/disable")
def qr_channel_moved():
    """扫码通道已与官方通道完全分隔，独立页面在 /whatsapp-qr
    （app/routers/whatsapp_qr.py）。旧路径只做 303 跳转。"""
    return RedirectResponse(url="/whatsapp-qr", status_code=303)


@router.get("/whatsapp/accounts")
def accounts_page(
    request: Request,
    saved: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    ok = "应用密钥设置已保存。" if saved == "1" else ""
    return templates.TemplateResponse(
        request,
        "whatsapp/accounts.html",
        _accounts_context(request, db, ok=ok),
    )


@router.post("/whatsapp/accounts/app-config")
def save_app_config_endpoint(
    request: Request,
    app_id: str = Form(""),
    app_secret: str = Form(""),
    clear_app_secret: str = Form(""),
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
):
    """Admin-only: Meta app id + App Secret for webhook verification.

    The secret is stored Fernet-encrypted and never rendered back;
    an empty field keeps the stored value, the clear checkbox
    removes it (env fallback then applies)."""
    save_app_config(
        db, app_id, app_secret, clear_secret=clear_app_secret == "1"
    )
    return RedirectResponse(url="/whatsapp/accounts?saved=1", status_code=303)


@router.post("/whatsapp/accounts")
def add_account(
    request: Request,
    name: str = Form(...),
    phone_number: str = Form(...),
    phone_number_id: str = Form(...),
    waba_id: str = Form(...),
    access_token_value: str = Form(...),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    from app.services.whatsapp_sync import normalize_phone

    digits = normalize_phone(phone_number)
    pnid = phone_number_id.strip()
    error = ""
    if not digits:
        error = "请填写号码（数字）"
    elif not pnid:
        error = "请填写 Phone Number ID"
    elif not access_token_value.strip():
        error = "请填写 System User token"
    if not error:
        clash = (
            db.query(WhatsappAccount)
            .filter(
                (WhatsappAccount.phone_number == digits)
                | (WhatsappAccount.phone_number_id == pnid)
            )
            .first()
        )
        if clash is not None:
            error = "这个号码或 Phone Number ID 已经加过了"
    if error:
        return templates.TemplateResponse(
            request,
            "whatsapp/accounts.html",
            _accounts_context(request, db, error=error),
            status_code=400,
        )
    account = WhatsappAccount(
        name=name.strip() or digits,
        phone_number=digits,
        phone_number_id=pnid,
        waba_id=waba_id.strip(),
    )
    db.add(account)
    db.flush()
    save_credentials(db, account, {"access_token": access_token_value.strip()})
    # Verify connectivity right away: fill in the live display name
    # and status when Meta answers; keep the account either way.
    ok_msg = "号码已保存。"
    try:
        refresh_account_status(db, account)
        ok_msg = "号码已保存，并从 Meta 拉到了最新状态。"
    except whatsapp_api.WhatsAppApiError as e:
        account.last_sync_error = str(e)[:500]
        db.add(account)
        db.commit()
        ok_msg = f"号码已保存，但连接 Meta 失败：{e}（请检查三件套后点“刷新状态”）"
    return templates.TemplateResponse(
        request,
        "whatsapp/accounts.html",
        _accounts_context(request, db, ok=ok_msg),
    )


@router.post("/whatsapp/accounts/{account_id}/refresh")
def refresh_account(
    account_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    account = db.get(WhatsappAccount, account_id)
    if account is not None:
        try:
            refresh_account_status(db, account)
        except whatsapp_api.WhatsAppApiError as e:
            account.last_sync_error = str(e)[:500]
            db.add(account)
            db.commit()
    return RedirectResponse(url="/whatsapp/accounts", status_code=303)


@router.post("/whatsapp/accounts/{account_id}/display-name")
def submit_display_name_page(
    request: Request,
    account_id: int,
    new_display_name: str = Form(...),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    account = db.get(WhatsappAccount, account_id)
    if account is None:
        return RedirectResponse(url="/whatsapp/accounts", status_code=303)
    token = access_token(account)
    if not token:
        return templates.TemplateResponse(
            request,
            "whatsapp/accounts.html",
            _accounts_context(request, db, error="这个号码没有保存 System User token，请先重新填写。"),
            status_code=400,
        )
    try:
        whatsapp_api.submit_display_name(
            account.phone_number_id, token, new_display_name
        )
    except whatsapp_api.WhatsAppApiError as e:
        return templates.TemplateResponse(
            request,
            "whatsapp/accounts.html",
            _accounts_context(request, db, error=str(e)),
            status_code=400,
        )
    account.new_display_name = new_display_name.strip()
    account.new_name_status = "PENDING_REVIEW"
    db.add(account)
    db.commit()
    return templates.TemplateResponse(
        request,
        "whatsapp/accounts.html",
        _accounts_context(
            request, db,
            ok="显示名称已提交审核（Meta 一般几分钟到 3 小时出结果，旧名称继续生效）。",
        ),
    )


@router.post("/whatsapp/accounts/{account_id}/re-register")
def re_register_page(
    request: Request,
    account_id: int,
    pin: str = Form(...),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    account = db.get(WhatsappAccount, account_id)
    if account is None:
        return RedirectResponse(url="/whatsapp/accounts", status_code=303)
    # The button is only shown when the rename was approved; enforce
    # it server-side too.
    if account.new_name_status != "APPROVED":
        return templates.TemplateResponse(
            request,
            "whatsapp/accounts.html",
            _accounts_context(request, db, error="只有显示名称改名批复后才能重新注册。"),
            status_code=400,
        )
    token = access_token(account)
    if not token:
        return templates.TemplateResponse(
            request,
            "whatsapp/accounts.html",
            _accounts_context(request, db, error="这个号码没有保存 System User token，请先重新填写。"),
            status_code=400,
        )
    try:
        whatsapp_api.register_phone_number(account.phone_number_id, token, pin)
    except whatsapp_api.WhatsAppApiError as e:
        return templates.TemplateResponse(
            request,
            "whatsapp/accounts.html",
            _accounts_context(request, db, error=str(e)),
            status_code=400,
        )
    # PIN was used for this one call only and is never stored.
    if account.new_display_name:
        account.display_name = account.new_display_name
    account.name_status = "APPROVED"
    account.new_display_name = ""
    account.new_name_status = ""
    db.add(account)
    db.commit()
    return templates.TemplateResponse(
        request,
        "whatsapp/accounts.html",
        _accounts_context(request, db, ok="号码已重新注册，新显示名称已生效。"),
    )


@router.post("/whatsapp/accounts/{account_id}/delete")
def delete_account(
    account_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    account = db.get(WhatsappAccount, account_id)
    if account is not None:
        # CRM-side only: messages, templates and events go away; the
        # number stays registered at Meta (deregistering is a separate,
        # high-risk action done in Meta's own console).
        db.query(WhatsappMessage).filter(
            WhatsappMessage.account_id == account.id
        ).delete()
        db.query(WhatsappTemplate).filter(
            WhatsappTemplate.account_id == account.id
        ).delete()
        db.query(WhatsappWebhookEvent).filter(
            WhatsappWebhookEvent.account_id == account.id
        ).delete()
        media_dir = uploads_dir() / "whatsapp" / str(account.id)
        try:
            shutil.rmtree(media_dir)
        except OSError:
            pass
        db.delete(account)
        db.commit()
    return RedirectResponse(url="/whatsapp/accounts", status_code=303)


@router.get("/api/whatsapp/accounts/{account_id}/templates")
def approved_templates_json(
    account_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    rows = (
        db.query(WhatsappTemplate)
        .filter(
            WhatsappTemplate.account_id == account_id,
            WhatsappTemplate.status == "APPROVED",
        )
        .order_by(WhatsappTemplate.name.asc())
        .all()
    )
    return JSONResponse(
        {
            "templates": [
                {
                    "name": row.name,
                    "language": row.language,
                    "category": row.category,
                    "body": _template_body_text(row),
                }
                for row in rows
            ]
        }
    )


# ---- Templates ----

@router.get("/whatsapp/templates")
def templates_page(
    request: Request,
    account_id: int | None = None,
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    accounts = db.query(WhatsappAccount).order_by(WhatsappAccount.id.asc()).all()
    query = db.query(WhatsappTemplate)
    if account_id:
        query = query.filter(WhatsappTemplate.account_id == account_id)
    rows = query.order_by(WhatsappTemplate.name.asc()).all()
    account_by_id = {a.id: a for a in accounts}
    return templates.TemplateResponse(
        request,
        "whatsapp/templates.html",
        page_ctx(
            request,
            "whatsapp",
            accounts=accounts,
            account_id=account_id,
            templates=rows,
            account_by_id=account_by_id,
            template_bodies={t.id: _template_body_text(t) for t in rows},
            error="",
            ok="",
        ),
    )


@router.post("/whatsapp/templates")
def create_template_page(
    request: Request,
    account_id: int = Form(...),
    name: str = Form(...),
    language: str = Form("en_US"),
    category: str = Form("UTILITY"),
    body: str = Form(...),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    account = db.get(WhatsappAccount, account_id)
    accounts = db.query(WhatsappAccount).order_by(WhatsappAccount.id.asc()).all()
    rows = db.query(WhatsappTemplate).order_by(WhatsappTemplate.name.asc()).all()
    account_by_id = {a.id: a for a in accounts}

    def _render(error: str = "", ok: str = ""):
        return templates.TemplateResponse(
            request,
            "whatsapp/templates.html",
            page_ctx(
                request,
                "whatsapp",
                accounts=accounts,
                account_id=account_id,
                templates=db.query(WhatsappTemplate).order_by(WhatsappTemplate.name.asc()).all(),
                account_by_id=account_by_id,
                template_bodies={
                    t.id: _template_body_text(t)
                    for t in db.query(WhatsappTemplate).all()
                },
                error=error,
                ok=ok,
            ),
            status_code=400 if error else 200,
        )

    if account is None:
        return _render(error="请先选择号码。")
    token = access_token(account)
    if not token:
        return _render(error="这个号码没有保存 System User token，请先在号码设置页填写。")
    try:
        created = whatsapp_api.create_template(
            account.waba_id, token, name, language, category, body
        )
    except whatsapp_api.WhatsAppApiError as e:
        return _render(error=str(e))
    row = (
        db.query(WhatsappTemplate)
        .filter(
            WhatsappTemplate.account_id == account.id,
            WhatsappTemplate.name == name.strip().lower(),
            WhatsappTemplate.language == (language or "en_US"),
        )
        .first()
    )
    if row is None:
        row = WhatsappTemplate(
            account_id=account.id,
            name=name.strip().lower(),
            language=language or "en_US",
        )
        db.add(row)
    row.meta_template_id = str(created.get("id") or row.meta_template_id)
    row.category = str(created.get("category") or category)
    row.status = str(created.get("status") or "PENDING")
    row.components_json = json.dumps(
        [{"type": "BODY", "text": body.strip()}], ensure_ascii=False
    )
    row.last_synced_at = None
    db.add(row)
    db.commit()
    return _render(ok="模板已提交 Meta 审核（最长约 24 小时），审核结果会通过 webhook 更新到这里。")



@router.post("/whatsapp/templates/{template_id}/delete")
def delete_template_page(
    template_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    """Admin-only: remove the local template record.

    Meta-side template is not deleted (no delete call wired up);
    a later status refresh may re-sync it from Meta.
    """
    row = db.get(WhatsappTemplate, template_id)
    if row is not None:
        db.delete(row)
        db.commit()
    return RedirectResponse(url="/whatsapp/templates", status_code=303)
