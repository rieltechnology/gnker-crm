"""WhatsApp 扫码通道（非官方 Baileys 协议）护栏 — 多小号，默认关闭。

Owner decisions 2026-12-25 / 2026-12-28: the QR channel is a
throwaway-number trial, completely separate from the official
Cloud API channel (own page /whatsapp-qr, own tables
whatsapp_qr_*, own gateway process gateway/whatsapp-qr).
Multiple small numbers are supported: each is a
WhatsappQrAccount with its own switch, gateway session/auth and
conversation data; switching accounts never mixes data.

Hard guardrails, enforced here and in the router, PER ACCOUNT:

- Default OFF. Adding/enabling an account requires an explicit
  risk-confirmation checkbox (admin only) AND a phone number
  that passes the blacklist check.
- The two company numbers are blacklisted and can never be
  bound to any account: the 180 Cloud API main number and the
  188 website number. Checked twice per account — on the number
  typed at add/enable time, and again on the number the gateway
  actually bound (me_phone); a blacklisted or mismatched bound
  number auto-logs-out that account's gateway session and
  disables that account only.
- Isolated: never touches official accounts, conversations,
  broadcast cap ($0) or automation. No broadcast, no automation
  hooks — single manual replies only, rate limited per account
  per day (DAILY_SEND_LIMIT) to reduce ban risk.
- At most MAX_ACCOUNTS small numbers (gateway memory budget:
  one Node process, ~60-80MB base + ~25-45MB per session).
"""

import re
from datetime import datetime, time

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.whatsapp_qr import WhatsappQrAccount
from app.services import app_settings

# Legacy single-account settings keys, kept only so the migration
# / old settings remain readable; accounts live in the table now.
ENABLED_SETTING_KEY = "whatsapp_qr_enabled"
PHONE_SETTING_KEY = "whatsapp_qr_phone"
CONFIRMED_AT_SETTING_KEY = "whatsapp_qr_risk_confirmed_at"
LAST_ERROR_SETTING_KEY = "whatsapp_qr_last_error"

BLACKLISTED_NUMBERS = {
    "8618046650018",  # 180 Cloud API main number
    "8618823763418",  # 188 website / phone-app number
}

# Anti-ban send cap PER ACCOUNT per UTC day.
DAILY_SEND_LIMIT = 30

# Gateway memory budget guard: one process multi-session.
MAX_ACCOUNTS = 10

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


def list_accounts(db: Session) -> list[WhatsappQrAccount]:
    return (
        db.query(WhatsappQrAccount)
        .order_by(WhatsappQrAccount.id.asc())
        .all()
    )


def get_account(db: Session, account_id) -> WhatsappQrAccount | None:
    try:
        account_id = int(account_id)
    except (TypeError, ValueError):
        return None
    if not account_id:
        return None
    return db.get(WhatsappQrAccount, account_id)


def find_account_by_phone(
    db: Session, phone: str
) -> WhatsappQrAccount | None:
    return (
        db.query(WhatsappQrAccount)
        .filter(WhatsappQrAccount.phone == normalize_phone(phone))
        .first()
    )


def _stamp() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")


def create_account(
    db: Session, *, label: str, phone: str, risk_confirmed: bool
) -> tuple[WhatsappQrAccount | None, str]:
    """Add a small-number account (enabled, not yet scanned in).
    Returns (account, error)."""
    if not risk_confirmed:
        return None, (
            "添加前必须勾选风险确认：已知晓非官方协议封号风险，"
            "只用一次性小号。"
        )
    normalized, error = validate_trial_phone(phone)
    if error:
        return None, error
    if find_account_by_phone(db, normalized) is not None:
        return None, f"小号 {normalized} 已经添加过了，不能重复添加。"
    if db.query(func.count(WhatsappQrAccount.id)).scalar() >= MAX_ACCOUNTS:
        return None, (
            f"小号数量已达上限 {MAX_ACCOUNTS} 个（网关内存预算），"
            "先删除不用的小号再添加。"
        )
    account = WhatsappQrAccount(
        site_id=1,
        label=(label or "").strip()[:80] or f"小号 {normalized[-4:]}",
        phone=normalized,
        enabled=True,
        risk_confirmed_at=_stamp(),
        last_error="",
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    return account, ""


def enable_account(
    db: Session, account: WhatsappQrAccount, *, risk_confirmed: bool
) -> str:
    if not risk_confirmed:
        return "启用前必须勾选风险确认：已知晓非官方协议封号风险，只用一次性小号。"
    _, error = validate_trial_phone(account.phone)
    if error:
        return error
    account.enabled = True
    account.risk_confirmed_at = _stamp()
    account.last_error = ""
    db.commit()
    return ""


def disable_account(db: Session, account: WhatsappQrAccount) -> None:
    account.enabled = False
    db.commit()


def record_account_error(
    db: Session, account: WhatsappQrAccount, message: str
) -> None:
    account.last_error = f"{_stamp()} {message}"
    db.commit()


def delete_account(db: Session, account: WhatsappQrAccount) -> None:
    """Delete the account and ONLY its own conversations/messages.
    Gateway logout/auth wipe is the router's job before this."""
    from app.models.whatsapp_qr import (
        WhatsappQrConversation,
        WhatsappQrMessage,
    )

    conv_ids = [
        row[0]
        for row in db.query(WhatsappQrConversation.id)
        .filter(WhatsappQrConversation.account_id == account.id)
        .all()
    ]
    if conv_ids:
        db.query(WhatsappQrMessage).filter(
            WhatsappQrMessage.conversation_id.in_(conv_ids)
        ).delete(synchronize_session=False)
        db.query(WhatsappQrConversation).filter(
            WhatsappQrConversation.account_id == account.id
        ).delete(synchronize_session=False)
    db.delete(account)
    db.commit()


def count_sent_today(db: Session, account_id: int | None = None) -> int:
    """Outgoing QR messages today (UTC). Per account when
    account_id is given (the rate-limit counter); channel total
    otherwise."""
    from app.models.whatsapp_qr import (
        DIRECTION_OUTGOING,
        WhatsappQrConversation,
        WhatsappQrMessage,
    )

    start = datetime.combine(datetime.utcnow().date(), time.min)
    query = (
        db.query(func.count(WhatsappQrMessage.id))
        .join(
            WhatsappQrConversation,
            WhatsappQrMessage.conversation_id
            == WhatsappQrConversation.id,
        )
        .filter(
            WhatsappQrMessage.direction == DIRECTION_OUTGOING,
            WhatsappQrMessage.created_at >= start,
        )
    )
    if account_id is not None:
        query = query.filter(
            WhatsappQrConversation.account_id == account_id
        )
    return query.scalar() or 0


# --- Legacy single-account surface (kept for compatibility) ---

def get_qr_channel_settings(db: Session) -> dict:
    """Aggregate view: enabled = any account enabled."""
    accounts = list_accounts(db)
    enabled = [a for a in accounts if a.enabled]
    first = enabled[0] if enabled else (accounts[0] if accounts else None)
    return {
        "enabled": bool(enabled),
        "phone": first.phone if first else "",
        "risk_confirmed_at": first.risk_confirmed_at if first else "",
        "last_error": first.last_error if first else "",
        "connected": False,
        "daily_send_limit": DAILY_SEND_LIMIT,
        "max_accounts": MAX_ACCOUNTS,
        "risk_warning": RISK_WARNING,
    }


def enable_qr_channel(
    db: Session, *, phone: str, risk_confirmed: bool
) -> str:
    """Legacy enable = add (or re-enable) the account for phone."""
    existing = find_account_by_phone(db, phone)
    if existing is not None:
        return enable_account(db, existing, risk_confirmed=risk_confirmed)
    _, error = create_account(
        db, label="", phone=phone, risk_confirmed=risk_confirmed
    )
    return error


def disable_qr_channel(
    db: Session, account: WhatsappQrAccount | None = None
) -> None:
    if account is not None:
        disable_account(db, account)
        return
    for acc in list_accounts(db):
        acc.enabled = False
    db.commit()
    app_settings.set_setting(db, ENABLED_SETTING_KEY, "false")


def record_error(
    db: Session,
    message: str,
    account: WhatsappQrAccount | None = None,
) -> None:
    if account is not None:
        record_account_error(db, account, message)
        return
    app_settings.set_setting(
        db, LAST_ERROR_SETTING_KEY, f"{_stamp()} {message}"
    )
