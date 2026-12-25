"""WhatsApp 扫码通道（非官方协议）入口 + 护栏 — 默认关闭，未真连。

Owner decision 2026-12-25: build the entry so he can trial it later
himself, with hard guardrails:

- Default OFF. Enabling requires an explicit risk-confirmation
  checkbox (admin only) AND a phone number that passes the
  blacklist check.
- The two company numbers are blacklisted and can never be bound:
  the 180 Cloud API main number and the 188 website number.
  Only a disposable / throwaway number may be used.
- Isolated: this module never touches the official Cloud API
  accounts, conversations, broadcast cap ($0) or automation.
- Protocol NOT connected yet: enabling only records intent +
  the trial number. No QR is generated, nothing logs in, nothing
  sends. The Baileys-class gateway is wired up only when the
  owner trials it, in a separate step.
"""

import re

from sqlalchemy.orm import Session

from app.services import app_settings

ENABLED_SETTING_KEY = "whatsapp_qr_enabled"
PHONE_SETTING_KEY = "whatsapp_qr_phone"
CONFIRMED_AT_SETTING_KEY = "whatsapp_qr_risk_confirmed_at"

# Company main numbers — never bind to the unofficial QR channel.
BLACKLISTED_NUMBERS = {
    "8618046650018",  # 180 Cloud API main number
    "8618823763418",  # 188 website / phone-app number
}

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
        # Honest status: entry + guardrails only, protocol pending.
        "connected": False,
        "status_label": "未接入协议（待试用时再接）",
        "risk_warning": RISK_WARNING,
    }


def enable_qr_channel(
    db: Session, *, phone: str, risk_confirmed: bool
) -> str:
    """Enable the entry. Returns an error string, '' on success.
    Does not connect anything — records intent + trial number."""
    if not risk_confirmed:
        return "启用前必须勾选风险确认：已知晓非官方协议封号风险，只用一次性小号。"
    normalized, error = validate_trial_phone(phone)
    if error:
        return error
    from datetime import datetime

    app_settings.set_setting(db, ENABLED_SETTING_KEY, "true")
    app_settings.set_setting(db, PHONE_SETTING_KEY, normalized)
    app_settings.set_setting(
        db, CONFIRMED_AT_SETTING_KEY,
        datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
    )
    return ""


def disable_qr_channel(db: Session) -> None:
    app_settings.set_setting(db, ENABLED_SETTING_KEY, "false")
