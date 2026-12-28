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

import hashlib
import json
import re
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.models.whatsapp_qr import (
    OUTREACH_INVALID,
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

# A/B script variants (owner 2026-12-28): {company} and
# {product} are filled per target before professional
# translation; variant split is stable per phone number so the
# same buyer always gets the same arm. Reply rate per
# template+variant is reported in stats().
TEMPLATES = {
    "presenter_intro": (
        "演示器开发信",
        {
            "A": (
                "您好，我是 GNKER 的 Anna。{company} 是否在找演示器"
                "（翻页笔）供应商？我们的{product}支持 OEM/ODM 定制，"
                "MOQ 10 台起，样品收费但下单可抵扣。方便的话我发"
                "一份产品目录和报价给您参考？"
            ),
            "B": (
                "您好，我是 GNKER 的 Anna，专注为海外分销商供应"
                "{product}。想请教一下，{company} 目前演示器是"
                "自有品牌还是代理？我们可以 OEM 定制，MOQ 10 台"
                "起，生产约一周。需要我发规格和报价吗？"
            ),
        },
    ),
    "aio_intro": (
        "一体机开发信",
        {
            "A": (
                "您好，我是 GNKER 的 Anna。{company} 是否在找一体机"
                "电脑供应商？我们的{product}支持 OEM/ODM 定制，"
                "MOQ 10 台起，生产周期约一周，一年质保。方便的话"
                "我发一份规格和报价给您参考？"
            ),
            "B": (
                "您好，我是 GNKER 的 Anna，专注为海外渠道商供应"
                "{product}。想请教一下，{company} 现在一体机主要"
                "做教育、办公还是零售？我们可以按场景定制配置，"
                "MOQ 10 台起。需要我发规格和报价吗？"
            ),
        },
    ),
    "follow_up": (
        "跟进唤醒",
        {
            "A": (
                "您好，之前跟您介绍过{product}，不知道{company} "
                "是否有兴趣？如需样品或报价，我随时可以安排。祝商祺！"
            ),
            "B": (
                "您好，我是 GNKER 的 Anna，上次提到的{product}，"
                "{company} 这边有新的采购计划吗？样品收费但下单"
                "可抵扣，需要我发最新目录吗？"
            ),
        },
    ),
}

_DEFAULT_PRODUCT = {
    "presenter_intro": "演示器（翻页笔）",
    "aio_intro": "一体机电脑",
    "follow_up": "我们的产品",
}


def variant_for(phone: str) -> str:
    """Stable 50/50 A/B split keyed by the buyer number."""
    digest = hashlib.md5(
        whatsapp_qr.normalize_phone(phone).encode()
    ).hexdigest()
    return "B" if int(digest[:8], 16) % 2 else "A"


def render_template(template_key, variant, company_name="",
                    product_name=""):
    _label, variants = TEMPLATES[template_key]
    body = variants.get(variant) or variants["A"]
    return body.replace(
        "{company}", company_name or "贵司"
    ).replace(
        "{product}",
        product_name or _DEFAULT_PRODUCT.get(template_key, "我们的产品"),
    )


def pick_account(db: Session) -> WhatsappQrAccount | None:
    """Rotation: enabled account with fewest sends today (and
    under the daily cap); ties broken by id for determinism."""
    best, best_count = None, None
    for account in whatsapp_qr.list_accounts(db):
        if not account.enabled or account.circuit_state == "broken":
            continue
        count = whatsapp_qr.count_sent_today(db, account.id)
        if count >= whatsapp_qr.daily_limit_for(account):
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


# Dial code -> ISO country for the buyer-timezone send window.
# Longest-prefix match; unknown dial = no window (never guess a
# timezone we cannot name).
_DIAL_COUNTRY = {
    "1": "US", "7": "RU", "20": "EG", "27": "ZA", "30": "GR",
    "31": "NL", "32": "BE", "33": "FR", "34": "ES", "36": "HU",
    "39": "IT", "40": "RO", "41": "CH", "43": "AT", "44": "GB",
    "45": "DK", "46": "SE", "47": "NO", "48": "PL", "49": "DE",
    "51": "PE", "52": "MX", "54": "AR", "55": "BR", "56": "CL",
    "57": "CO", "58": "VE", "60": "MY", "61": "AU", "62": "ID",
    "63": "PH", "64": "NZ", "65": "SG", "66": "TH", "81": "JP",
    "82": "KR", "84": "VN", "86": "CN", "90": "TR", "91": "IN",
    "212": "MA", "234": "NG", "254": "KE", "351": "PT",
    "353": "IE", "358": "FI", "380": "UA", "420": "CZ",
    "852": "HK", "886": "TW", "966": "SA", "971": "AE",
    "972": "IL",
}


def buyer_country_code(phone: str) -> str:
    digits = whatsapp_qr.normalize_phone(phone)
    for length in (3, 2, 1):
        code = _DIAL_COUNTRY.get(digits[:length])
        if code:
            return code
    return ""


def buyer_send_window(phone: str, country: str = "",
                      now_utc: datetime | None = None):
    """(scheduled_after_utc|None, timezone_name).

    None scheduled_after = inside buyer-local Mon-Fri 09-17 (or
    timezone unknown) so an approved send may go now; otherwise
    the UTC moment the buyer's next business window opens —
    night approvals queue until then, never auto-send.
    """
    from app.services.funnel import lead_timezone, next_send_window
    from app.services.geo_country import COUNTRIES

    zone = lead_timezone(country) if country else ""
    country_name = country
    if not zone:
        iso = buyer_country_code(phone)
        if iso and iso in COUNTRIES:
            country_name, zone = COUNTRIES[iso]
    if not zone:
        return None, ""
    after = next_send_window(country_name, now_utc or datetime.utcnow())
    return after, zone


def check_peer_number(gateway, account_id, phone):
    """Pre-check via gateway onWhatsApp. (state, detail) with
    state valid/invalid/unknown; no gateway = unknown."""
    if gateway is None or not hasattr(gateway, "check_number"):
        return "unknown", "未接网关校验"
    try:
        return gateway.check_number(phone, account_id)
    except Exception as exc:  # noqa: BLE001 - pre-check never blocks
        return "unknown", f"校验异常：{exc.__class__.__name__}"



def enqueue(
    db: Session,
    *,
    peer_phone: str,
    company_name: str = "",
    peer_name: str = "",
    template_key: str = "presenter_intro",
    candidate_id: int | None = None,
    company_id: int | None = None,
    product_name: str = "",
    country: str = "",
    variant: str = "",
    gateway=None,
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
        return None, "没有可用的小号（未启用、熔断停用或今日已达养号上限）。"
    # Number pre-check: a definitively unregistered number never
    # enters the queue (saves the daily cap); unknown (gateway
    # offline) enqueues marked unchecked, recheckable later.
    number_check, _detail = check_peer_number(gateway, account.id, peer)
    if number_check == "invalid":
        return None, (
            f"号码 +{peer} 未注册 WhatsApp（预检），未入队，"
            "不占用小号限额。请核对号码。"
        )
    chosen_variant = (variant or variant_for(peer)).upper()
    if chosen_variant not in ("A", "B"):
        chosen_variant = variant_for(peer)
    body_zh = render_template(
        template_key, chosen_variant, company_name, product_name
    )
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
    scheduled_after, buyer_tz = buyer_send_window(peer, country)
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
        variant=chosen_variant,
        product_name=product_name or "",
        number_check=number_check,
        checked_at=datetime.utcnow() if gateway is not None else None,
        scheduled_after=scheduled_after,
        buyer_timezone=buyer_tz,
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
    if (
        account is None or not account.enabled
        or account.circuit_state == "broken"
    ):
        # Re-rotate to another healthy account.
        account = pick_account(db)
        if account is None:
            return False, "没有可用的小号（未启用、熔断停用或今日已达养号上限）。"
        row.account_id = account.id
    limit = whatsapp_qr.daily_limit_for(account)
    if whatsapp_qr.count_sent_today(db, account.id) >= limit:
        return False, (
            f"小号「{account.label}」今日已达上限 {limit} 条"
            f"（养号第 {whatsapp_qr.warmup_day(account)} 天），明天再发。"
        )
    # Buyer-timezone window: night/weekend approvals queue.
    after, _tz = buyer_send_window(row.peer_phone)
    row.scheduled_after = after
    if after is not None and after > datetime.utcnow():
        db.commit()
        return False, (
            "买家当地非工作时段，已排队：请在 "
            f"{after.strftime('%m-%d %H:%M')} UTC（买家工作时间）"
            "后再确认发送，不会自动发送。"
        )
    wait = interval_wait_seconds(db, account.id)
    if wait > 0:
        return False, f"防封间隔未到，请 {wait} 秒后再确认发送。"
    # Last-moment pre-check when never verified: invalid exits
    # the queue without burning a send.
    if row.number_check in ("", "unknown"):
        state, _d = check_peer_number(gateway, account.id, row.peer_phone)
        row.number_check = state
        row.checked_at = datetime.utcnow()
        if state == "invalid":
            row.status = OUTREACH_INVALID
            row.error = "预检：号码未注册 WhatsApp"
            db.commit()
            return False, "预检发现号码未注册 WhatsApp，已移出队列，未发送。"
    ok, data = gateway.send_text(row.peer_phone, row.body_sent, account.id)
    if not ok:
        row.status = "failed"
        row.error = str(data)[:500]
        db.commit()
        if _looks_like_ban(str(data)):
            circuit_break(
                db, account,
                f"发送异常疑似封号：{str(data)[:200]}", gateway=gateway,
            )
            return False, (
                f"发送失败且疑似封号，小号「{account.label}」已熔断"
                "停用，待确认队列已转移到其他小号。"
            )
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
    first_reply = row.status != OUTREACH_REPLIED
    if row.status == OUTREACH_REPLIED and row.opportunity_id:
        return row
    row.status = OUTREACH_REPLIED
    row.replied_at = datetime.utcnow()
    if first_reply:
        level, reason = grade_intent(db, text)
        row.intent_level = level
        row.intent_reason = reason
        row.intent_at = datetime.utcnow()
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
    if first_reply and row.intent_level == "high":
        _notify_admins(
            db, "waqr_high_intent",
            f"WhatsApp 获客高意向回复：{row.company_name or row.peer_phone}",
            f"{row.intent_reason}。买家回复：{(text or '')[:160]}",
            url=(f"/opportunities/{row.opportunity_id}"
                 if row.opportunity_id else "/whatsapp-qr"),
            dedupe_prefix=f"waqr-intent-{row.id}",
        )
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
    per_variant: dict[str, dict] = {}
    intent_counts: dict[str, int] = {}
    for row in rows:
        if row.intent_level:
            intent_counts[row.intent_level] = (
                intent_counts.get(row.intent_level, 0) + 1
            )
        if row.status in (OUTREACH_SENT, OUTREACH_REPLIED):
            key = f"{row.template_key or '-'}·{row.variant or 'A'}"
            bucket = per_variant.setdefault(
                key, {"sent": 0, "replied": 0, "reply_rate": 0}
            )
            bucket["sent"] += 1
            if row.status == OUTREACH_REPLIED:
                bucket["replied"] += 1
    for bucket in per_variant.values():
        if bucket["sent"]:
            bucket["reply_rate"] = round(
                bucket["replied"] / bucket["sent"] * 100, 1
            )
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
        "invalid": by_status.get(OUTREACH_INVALID, 0),
        "per_variant": per_variant,
        "intent_counts": intent_counts,
    }


# --- Circuit breaker (ban anomaly) ---------------------------------

_BAN_MARKERS = (
    "forbidden", "banned", "blocked", "logged out", "loggedout",
    "401", "403", "not authorized", "unauthorized",
)


def _looks_like_ban(text: str) -> bool:
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _BAN_MARKERS)


def _notify_admins(db, kind, title, body="", url="/whatsapp-qr",
                   dedupe_prefix=""):
    from app.models.user import User
    from app.services.functional import notify

    for user in db.query(User).all():
        if user.is_admin and user.is_active:
            notify(
                db, user.id, kind, title, body, url=url,
                dedupe_key=(
                    f"{dedupe_prefix}:{user.id}" if dedupe_prefix else ""
                ),
            )


def circuit_break(db: Session, account, reason: str,
                  gateway=None) -> dict:
    """Ban/logout anomaly: disable ONLY this account, move its
    pending queue to healthy accounts (rotation), notify admins.
    Idempotent — an already-broken account just reports."""
    if account is None:
        return {"moved": 0, "stranded": 0}
    already = account.circuit_state == "broken"
    account.enabled = False
    account.circuit_state = "broken"
    account.circuit_at = datetime.utcnow()
    account.last_error = f"熔断停用：{reason}"[:500]
    db.commit()
    if gateway is not None and hasattr(gateway, "logout"):
        try:
            gateway.logout(account.id)
        except Exception:  # noqa: BLE001 - session already dead
            pass
    moved = stranded = 0
    pending = (
        db.query(WhatsappQrOutreach)
        .filter(
            WhatsappQrOutreach.account_id == account.id,
            WhatsappQrOutreach.status == OUTREACH_PENDING,
        )
        .all()
    )
    for row in pending:
        target = pick_account(db)
        if target is None:
            stranded += 1
            continue
        row.account_id = target.id
        moved += 1
    db.commit()
    if not already:
        _notify_admins(
            db, "waqr_circuit",
            f"小号「{account.label}」已熔断停用",
            f"{reason}。待确认队列转移 {moved} 条"
            + (f"，{stranded} 条无可用小号暂留" if stranded else "")
            + "。请检查该小号是否被封，确认后再手动重新启用。",
            dedupe_prefix=f"waqr-circuit-{account.id}-"
                          f"{account.circuit_at:%Y%m%d%H%M}",
        )
    return {"moved": moved, "stranded": stranded}


# --- Reply intent grading ------------------------------------------

_HIGH_WORDS = (
    "price", "quote", "quotation", "moq", "sample", "order",
    "catalog", "catalogue", "bulk", "distributor", "wholesale",
    "报价", "价格", "样品", "下单", "目录", "批发", "代理",
    "preis", "angebot", "muster", "prix", "devis", "precio",
    "cotización", "muestra",
)
_LOW_WORDS = (
    "not interested", "no thanks", "no need", "already have",
    "没兴趣", "不需要", "不用了", "kein interesse",
    "pas intéressé", "no me interesa",
)


def grade_intent(db: Session, text: str) -> tuple[str, str]:
    """(level, reason): AI chain when configured, keyword
    heuristic otherwise / on AI failure. Never raises."""
    body = (text or "").strip()
    if not body:
        return "low", "空回复"
    try:
        from app.services import ai_chain

        if ai_chain.is_configured(db):
            raw = ai_chain.complete(
                [
                    {
                        "role": "system",
                        "content": (
                            "You grade B2B buyer replies to a "
                            "presentation-remote / all-in-one-PC "
                            "supplier outreach. Reply ONLY JSON: "
                            '{"level":"high|medium|low",'
                            '"reason":"short Chinese reason"}. '
                            "high = asks price/MOQ/sample/catalog/"
                            "order or clear buying intent; low = "
                            "refusal/irrelevant; medium = polite "
                            "or unclear."
                        ),
                    },
                    {"role": "user", "content": body[:1000]},
                ],
                max_tokens=200, temperature=0.1, db=db,
            )
            match = re.search(r"\{.*\}", raw or "", re.S)
            if match:
                data = json.loads(match.group(0))
                level = str(data.get("level") or "").lower()
                if level in ("high", "medium", "low"):
                    return level, str(data.get("reason") or "")[:200]
    except Exception:  # noqa: BLE001 - grading must not break reply flow
        pass
    lowered = body.lower()
    if any(word in lowered for word in _LOW_WORDS):
        return "low", "关键词：明确拒绝"
    if any(word in lowered for word in _HIGH_WORDS):
        return "high", "关键词：问价/样品/目录等购买信号"
    return "medium", "关键词：无明确信号"


def high_intent_recent(db: Session, limit: int = 10) -> list:
    """High-intent outreach replies for the today page."""
    return (
        db.query(WhatsappQrOutreach)
        .filter(
            WhatsappQrOutreach.intent_level == "high",
            WhatsappQrOutreach.status == OUTREACH_REPLIED,
        )
        .order_by(WhatsappQrOutreach.replied_at.desc().nullslast())
        .limit(limit)
        .all()
    )


# --- Candidate website WhatsApp harvest ----------------------------

_WA_LINK_RE = re.compile(
    r"(?:wa\.me/|api\.whatsapp\.com/send\?phone=|"
    r"whatsapp\.com/send\?phone=|whatsapp://send\?phone=)"
    r"\+?(\d[\d\s\-()]{6,}\d)",
    re.I,
)


def extract_whatsapp_numbers(html: str) -> list[str]:
    """Numbers the company itself publishes as WhatsApp links.
    Plain phone numbers in text are NOT harvested (never guess
    a number is on WhatsApp)."""
    out = []
    for match in _WA_LINK_RE.finditer(html or ""):
        digits = whatsapp_qr.normalize_phone(match.group(1))
        if 8 <= len(digits) <= 15 and digits not in out:
            if not whatsapp_qr.is_blacklisted(digits):
                out.append(digits)
    return out


def harvest_candidate_whatsapp(db: Session, candidate,
                               fetch=None) -> tuple[str, str]:
    """Fetch the candidate homepage (+/contact) and store the
    published WhatsApp number. Returns (phone, error)."""
    website = (getattr(candidate, "website", "") or "").strip()
    if not website:
        return "", "候选没有官网，无法补全 WhatsApp 号码。"
    if fetch is None:
        from app.services.page_fetch import FetchError, fetch_html

        def fetch(url):
            try:
                return fetch_html(url)
            except FetchError:
                return ""
    base = website if "://" in website else f"https://{website}"
    numbers: list[str] = []
    for url in (base, base.rstrip("/") + "/contact"):
        html = fetch(url) or ""
        numbers = extract_whatsapp_numbers(html)
        if numbers:
            break
    candidate.whatsapp_checked_at = datetime.utcnow()
    if numbers:
        candidate.whatsapp_phone = numbers[0]
        candidate.whatsapp_source = "website"
        db.commit()
        return numbers[0], ""
    candidate.whatsapp_phone = ""
    candidate.whatsapp_source = "website_none"
    db.commit()
    return "", "官网未公布 WhatsApp 链接（wa.me），未猜测号码。"


def recheck_number(db: Session, row, gateway) -> tuple[str, str]:
    """Re-run the pre-check for a queued row; invalid exits."""
    state, detail = check_peer_number(gateway, row.account_id,
                                      row.peer_phone)
    row.number_check = state
    row.checked_at = datetime.utcnow()
    if state == "invalid" and row.status == OUTREACH_PENDING:
        row.status = OUTREACH_INVALID
        row.error = "预检：号码未注册 WhatsApp"
    db.commit()
    label = {"valid": "已注册 WhatsApp", "invalid": "未注册，已移出队列",
             "unknown": "暂时无法校验（小号未连接）"}[state]
    return state, label + (f"（{detail}）" if detail and state == "unknown" else "")
