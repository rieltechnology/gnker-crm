"""WhatsApp dashboard statistics (batch 4) — read-only.

Everything is computed from stored rows; empty data yields zeros and
"—", never invented numbers. Days are Asia/Shanghai calendar days
(stored datetimes are naive UTC, converted at the boundary), matching
the automation counters. Broadcast spend/cap reuse the batch 2
guardrail helpers; automation counts reuse the batch 3 counters.
"""

import statistics
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import MessageDirection
from app.models.whatsapp import (
    CONVERSATION_STATUS_DONE,
    CONVERSATION_STATUS_FOLLOWING,
    CONVERSATION_STATUS_PENDING,
    WhatsappBroadcastRecipient,
    WhatsappConversation,
    WhatsappMessage,
)
from app.services import whatsapp_automation, whatsapp_broadcast
from app.services.whatsapp_sync import WAITING_ALERT_HOURS

_SHANGHAI = timezone(timedelta(hours=8))


def _day_start_utc(now: datetime, days_ago: int = 0) -> datetime:
    """Naive-UTC start of the Shanghai calendar day `days_ago` before
    the Shanghai day containing `now` (naive UTC)."""
    moment = now.replace(tzinfo=timezone.utc).astimezone(_SHANGHAI)
    midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    midnight -= timedelta(days=days_ago)
    return midnight.astimezone(timezone.utc).replace(tzinfo=None)


def _shanghai_date(now: datetime, days_ago: int = 0) -> str:
    moment = now.replace(tzinfo=timezone.utc).astimezone(_SHANGHAI)
    return (moment - timedelta(days=days_ago)).strftime("%Y-%m-%d")


def _msg_time():
    return func.coalesce(WhatsappMessage.received_at, WhatsappMessage.created_at)


def _window_counts(db: Session, start: datetime, end: datetime) -> dict:
    """Inbound/outbound (human vs auto split) + new conversations in
    [start, end)."""
    base = db.query(WhatsappMessage).filter(
        _msg_time() >= start, _msg_time() < end
    )
    inbound = base.filter(
        WhatsappMessage.direction == MessageDirection.INCOMING
    ).count()
    outbound_q = base.filter(
        WhatsappMessage.direction == MessageDirection.OUTGOING
    )
    outbound = outbound_q.count()
    auto = outbound_q.filter(
        WhatsappMessage.template_name.like(
            f"{whatsapp_automation.AUTO_TEMPLATE_PREFIX}%"
        )
    ).count()
    new_conversations = (
        db.query(WhatsappConversation)
        .filter(
            WhatsappConversation.created_at >= start,
            WhatsappConversation.created_at < end,
        )
        .count()
    )
    return {
        "inbound": inbound,
        "outbound": outbound,
        "outbound_human": outbound - auto,
        "outbound_auto": auto,
        "new_conversations": new_conversations,
    }


def _first_response_minutes(db: Session, since: datetime) -> list[float]:
    """Per conversation: minutes from first inbound to the first
    outbound after it, for conversations whose first inbound is at or
    after `since`. Conversations never answered contribute nothing."""
    rows = (
        db.query(
            WhatsappMessage.account_id,
            WhatsappMessage.wa_id,
            WhatsappMessage.direction,
            _msg_time().label("at"),
        )
        .order_by(WhatsappMessage.account_id, WhatsappMessage.wa_id, "at")
        .all()
    )
    first_inbound: dict[tuple, datetime] = {}
    answered: dict[tuple, float] = {}
    for account_id, wa_id, direction, at in rows:
        if at is None:
            continue
        key = (account_id, wa_id)
        if direction == MessageDirection.INCOMING:
            if key not in first_inbound:
                first_inbound[key] = at
        elif key in first_inbound and key not in answered:
            delta = (at - first_inbound[key]).total_seconds() / 60.0
            if delta >= 0:
                answered[key] = delta
    return [
        minutes
        for key, minutes in answered.items()
        if first_inbound[key] >= since
    ]


def format_minutes(minutes: float | None) -> str:
    if minutes is None:
        return "—"
    if minutes < 60:
        return f"{minutes:.0f} 分钟"
    hours, rest = divmod(int(round(minutes)), 60)
    return f"{hours} 小时 {rest} 分" if rest else f"{hours} 小时"


def whatsapp_stats(db: Session, now: datetime | None = None) -> dict:
    now = now or datetime.utcnow()
    today_start = _day_start_utc(now)
    tomorrow_start = _day_start_utc(now, days_ago=-1)
    week_start = _day_start_utc(now, days_ago=6)

    today = _window_counts(db, today_start, tomorrow_start)
    last7 = _window_counts(db, week_start, tomorrow_start)
    daily = []
    for days_ago in range(6, -1, -1):
        start = _day_start_utc(now, days_ago=days_ago)
        end = _day_start_utc(now, days_ago=days_ago - 1)
        row = _window_counts(db, start, end)
        row["date"] = _shanghai_date(now, days_ago=days_ago)
        daily.append(row)

    status_counts = dict(
        db.query(WhatsappConversation.status, func.count())
        .group_by(WhatsappConversation.status)
        .all()
    )
    overdue_before = now - timedelta(hours=WAITING_ALERT_HOURS)
    pending_overdue = (
        db.query(WhatsappConversation)
        .filter(
            WhatsappConversation.status == CONVERSATION_STATUS_PENDING,
            WhatsappConversation.last_inbound_at.isnot(None),
            WhatsappConversation.last_inbound_at < overdue_before,
        )
        .count()
    )
    unread_total = (
        db.query(WhatsappMessage)
        .filter(
            WhatsappMessage.direction == MessageDirection.INCOMING,
            WhatsappMessage.is_read.is_(False),
        )
        .count()
    )

    samples = _first_response_minutes(db, week_start)
    median = statistics.median(samples) if samples else None
    average = (sum(samples) / len(samples)) if samples else None

    settings_ = whatsapp_broadcast.get_broadcast_settings(db)
    spend = whatsapp_broadcast.month_to_date_spend(db, now)
    cap = settings_["monthly_cap_usd"]
    month_start = whatsapp_broadcast.month_start(now)
    template_counts = {
        status: (
            db.query(WhatsappBroadcastRecipient)
            .filter(
                WhatsappBroadcastRecipient.status == status,
                WhatsappBroadcastRecipient.sent_at >= month_start,
            )
            .count()
        )
        for status in ("sent", "delivered", "read")
    }

    return {
        "today": today,
        "last7": last7,
        "daily": daily,
        "conversations": {
            "pending": status_counts.get(CONVERSATION_STATUS_PENDING, 0),
            "following": status_counts.get(CONVERSATION_STATUS_FOLLOWING, 0),
            "done": status_counts.get(CONVERSATION_STATUS_DONE, 0),
            "pending_overdue": pending_overdue,
            "waiting_alert_hours": WAITING_ALERT_HOURS,
            "unread_total": unread_total,
        },
        "first_response": {
            "median_minutes": median,
            "average_minutes": average,
            "median_label": format_minutes(median),
            "average_label": format_minutes(average),
            "sample_count": len(samples),
        },
        "broadcast": {
            "enabled": settings_["enabled"],
            "monthly_cap_usd": cap,
            "month_spend_usd": spend,
            "cap_remaining_usd": round(cap - spend, 4),
            "template_sent": template_counts["sent"],
            "template_delivered": template_counts["delivered"],
            "template_read": template_counts["read"],
        },
        "automation_today": whatsapp_automation.today_counts(db),
    }
