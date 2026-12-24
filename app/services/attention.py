"""Inbox attention grading + snooze (borrowed idea from Twenty v2.70).

Pure rules, no AI: why does this conversation need handling?
- red    已指派 + 客户提问未答 (or waiting > 4h unanswered): 需回复
- yellow 仅未读 / 待回复但未指派或无提问: 需阅读 / 需回复
- grey   snoozed （稍后处理）: hidden from urgency until it expires,
         then it naturally reads as pending again (no worker needed —
         grading is computed at render time from snoozed_until).
- none   done / already answered and read.

All datetimes are naive UTC (the app-wide convention); labels are
rendered in Asia/Shanghai (UTC+8, no DST).
"""

import re
from datetime import datetime, timedelta

WAITING_RED_HOURS = 4

_QUESTION_RE = re.compile(
    r"[?？]"
    r"|\b(can|could|would|do|does|did|is|are|what|when|where|which|"
    r"how|why|please\s+(send|quote|confirm|advise))\b[^.。!！]*$",
    re.IGNORECASE,
)
_ZH_QUESTION = ("吗", "呢", "请问", "能否", "是否", "多少", "什么时候", "怎么")


def is_question(text: str | None) -> bool:
    """Heuristic: does the customer's last message ask something?"""
    t = (text or "").strip()
    if not t:
        return False
    if "?" in t or "？" in t:
        return True
    if any(w in t for w in _ZH_QUESTION):
        return True
    return bool(_QUESTION_RE.search(t[-200:]))


def _shanghai_label(dt: datetime) -> str:
    return (dt + timedelta(hours=8)).strftime("%m-%d %H:%M")


def is_snoozed(snoozed_until: datetime | None, now: datetime | None = None) -> bool:
    return bool(snoozed_until and snoozed_until > (now or datetime.utcnow()))


def snooze_until(option: str, now: datetime | None = None) -> datetime | None:
    """Map a snooze option to a naive-UTC deadline; None = clear.

    tomorrow = next day 09:00 Shanghai (01:00 UTC). Unknown options
    raise ValueError so routers can answer 400 instead of guessing.
    """
    now = now or datetime.utcnow()
    opt = (option or "").strip().lower()
    if opt in ("", "clear", "none"):
        return None
    if opt == "3h":
        return now + timedelta(hours=3)
    if opt == "tomorrow":
        shanghai = now + timedelta(hours=8)
        target = (shanghai + timedelta(days=1)).replace(
            hour=9, minute=0, second=0, microsecond=0
        )
        return target - timedelta(hours=8)
    if opt == "3d":
        return now + timedelta(days=3)
    raise ValueError(f"unknown snooze option: {option!r}")


SNOOZE_OPTIONS = (
    ("3h", "3 小时后"),
    ("tomorrow", "明天 09:00"),
    ("3d", "3 天后"),
)


def classify(
    *,
    status: str = "pending",
    assigned_user_id: int | None = None,
    current_user_id: int | None = None,
    unread: int = 0,
    last_inbound_at: datetime | None = None,
    last_outbound_at: datetime | None = None,
    last_inbound_text: str | None = None,
    snoozed_until: datetime | None = None,
    now: datetime | None = None,
) -> dict:
    """Return {level, label, reason, need, snoozed} for one row."""
    now = now or datetime.utcnow()
    if is_snoozed(snoozed_until, now):
        return {
            "level": "grey",
            "label": "稍后处理",
            "reason": f"已 snooze 至 {_shanghai_label(snoozed_until)}，到期自动回待回复",
            "need": "snoozed",
            "snoozed": True,
        }
    if status == "done":
        return {"level": "none", "label": "", "reason": "", "need": "", "snoozed": False}
    unanswered = bool(
        last_inbound_at
        and (last_outbound_at is None or last_inbound_at > last_outbound_at)
    )
    needs_reply = status == "pending" or unanswered
    if not needs_reply and not unread:
        return {"level": "none", "label": "", "reason": "", "need": "", "snoozed": False}
    waiting_h = (
        (now - last_inbound_at).total_seconds() / 3600 if last_inbound_at else 0
    )
    question = is_question(last_inbound_text)
    assigned = assigned_user_id is not None
    mine = assigned and current_user_id is not None and assigned_user_id == current_user_id
    if needs_reply and assigned and question:
        who = "指派给我" if mine else "已指派"
        return {
            "level": "red",
            "label": "需回复",
            "reason": f"{who} · 提问未答",
            "need": "reply",
            "snoozed": False,
        }
    if needs_reply and waiting_h > WAITING_RED_HOURS:
        return {
            "level": "red",
            "label": "需回复",
            "reason": f"等待已超 {int(waiting_h)} 小时未答",
            "need": "reply",
            "snoozed": False,
        }
    if needs_reply:
        bits = []
        if unread:
            bits.append(f"{unread} 条未读")
        bits.append("待回复" if assigned else "待回复 · 未指派")
        if question:
            bits.append("含提问")
        return {
            "level": "yellow",
            "label": "需回复" if unread else "待跟进",
            "reason": " · ".join(bits),
            "need": "reply",
            "snoozed": False,
        }
    return {
        "level": "yellow",
        "label": "需阅读",
        "reason": f"{unread} 条未读",
        "need": "read",
        "snoozed": False,
    }
