"""WhatsApp template broadcasts (batch 2) with cost guardrails.

Owner decision 2026-12-22: the monthly cap starts at $0 and the
broadcast switch defaults OFF — functionality only, nothing may
spend money until the owner raises the cap himself in settings.
Every send path re-checks switch + cap (before the run and before
each recipient), so lowering the cap or flipping the switch
mid-send stops the run at the next recipient.

Spend accounting is an ESTIMATE: Meta bills per delivered message
by category + recipient country (app/services/whatsapp_pricing.py),
so month-to-date spend = sum of estimated unit prices of
recipients with status sent/delivered/read whose sent_at falls in
the current calendar month (UTC, like every stored datetime).
"""

import json
from datetime import datetime

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import (
    MessageDirection,
    WhatsappBroadcast,
    WhatsappBroadcastRecipient,
    WhatsappMessage,
    WhatsappTemplate,
)
from app.models.whatsapp import (
    BROADCAST_STATUS_BLOCKED,
    BROADCAST_STATUS_DONE,
    BROADCAST_STATUS_DRAFT,
    BROADCAST_STATUS_SENDING,
    CONVERSATION_STATUS_FOLLOWING,
)
from app.services import app_settings, whatsapp_api
from app.services.whatsapp_pricing import price_recipient
from app.services.whatsapp_sync import (
    access_token,
    get_or_create_conversation,
    match_person_company,
)

ENABLED_SETTING_KEY = "whatsapp_broadcast_enabled"
MONTHLY_CAP_SETTING_KEY = "whatsapp_broadcast_monthly_cap_usd"
PER_SEND_LIMIT_SETTING_KEY = "whatsapp_broadcast_per_send_limit"

DEFAULT_MONTHLY_CAP_USD = 0.0
DEFAULT_PER_SEND_LIMIT = 200
MAX_PER_SEND_LIMIT = 2000

# Recipient statuses that count against the monthly cap estimate.
SPEND_STATUSES = ("sent", "delivered", "read")


# ---- Settings ----

def get_broadcast_settings(db: Session) -> dict:
    """Effective guardrail settings. Defaults are the safe state:
    switch OFF, cap $0, per-send limit 200."""
    raw_cap = app_settings.get_setting(db, MONTHLY_CAP_SETTING_KEY).strip()
    try:
        cap = float(raw_cap) if raw_cap else DEFAULT_MONTHLY_CAP_USD
    except ValueError:
        cap = DEFAULT_MONTHLY_CAP_USD
    return {
        "enabled": app_settings.get_bool_setting(db, ENABLED_SETTING_KEY, False),
        "monthly_cap_usd": max(0.0, cap),
        "per_send_limit": app_settings.get_int_setting(
            db, PER_SEND_LIMIT_SETTING_KEY, DEFAULT_PER_SEND_LIMIT,
            min_value=1, max_value=MAX_PER_SEND_LIMIT,
        ),
    }


def save_broadcast_settings(
    db: Session, enabled: bool, monthly_cap_usd: float, per_send_limit: int
) -> dict:
    cap = max(0.0, float(monthly_cap_usd or 0))
    limit = max(1, min(MAX_PER_SEND_LIMIT, int(per_send_limit or DEFAULT_PER_SEND_LIMIT)))
    app_settings.set_setting(db, ENABLED_SETTING_KEY, "true" if enabled else "false")
    app_settings.set_setting(db, MONTHLY_CAP_SETTING_KEY, f"{cap:.2f}")
    app_settings.set_setting(db, PER_SEND_LIMIT_SETTING_KEY, str(limit))
    return get_broadcast_settings(db)


# ---- Spend estimate ----

def month_start(now: datetime | None = None) -> datetime:
    now = now or datetime.utcnow()
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def month_to_date_spend(db: Session, now: datetime | None = None) -> float:
    """Estimated spend this calendar month (UTC): unit prices of
    recipients already sent/delivered/read. Labelled 估算 in the UI."""
    total = (
        db.query(func.coalesce(func.sum(WhatsappBroadcastRecipient.unit_price_usd), 0))
        .filter(
            WhatsappBroadcastRecipient.status.in_(SPEND_STATUSES),
            WhatsappBroadcastRecipient.sent_at >= month_start(now),
        )
        .scalar()
    )
    return round(float(total or 0), 4)


# ---- Recipient pricing / creation ----

def price_recipients(
    db: Session, template_category: str, wa_ids: list[str]
) -> list[dict]:
    """Dedup + price a recipient list (order preserved).

    Each entry: wa_id, company_id, person_id, country_code,
    market_label, unit_price_usd, skip_reason."""
    seen: set[str] = set()
    priced = []
    for wa_id in wa_ids:
        wa_id = (wa_id or "").strip()
        if not wa_id or wa_id in seen:
            continue
        seen.add(wa_id)
        price = price_recipient(wa_id, template_category)
        company_id, person_id = match_person_company(db, wa_id)
        # Batch C pre-check: opted-out recipients are excluded and
        # counted on the preview, never sent to.
        from app.services.opt_out import is_opted_out

        if not price["skip_reason"] and is_opted_out(
            db, "whatsapp", person_id=person_id,
            company_id=company_id, wa_id=wa_id,
        ):
            price = {**price, "skip_reason": "已退订（opt-out），不发送"}
        priced.append(
            {
                "wa_id": wa_id,
                "company_id": company_id,
                "person_id": person_id,
                "country_code": price["country_code"],
                "market_label": price["market_label"],
                "unit_price_usd": price["unit_price_usd"],
                "skip_reason": price["skip_reason"],
            }
        )
    return priced


def estimate_total(priced: list[dict]) -> float:
    return round(
        sum(p["unit_price_usd"] for p in priced if not p["skip_reason"]), 4
    )


def market_breakdown(priced: list[dict]) -> list[dict]:
    """Per-market counts + subtotal for the preview page."""
    rows: dict[str, dict] = {}
    for p in priced:
        row = rows.setdefault(
            p["market_label"],
            {"market_label": p["market_label"], "count": 0,
             "skipped": 0, "subtotal_usd": 0.0},
        )
        if p["skip_reason"]:
            row["skipped"] += 1
        else:
            row["count"] += 1
            row["subtotal_usd"] = round(
                row["subtotal_usd"] + p["unit_price_usd"], 4
            )
    return sorted(rows.values(), key=lambda r: -r["subtotal_usd"])


def create_broadcast(
    db: Session,
    account_id: int,
    template: WhatsappTemplate,
    variables: list[str],
    wa_ids: list[str],
    created_by: int | None,
) -> WhatsappBroadcast:
    """Persist a draft broadcast + priced recipients.

    Skipped recipients are stored too (status skipped, reason in
    error) so the detail page shows exactly who was excluded and
    why. Raises ValueError when there are no recipients at all or
    the sendable count exceeds the per-send limit."""
    priced = price_recipients(db, template.category, wa_ids)
    if not priced:
        raise ValueError("没有收件人，请从已有对话勾选或粘贴号码。")
    sendable = [p for p in priced if not p["skip_reason"]]
    limit = get_broadcast_settings(db)["per_send_limit"]
    if len(sendable) > limit:
        raise ValueError(
            f"可发送人数 {len(sendable)} 超过单次上限 {limit}，请拆分或调高上限。"
        )
    broadcast = WhatsappBroadcast(
        account_id=account_id,
        template_name=template.name,
        template_language=template.language,
        template_category=template.category or "",
        variables_json=json.dumps(variables, ensure_ascii=False),
        status=BROADCAST_STATUS_DRAFT,
        recipient_count=len(priced),
        estimated_cost_usd=estimate_total(priced),
        created_by=created_by,
    )
    db.add(broadcast)
    db.flush()
    for p in priced:
        db.add(
            WhatsappBroadcastRecipient(
                broadcast_id=broadcast.id,
                wa_id=p["wa_id"],
                company_id=p["company_id"],
                person_id=p["person_id"],
                country_code=p["country_code"],
                market_label=p["market_label"],
                unit_price_usd=p["unit_price_usd"],
                status="skipped" if p["skip_reason"] else "pending",
                error=p["skip_reason"],
            )
        )
    db.commit()
    db.refresh(broadcast)
    return broadcast


# ---- Guardrails ----

def pending_recipients(db: Session, broadcast_id: int) -> list[WhatsappBroadcastRecipient]:
    return (
        db.query(WhatsappBroadcastRecipient)
        .filter(
            WhatsappBroadcastRecipient.broadcast_id == broadcast_id,
            WhatsappBroadcastRecipient.status == "pending",
        )
        .order_by(WhatsappBroadcastRecipient.id.asc())
        .all()
    )


def send_block_reason(
    db: Session, broadcast: WhatsappBroadcast, now: datetime | None = None
) -> str:
    """Why this broadcast may not send right now ("" = may send).

    Checked on the preview/confirm page, the detail page, and
    again inside run_broadcast — the UI state is never trusted."""
    settings_ = get_broadcast_settings(db)
    pending = pending_recipients(db, broadcast.id)
    if broadcast.status == BROADCAST_STATUS_DONE:
        return "这次群发已完成。"
    if not pending:
        return "没有待发送的收件人（全部已跳过或已处理）。"
    if not settings_["enabled"]:
        return "群发开关是关的（默认关）。管理员在群发页打开开关后才能发送。"
    cap = settings_["monthly_cap_usd"]
    if cap <= 0:
        return "月度费用上限是 $0（默认）。管理员调高上限后才能发送，现在一分钱都花不出去。"
    estimate = round(sum(r.unit_price_usd for r in pending), 4)
    spent = month_to_date_spend(db, now)
    remaining = round(cap - spent, 4)
    if estimate > remaining:
        return (
            f"预计费用 ${estimate:.2f} 超过本月剩余额度 ${remaining:.2f}"
            f"（上限 ${cap:.2f}，本月已估算花费 ${spent:.2f}）。"
        )
    return ""


def preview_block_reason(
    db: Session, priced: list[dict], now: datetime | None = None
) -> str:
    """Same guardrails for the not-yet-saved preview."""
    settings_ = get_broadcast_settings(db)
    sendable = [p for p in priced if not p["skip_reason"]]
    if not sendable:
        return "没有可发送的收件人（全部被跳过）。"
    if not settings_["enabled"]:
        return "群发开关是关的（默认关）。管理员在群发页打开开关后才能发送。"
    cap = settings_["monthly_cap_usd"]
    if cap <= 0:
        return "月度费用上限是 $0（默认）。管理员调高上限后才能发送，现在一分钱都花不出去。"
    estimate = estimate_total(priced)
    spent = month_to_date_spend(db, now)
    remaining = round(cap - spent, 4)
    if estimate > remaining:
        return (
            f"预计费用 ${estimate:.2f} 超过本月剩余额度 ${remaining:.2f}"
            f"（上限 ${cap:.2f}，本月已估算花费 ${spent:.2f}）。"
        )
    return ""


# ---- Sending ----

def _render_body(template: WhatsappTemplate | None, variables: list[str]) -> str:
    if template is None:
        return ""
    try:
        components = json.loads(template.components_json or "[]")
    except ValueError:
        return ""
    text = ""
    for component in components:
        if (component or {}).get("type") == "BODY":
            text = str(component.get("text") or "")
            break
    for i, value in enumerate(variables, start=1):
        text = text.replace("{{%d}}" % i, value)
    return text


def run_broadcast(db: Session, broadcast_id: int) -> dict:
    """Send pending recipients synchronously, guardrails re-checked
    before every recipient.

    Returns {sent, failed, blocked_reason, status}. With the
    switch off or cap $0 this sends nothing and marks the
    broadcast blocked with the reason — the hard $0 guarantee."""
    broadcast = db.get(WhatsappBroadcast, broadcast_id)
    if broadcast is None:
        return {"sent": 0, "failed": 0, "blocked_reason": "群发不存在", "status": ""}
    reason = send_block_reason(db, broadcast)
    if reason:
        if broadcast.status != BROADCAST_STATUS_DONE:
            broadcast.status = BROADCAST_STATUS_BLOCKED
            broadcast.blocked_reason = reason
            db.add(broadcast)
            db.commit()
        return {"sent": 0, "failed": 0, "blocked_reason": reason,
                "status": broadcast.status}

    from app.models import WhatsappAccount

    account = db.get(WhatsappAccount, broadcast.account_id)
    token = access_token(account) if account else ""
    if not account or not token:
        reason = "这个号码没有保存 System User token，请先在号码设置页填写。"
        broadcast.status = BROADCAST_STATUS_BLOCKED
        broadcast.blocked_reason = reason
        db.add(broadcast)
        db.commit()
        return {"sent": 0, "failed": 0, "blocked_reason": reason,
                "status": broadcast.status}

    try:
        variables = json.loads(broadcast.variables_json or "[]")
    except ValueError:
        variables = []
    template = (
        db.query(WhatsappTemplate)
        .filter(
            WhatsappTemplate.account_id == account.id,
            WhatsappTemplate.name == broadcast.template_name,
            WhatsappTemplate.language == broadcast.template_language,
        )
        .first()
    )
    body_text = _render_body(template, variables)

    broadcast.status = BROADCAST_STATUS_SENDING
    broadcast.blocked_reason = ""
    if broadcast.sent_at is None:
        broadcast.sent_at = datetime.utcnow()
    db.add(broadcast)
    db.commit()

    sent = failed = 0
    blocked_reason = ""
    for recipient in pending_recipients(db, broadcast.id):
        # Re-read the guardrails before EACH recipient: flipping
        # the switch or lowering the cap mid-send stops here.
        settings_ = get_broadcast_settings(db)
        if not settings_["enabled"]:
            blocked_reason = "群发开关已被关闭，发送中途停止。"
            break
        cap = settings_["monthly_cap_usd"]
        spent = month_to_date_spend(db)
        if round(spent + recipient.unit_price_usd, 4) > cap:
            blocked_reason = (
                f"本月估算花费 ${spent:.2f} 加下一条 ${recipient.unit_price_usd:.4f} "
                f"会超过上限 ${cap:.2f}，发送中途停止，剩余收件人保持待发送。"
            )
            break
        try:
            wamid = whatsapp_api.send_template(
                account.phone_number_id, token, recipient.wa_id,
                broadcast.template_name, broadcast.template_language, variables,
            )
        except whatsapp_api.WhatsAppApiError as e:
            recipient.status = "failed"
            recipient.error = str(e)[:500]
            db.add(recipient)
            db.add(
                WhatsappMessage(
                    account_id=account.id,
                    provider_id=None,
                    direction=MessageDirection.OUTGOING,
                    wa_id=recipient.wa_id,
                    body_text=body_text,
                    msg_type="template",
                    template_name=broadcast.template_name,
                    template_language=broadcast.template_language,
                    category=(broadcast.template_category or "").lower(),
                    status="failed",
                    status_error=str(e)[:500],
                    company_id=recipient.company_id,
                    person_id=recipient.person_id,
                )
            )
            db.commit()
            failed += 1
            continue
        recipient.status = "sent"
        recipient.wa_message_id = wamid
        recipient.sent_at = datetime.utcnow()
        recipient.error = ""
        db.add(recipient)
        db.add(
            WhatsappMessage(
                account_id=account.id,
                provider_id=wamid,
                direction=MessageDirection.OUTGOING,
                wa_id=recipient.wa_id,
                body_text=body_text,
                msg_type="template",
                template_name=broadcast.template_name,
                template_language=broadcast.template_language,
                category=(broadcast.template_category or "").lower(),
                status="sent",
                company_id=recipient.company_id,
                person_id=recipient.person_id,
            )
        )
        db.commit()
        # Conversation layer: a broadcast puts the customer into
        # 跟进中 so replies land in the managed queue.
        conversation = get_or_create_conversation(db, account.id, recipient.wa_id)
        conversation.status = CONVERSATION_STATUS_FOLLOWING
        conversation.last_outbound_at = datetime.utcnow()
        db.add(conversation)
        db.commit()
        sent += 1

    remaining = pending_recipients(db, broadcast.id)
    if blocked_reason:
        broadcast.status = BROADCAST_STATUS_BLOCKED
        broadcast.blocked_reason = blocked_reason
    elif not remaining:
        broadcast.status = BROADCAST_STATUS_DONE
        broadcast.blocked_reason = ""
    else:
        broadcast.status = BROADCAST_STATUS_BLOCKED
        broadcast.blocked_reason = "还有待发送收件人，可再次点击发送继续。"
    db.add(broadcast)
    db.commit()
    return {"sent": sent, "failed": failed,
            "blocked_reason": blocked_reason, "status": broadcast.status}
