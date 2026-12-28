"""WhatsApp QR (small-number) acquisition outreach core.

Human-confirmation queue only: enqueue -> operator reviews the
exact translated text -> approve sends ONE message. No bulk or
indiscriminate blast path exists. Red lines: company main numbers
(180/188) never participate, per-account daily cap + send
interval anti-ban pacing, opt-out stops all future outreach to
that number. Templates are Chinese master copy, professionally
translated into the buyer's language at enqueue (preview = the
exact text that will be sent).
"""

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.models.whatsapp_qr import (
    OUTREACH_OPTOUT,
    OUTREACH_PENDING,
    OUTREACH_REPLIED,
    OUTREACH_SENT,
    WhatsappQrAccount,
    WhatsappQrMessage,
    WhatsappQrOutreach,
)
from app.services import whatsapp_qr

# Minimum gap between two outreach sends on the same account.
SEND_INTERVAL_SECONDS = 180

TEMPLATES = {
    "presenter_intro": (
        "演示器开发信",
        "您好，我是 GNKER 的 Anna。我们为海外分销商供应演示器"
        "（翻页笔），支持 OEM/ODM 定制，MOQ 10 台起，样品收费"
        "但下单可抵扣。方便的话我发一份产品目录和报价给您参考？",
    ),
    "aio_intro": (
        "一体机开发信",
        "您好，我是 GNKER 的 Anna。我们为海外渠道商供应一体机"
        "电脑，支持 OEM/ODM 定制，MOQ 10 台起，生产周期约一周，"
        "一年质保。方便的话我发一份规格和报价给您参考？",
    ),
    "follow_up": (
        "跟进唤醒",
        "您好，之前跟您介绍过我们的产品，不知道您是否有兴趣？"
        "如需样品或报价，我随时可以安排。祝商祺！",
    ),
}


def pick_account(db: Session) -> WhatsappQrAccount | None:
    """Rotation: enabled account with fewest sends today (and
    under the daily cap); ties broken by id for determinism."""
    best, best_count = None, None
    for account in whatsapp_qr.list_accounts(db):
        if not account.enabled:
            continue
        count = whatsapp_qr.count_sent_today(db, account.id)
        if count >= whatsapp_qr.DAILY_SEND_LIMIT:
            continue
        if best_count is None or count < best_count:
            best, best_count = account, count
    return best


def interval_wait_seconds(db: Session, account_id: int) -> int:
    """Seconds until this account may send outreach again."""
    last = (
        db.query(WhatsappQrOutreach)
        .filter(
            WhatsappQrOutreach.account_id == account_id,
            WhatsappQrOutreach.sent_at.isnot(None),
        )
        .order_by(WhatsappQrOutreach.sent_at.desc())
        .first()
    )
    if last is None or last.sent_at is None:
        return 0
    elapsed = (datetime.utcnow() - last.sent_at).total_seconds()
    return max(0, int(SEND_INTERVAL_SECONDS - elapsed))


def is_opted_out(db: Session, phone: str) -> bool:
    """Opt-out ledger: prior optout row, or CRM person/company
    whatsapp_opt_out matched by phone digits."""
    digits = whatsapp_qr.normalize_phone(phone)
    row = (
        db.query(WhatsappQrOutreach)
        .filter(
            WhatsappQrOutreach.peer_phone == digits,
            WhatsappQrOutreach.status == OUTREACH_OPTOUT,
        )
        .first()
    )
    if row is not None:
        return True
    from app.models import Company, Person

    for model in (Person, Company):
        phone_col = getattr(model, "phone", None)
        if phone_col is None:
            continue
        for rec in (
            db.query(model)
            .filter(model.whatsapp_opt_out == True)  # noqa: E712
            .all()
        ):
            if whatsapp_qr.normalize_phone(
                getattr(rec, "phone", "") or ""
            ) == digits:
                return True
    return False


def enqueue(
    db: Session,
    *,
    peer_phone: str,
    company_name: str = "",
    peer_name: str = "",
    template_key: str = "presenter_intro",
    candidate_id: int | None = None,
    company_id: int | None = None,
) -> tuple[WhatsappQrOutreach | None, str]:
    """Create a pending item with professionally translated text.
    Returns (row, error). Nothing is sent here."""
    peer, error = whatsapp_qr.validate_trial_phone(peer_phone)
    if error:
        return None, error
    if is_opted_out(db, peer):
        return None, "该号码已退订（opt-out），不能再发获客消息。"
    if template_key not in TEMPLATES:
        return None, "请选择话术模板。"
    account = pick_account(db)
    if account is None:
        return None, "没有可用的小号（未启用或今日已达上限）。"
    _label, body_zh = TEMPLATES[template_key]
    body_zh = body_zh.replace("{company}", company_name or "贵司")
    language = whatsapp_qr.language_for_phone(peer) or "en"
    body_sent = body_zh
    if language != "zh":
        from app.services.translation import (
            TranslateError,
            translate_chat_text,
        )

        try:
            body_sent = translate_chat_text(db, body_zh, language)
        except TranslateError:
            return None, "话术翻译失败，未入队。请稍后重试。"
    row = WhatsappQrOutreach(
        account_id=account.id,
        candidate_id=candidate_id,
        company_id=company_id,
        company_name=company_name,
        peer_phone=peer,
        peer_name=peer_name,
        template_key=template_key,
        body_zh=body_zh,
        body_sent=body_sent,
        language=language,
        status=OUTREACH_PENDING,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row, ""


def approve_and_send(db: Session, row: WhatsappQrOutreach, gateway):
    """Operator approved the exact text: pacing + cap + opt-out
    rechecked at send time, then ONE gateway send."""
    if row.status != OUTREACH_PENDING:
        return False, "该条不在待确认队列。"
    if whatsapp_qr.is_blacklisted(row.peer_phone):
        return False, "主号永不参与获客，已拦截。"
    if is_opted_out(db, row.peer_phone):
        row.status = OUTREACH_OPTOUT
        db.commit()
        return False, "该号码已退订，已停发。"
    account = whatsapp_qr.get_account(db, row.account_id)
    if account is None or not account.enabled:
        # Re-rotate to another enabled account.
        account = pick_account(db)
        if account is None:
            return False, "没有可用的小号（未启用或今日已达上限）。"
        row.account_id = account.id
    if (
        whatsapp_qr.count_sent_today(db, account.id)
        >= whatsapp_qr.DAILY_SEND_LIMIT
    ):
        return False, f"小号「{account.label}」今日已达上限，明天再发。"
    wait = interval_wait_seconds(db, account.id)
    if wait > 0:
        return False, f"防封间隔未到，请 {wait} 秒后再确认发送。"
    ok, data = gateway.send_text(row.peer_phone, row.body_sent, account.id)
    if not ok:
        row.status = "failed"
        row.error = str(data)[:500]
        db.commit()
        return False, f"发送失败：{data}"
    row.status = OUTREACH_SENT
    row.sent_at = datetime.utcnow()
    db.commit()
    return True, "已发送。"


def handle_reply(db: Session, account_id: int, peer_phone: str,
                 text: str) -> WhatsappQrOutreach | None:
    """Inbound reply from an outreach target: mark replied, build
    company + opportunity （询盘） + tag note. STOP/opt-out words
    mark optout and never create an opportunity."""
    digits = whatsapp_qr.normalize_phone(peer_phone)
    row = (
        db.query(WhatsappQrOutreach)
        .filter(
            WhatsappQrOutreach.peer_phone == digits,
            WhatsappQrOutreach.status.in_(
                [OUTREACH_SENT, OUTREACH_REPLIED]
            ),
        )
        .order_by(WhatsappQrOutreach.id.desc())
        .first()
    )
    if row is None:
        return None
    lowered = (text or "").strip().lower()
    if lowered in ("stop", "unsubscribe", "退订", "不要再发"):
        row.status = OUTREACH_OPTOUT
        db.commit()
        return row
    if row.status == OUTREACH_REPLIED and row.opportunity_id:
        return row
    row.status = OUTREACH_REPLIED
    row.replied_at = datetime.utcnow()
    from app.models import Company, Opportunity
    from app.models.opportunity import OpportunityStage

    company = None
    if row.company_id:
        company = db.get(Company, row.company_id)
    if company is None and row.company_name:
        company = (
            db.query(Company)
            .filter(Company.name == row.company_name)
            .first()
        )
        if company is None:
            company = Company(
                name=row.company_name, type="distributor",
                source="WhatsApp小号获客",
            )
            db.add(company)
            db.flush()
        row.company_id = company.id
    if company is not None and not row.opportunity_id:
        opp = Opportunity(
            company_id=company.id,
            title=f"WhatsApp获客回复 · {company.name}",
            stage=OpportunityStage.INQUIRY,
            source="WhatsApp小号获客",
            notes=f"小号获客话术 {row.template_key}，买家已回复："
                  f"{(text or '')[:200]}",
        )
        db.add(opp)
        db.flush()
        row.opportunity_id = opp.id
    db.commit()
    return row


def stats(db: Session) -> dict:
    rows = db.query(WhatsappQrOutreach).all()
    by_status: dict[str, int] = {}
    per_account: dict[int, dict] = {}
    for row in rows:
        by_status[row.status] = by_status.get(row.status, 0) + 1
        if row.account_id:
            bucket = per_account.setdefault(
                row.account_id,
                {"sent": 0, "replied": 0, "pending": 0},
            )
            if row.status in (OUTREACH_SENT, OUTREACH_REPLIED):
                bucket["sent"] += 1
            if row.status == OUTREACH_REPLIED:
                bucket["replied"] += 1
            if row.status == OUTREACH_PENDING:
                bucket["pending"] += 1
    sent = by_status.get(OUTREACH_SENT, 0) + by_status.get(
        OUTREACH_REPLIED, 0
    )
    replied = by_status.get(OUTREACH_REPLIED, 0)
    return {
        "by_status": by_status,
        "per_account": per_account,
        "sent": sent,
        "replied": replied,
        "reply_rate": round(replied / sent * 100, 1) if sent else 0,
        "pending": by_status.get(OUTREACH_PENDING, 0),
    }
