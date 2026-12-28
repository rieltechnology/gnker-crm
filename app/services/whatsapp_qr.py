"""WhatsApp 扫码通道（非官方 Baileys 协议）护栏 — 默认关闭。

Owner decisions 2026-12-25 / 2026-12-28: the QR channel is a
throwaway-number trial, completely separate from the official
Cloud API channel (own page /whatsapp-qr, own tables
whatsapp_qr_*, own gateway process gateway/whatsapp-qr).

Hard guardrails, all enforced here and in the router:

- Default OFF. Enabling requires an explicit risk-confirmation
  checkbox (admin only) AND a phone number that passes the
  blacklist check.
- The two company numbers are blacklisted and can never be bound:
  the 180 Cloud API main number and the 188 website number. The
  blacklist is checked twice — on the number typed at enable
  time, and again on the number the gateway actually bound
  (me_phone); a blacklisted bound number auto-logs-out the
  gateway and disables the channel.
- Isolated: never touches official accounts, conversations,
  broadcast cap ($0) or automation. No broadcast, no automation
  hooks on this channel — single manual replies only, rate
  limited per day (DAILY_SEND_LIMIT) to reduce ban risk.
"""

import re
from datetime import datetime, time

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.services import app_settings

ENABLED_SETTING_KEY = "whatsapp_qr_enabled"
PHONE_SETTING_KEY = "whatsapp_qr_phone"
CONFIRMED_AT_SETTING_KEY = "whatsapp_qr_risk_confirmed_at"
LAST_ERROR_SETTING_KEY = "whatsapp_qr_last_error"

# Company main numbers — never bind to the unofficial QR channel.
BLACKLISTED_NUMBERS = {
    "8618046650018",  # 180 Cloud API main number
    "8618823763418",  # 188 website / phone-app number
}

# Anti-ban send cap: at most this many outgoing QR-channel
# messages per UTC day, counted from whatsapp_qr_messages.
DAILY_SEND_LIMIT = 30

RISK_WARNING = (
    "扫码通道走非官方协议（模拟 WhatsApp Web），违反 WhatsApp "
    "服务条款，存在封号风险，Meta 不提供任何申诉保障。"
    "只能用一次性小号试用，严禁使用公司主号 180 / 188，"
    "严禁群发和激进自动化。正式客户沟通继续走官方 API 通道。"
)


def normalize_phone(raw: str | None) -> str:
    """Digits only; a leading 00 international prefix is dropped."""
    digits = re.sub(r"\D+", "", raw or "")
    if digits.startswith("00"):
        digits = digits[2:]
    return digits


def is_blacklisted(raw: str | None) -> bool:
    return normalize_phone(raw) in BLACKLISTED_NUMBERS


def validate_trial_phone(raw: str | None) -> tuple[str, str]:
    """Returns (normalized, error). Error '' means acceptable."""
    phone = normalize_phone(raw)
    if not phone:
        return "", "请填写试用小号号码。"
    if phone in BLACKLISTED_NUMBERS:
        return phone, (
            "这是公司主号（180/188），已被黑名单拦截，"
            "扫码通道只能用一次性小号。"
        )
    if not (8 <= len(phone) <= 15):
        return phone, "号码格式不对：请填带国家码的完整号码。"
    return phone, ""


def get_qr_channel_settings(db: Session) -> dict:
    return {
        "enabled": app_settings.get_bool_setting(
            db, ENABLED_SETTING_KEY, False
        ),
        "phone": app_settings.get_setting(db, PHONE_SETTING_KEY),
        "risk_confirmed_at": app_settings.get_setting(
            db, CONFIRMED_AT_SETTING_KEY
        ),
        "last_error": app_settings.get_setting(db, LAST_ERROR_SETTING_KEY),
        # Live connection state comes from the gateway client in
        # the router; settings alone never claim "connected".
        "connected": False,
        "daily_send_limit": DAILY_SEND_LIMIT,
        "risk_warning": RISK_WARNING,
    }


def enable_qr_channel(
    db: Session, *, phone: str, risk_confirmed: bool
) -> str:
    """Enable the channel. Returns an error string, '' on success.
    Enabling alone does not log in — the admin still has to start
    the QR scan explicitly (POST /whatsapp-qr/connect)."""
    if not risk_confirmed:
        return "启用前必须勾选风险确认：已知晓非官方协议封号风险，只用一次性小号。"
    normalized, error = validate_trial_phone(phone)
    if error:
        return error
    app_settings.set_setting(db, ENABLED_SETTING_KEY, "true")
    app_settings.set_setting(db, PHONE_SETTING_KEY, normalized)
    app_settings.set_setting(
        db, CONFIRMED_AT_SETTING_KEY,
        datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
    )
    app_settings.set_setting(db, LAST_ERROR_SETTING_KEY, "")
    return ""


def disable_qr_channel(db: Session) -> None:
    app_settings.set_setting(db, ENABLED_SETTING_KEY, "false")


def record_error(db: Session, message: str) -> None:
    stamp = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    app_settings.set_setting(
        db, LAST_ERROR_SETTING_KEY, f"{stamp} {message}"
    )


def count_sent_today(db: Session) -> int:
    """Outgoing QR messages recorded today (UTC) — the rate-limit
    counter, read from the channel's own table."""
    from app.models.whatsapp_qr import (
        DIRECTION_OUTGOING,
        WhatsappQrMessage,
    )

    start = datetime.combine(datetime.utcnow().date(), time.min)
    return (
        db.query(func.count(WhatsappQrMessage.id))
        .filter(
            WhatsappQrMessage.direction == DIRECTION_OUTGOING,
            WhatsappQrMessage.created_at >= start,
        )
        .scalar()
        or 0
    )
