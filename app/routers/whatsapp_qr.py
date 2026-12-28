"""WhatsApp 扫码通道（非官方 Baileys 协议）— 多小号独立页面与路由。

Completely separate from the official Cloud API channel
(app/routers/whatsapp.py): own page /whatsapp-qr, own tables
(whatsapp_qr_*), own gateway process. Nothing here reads or
writes official conversations, broadcast quotas or automation.

Multiple small numbers: each WhatsappQrAccount has its own
switch, gateway session/auth and conversations; the page
switches accounts with ?a=<id> and data never mixes. Guardrails
(app/services/whatsapp_qr.py) apply PER ACCOUNT: default OFF,
admin-only add/enable with risk confirmation, company numbers
180/188 blacklisted twice (typed number + gateway-bound
me_phone, mismatch also rejected), single manual replies only
with a per-account daily send cap. The gateway inbound endpoint
/api/whatsapp-qr/events is public-path listed in main.py and
authenticated by the shared secret header; events carry
account_id and land only in that account's conversations.
"""

import base64
import hmac
import secrets
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models.whatsapp_qr import (
    DIRECTION_INCOMING,
    DIRECTION_OUTGOING,
    STATUS_FAILED,
    STATUS_RECEIVED,
    STATUS_SENT,
    WhatsappQrAccount,
    WhatsappQrConversation,
    WhatsappQrMessage,
    WhatsappQrOutreach,
)
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query
from app.services import whatsapp_qr
from app.services import whatsapp_qr_outreach as outreach
from app.services import whatsapp_qr_gateway as gateway
from app.services.auth import get_admin_user, get_current_user

router = APIRouter(tags=["whatsapp-qr"])

_STATE_LABELS = {
    "unconfigured": "网关未部署",
    "unreachable": "网关不可达",
    "disconnected": "未连接",
    "connecting": "连接中…",
    "qr": "等待扫码",
    "connected": "已连接（小号在线）",
}


def _redirect(ok="", error="", conv=None, account=None):
    params = []
    if account:
        params.append(f"a={account}")
    if conv:
        params.append(f"c={conv}")
    if ok:
        params.append("ok=" + quote(ok))
    if error:
        params.append("error=" + quote(error))
    url = "/whatsapp-qr" + ("?" + "&".join(params) if params else "")
    return RedirectResponse(url=url, status_code=303)


def _resolve_account(db, account_id, *, enabled_only=False):
    """Explicit id, else first (enabled) account — legacy calls
    without an account keep working on the first small number."""
    account = whatsapp_qr.get_account(db, account_id)
    if account is not None:
        return account
    accounts = whatsapp_qr.list_accounts(db)
    if enabled_only:
        accounts = [a for a in accounts if a.enabled]
    return accounts[0] if accounts else None


def _enforce_bound_number(
    db: Session, account: WhatsappQrAccount, status: dict
) -> str:
    """Second gate per account: the gateway-bound number must be
    exactly this account's declared small number. Blacklisted
    company number or a different number (wrong phone scanned
    into this slot) -> logout that session, disable that account
    only, record the error. Returns the error or ''."""
    me = status.get("me_phone")
    if not me:
        return ""
    me_norm = whatsapp_qr.normalize_phone(me)
    if whatsapp_qr.is_blacklisted(me_norm):
        message = (
            f"网关实绑号码 {me_norm} 是公司主号（180/188），"
            f"已自动断开并关闭小号「{account.label}」。"
            "只能用一次性小号。"
        )
    elif me_norm != account.phone:
        message = (
            f"扫码实绑号码 {me_norm} 与小号「{account.label}」"
            f"登记号码 {account.phone} 不一致，已自动断开并关闭"
            "该小号，避免会话串号。请用登记的小号手机重新扫码。"
        )
    else:
        return ""
    gateway.logout(account.id)
    whatsapp_qr.disable_account(db, account)
    whatsapp_qr.record_account_error(db, account, message)
    return message


def _maybe_circuit_break(db, account, status):
    """Gateway reports loggedOut(401)/forbidden(403) on an
    enabled account = ban anomaly: circuit-break it (disable +
    move queue + notify). Manual logout carries no code."""
    code = (status or {}).get("disconnect_code")
    if (
        code in (401, 403)
        and account.enabled
        and account.circuit_state != "broken"
        and (status or {}).get("state") != "connected"
    ):
        outreach.circuit_break(
            db, account,
            f"网关断开代码 {code}（疑似封号/被踢下线）",
            gateway=gateway,
        )
        return True
    return False


def _get_or_create_conversation(db, account, peer_phone, peer_name=""):
    conv = (
        db.query(WhatsappQrConversation)
        .filter(
            WhatsappQrConversation.account_id == account.id,
            WhatsappQrConversation.peer_phone == peer_phone,
        )
        .first()
    )
    if conv is None:
        conv = WhatsappQrConversation(
            site_id=1,
            account_id=account.id,
            peer_phone=peer_phone,
            peer_name=peer_name or "",
        )
        db.add(conv)
        db.flush()
    elif peer_name and not conv.peer_name:
        conv.peer_name = peer_name
    return conv


_OUTREACH_FILTERS = (
    "pending", "sent", "replied", "rejected",
    "failed", "optout", "invalid",
)


@router.get("/whatsapp-qr")
def whatsapp_qr_page(
    request: Request,
    a: int = 0,
    c: int = 0,
    oq: str = "",
    oid: int = 0,
    opage: int = 1,
    ok: str = "",
    error: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    accounts = whatsapp_qr.list_accounts(db)
    selected_account = _resolve_account(db, a)
    statuses = gateway.fetch_statuses()
    # Bound-number gate for every account with a live session.
    for account in accounts:
        status = statuses["sessions"].get(str(account.id))
        if status:
            if status.get("state") == "connected":
                whatsapp_qr.note_connected(db, account)
            _maybe_circuit_break(db, account, status)
            message = _enforce_bound_number(db, account, status)
            if message and not error:
                error = message
    if accounts:
        statuses = gateway.fetch_statuses()
        accounts = whatsapp_qr.list_accounts(db)
        if selected_account is not None:
            selected_account = whatsapp_qr.get_account(
                db, selected_account.id
            )
    gw = {"configured": statuses["configured"], "state": "disconnected",
          "qr_png_data_url": None, "me_phone": None, "me_name": None,
          "error": statuses["error"]}
    if not statuses["configured"]:
        gw["state"] = "unconfigured"
    elif statuses["error"]:
        gw["state"] = "unreachable"
    elif selected_account is not None:
        gw = statuses["sessions"].get(str(selected_account.id), gw)

    conversations = []
    selected = None
    messages = []
    sent_today = 0
    if selected_account is not None:
        conversations = (
            db.query(WhatsappQrConversation)
            .filter(
                WhatsappQrConversation.account_id
                == selected_account.id
            )
            .order_by(
                WhatsappQrConversation.last_message_at
                .desc().nullslast(),
                WhatsappQrConversation.id.desc(),
            )
            .limit(100)
            .all()
        )
        sent_today = whatsapp_qr.count_sent_today(
            db, selected_account.id
        )
    if c:
        selected = db.get(WhatsappQrConversation, c)
        # Never show another account's conversation.
        if (
            selected is not None
            and selected_account is not None
            and selected.account_id != selected_account.id
        ):
            selected = None
    if selected is None and conversations:
        selected = conversations[0]
    messages_total = 0
    if selected is not None:
        # 最近 200 条（旧版取最旧 200 条，长会话看不到新消息）；
        # 总数随页明示截断。
        messages = (
            db.query(WhatsappQrMessage)
            .filter(WhatsappQrMessage.conversation_id == selected.id)
            .order_by(WhatsappQrMessage.id.desc())
            .limit(200)
            .all()
        )
        messages.reverse()
        messages_total = (
            db.query(WhatsappQrMessage)
            .filter(WhatsappQrMessage.conversation_id == selected.id)
            .count()
        )
        if selected.unread:
            selected.unread = 0
            db.commit()
        # Buyer messages auto-translate to Chinese (cached,
        # fail-soft: original + note, never blocks reading).
        translate_failed = whatsapp_qr.ensure_message_translations(
            db, messages
        )
    if selected is None:
        translate_failed = set()
    peer_lang = (
        whatsapp_qr.peer_language(db, selected) if selected else ""
    )
    from app.services.language import language_name

    account_rows = []
    for account in accounts:
        status = statuses["sessions"].get(str(account.id))
        state = (
            status["state"] if status
            else ("unconfigured" if not statuses["configured"]
                  else "unreachable" if statuses["error"]
                  else "disconnected")
        )
        account_rows.append({
            "daily_limit": whatsapp_qr.daily_limit_for(account),
            "warmup_day": whatsapp_qr.warmup_day(account),
            "account": account,
            "state": state,
            "state_label": _STATE_LABELS.get(state, state),
            "sent_today": whatsapp_qr.count_sent_today(db, account.id),
            "unread": sum(
                c.unread or 0
                for c in db.query(WhatsappQrConversation)
                .filter(
                    WhatsappQrConversation.account_id == account.id
                )
                .all()
            ),
            "conversations": (
                db.query(WhatsappQrConversation)
                .filter(
                    WhatsappQrConversation.account_id == account.id
                )
                .order_by(
                    WhatsappQrConversation.last_message_at
                    .desc().nullslast(),
                    WhatsappQrConversation.id.desc(),
                )
                .limit(20)
                .all()
            ),
            "conversations_total": (
                db.query(WhatsappQrConversation)
                .filter(
                    WhatsappQrConversation.account_id == account.id
                )
                .count()
            ),
        })
    # 获客队列左列表右详情：状态筛选（oq）+ 选中条目（oid，
    # 缺省首条待确认，无则首条）；只读查询，不触发送路径。
    outreach_filter = oq if oq in _OUTREACH_FILTERS else ""
    _oq_query = db.query(WhatsappQrOutreach)
    if outreach_filter:
        _oq_query = _oq_query.filter(
            WhatsappQrOutreach.status == outreach_filter
        )
    from sqlalchemy import case

    # 获客队列分页 20/页（第3批，旧版静默截断 50 条）：总数与页码
    # 明示，筛选/账号参数随翻页保留（paginate_query 保留 query）。
    outreach_pagination = paginate_query(
        _oq_query.order_by(
            # 待确认置顶（先处理要确认的），其余新→旧。
            case((WhatsappQrOutreach.status == "pending", 0), else_=1),
            WhatsappQrOutreach.id.desc(),
        ),
        request,
        page_param="opage",
    )
    outreach_queue = outreach_pagination.items
    outreach_selected = next(
        (r for r in outreach_queue if r.id == oid), None
    )
    if outreach_selected is None and oid:
        # 深链选中的条目不在本页也照常打开详情，不假装不存在。
        outreach_selected = db.get(WhatsappQrOutreach, oid)
    outreach_selected = outreach_selected or next(
        (r for r in outreach_queue if r.status == "pending"), None
    ) or (outreach_queue[0] if outreach_queue else None)
    return templates.TemplateResponse(
        request,
        "whatsapp_qr/index.html",
        page_ctx(
            request,
            "whatsapp_qr",
            qr=whatsapp_qr.get_qr_channel_settings(db),
            accounts=account_rows,
            selected_account=selected_account,
            gw=gw,
            gw_state_label=_STATE_LABELS.get(gw["state"], gw["state"]),
            conversations=conversations,
            selected=selected,
            messages=messages,
            messages_total=messages_total,
            sent_today=sent_today,
            translate_failed=translate_failed,
            peer_lang=peer_lang,
            peer_lang_name=language_name(peer_lang) if peer_lang else "",
            outreach_queue=outreach_queue,
            outreach_pagination=outreach_pagination,
            outreach_filter=outreach_filter,
            outreach_selected=outreach_selected,
            outreach_templates=outreach.TEMPLATES,
            outreach_stats=outreach.stats(db),
            ok=ok,
            error=error,
        ),
    )


@router.post("/whatsapp-qr/accounts")
def whatsapp_qr_account_add(
    label: str = Form(""),
    phone: str = Form(""),
    risk_confirmed: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    account, error = whatsapp_qr.create_account(
        db,
        label=label,
        phone=phone,
        risk_confirmed=risk_confirmed in ("on", "true", "1", "yes"),
    )
    if error:
        return _redirect(error=error)
    return _redirect(
        ok=f"小号「{account.label}」已添加。下一步点「开始扫码」"
           "用该小号手机扫二维码登录。",
        account=account.id,
    )


@router.post("/whatsapp-qr/accounts/{account_id}/enable")
def whatsapp_qr_account_enable(
    account_id: int,
    risk_confirmed: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    account = whatsapp_qr.get_account(db, account_id)
    if account is None:
        return _redirect(error="小号不存在。")
    error = whatsapp_qr.enable_account(
        db, account,
        risk_confirmed=risk_confirmed in ("on", "true", "1", "yes"),
    )
    if error:
        return _redirect(error=error, account=account.id)
    return _redirect(
        ok=f"小号「{account.label}」已启用。", account=account.id
    )


@router.post("/whatsapp-qr/accounts/{account_id}/disable")
def whatsapp_qr_account_disable(
    account_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    account = whatsapp_qr.get_account(db, account_id)
    if account is None:
        return _redirect(error="小号不存在。")
    gateway.logout(account.id)
    whatsapp_qr.disable_account(db, account)
    return _redirect(
        ok=f"小号「{account.label}」已停用，网关登录态已断开。"
           "其他小号不受影响。",
        account=account.id,
    )


@router.post("/whatsapp-qr/accounts/{account_id}/delete")
def whatsapp_qr_account_delete(
    account_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    account = whatsapp_qr.get_account(db, account_id)
    if account is None:
        return _redirect(error="小号不存在。")
    label = account.label
    # Wipe that account's gateway session/auth first.
    gateway.logout(account.id)
    whatsapp_qr.delete_account(db, account)
    return _redirect(
        ok=f"小号「{label}」已删除，其会话与登录态已清除。"
           "其他小号不受影响。"
    )


@router.post("/whatsapp-qr/accounts/{account_id}/connect")
def whatsapp_qr_account_connect(
    account_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    account = whatsapp_qr.get_account(db, account_id)
    if account is None:
        return _redirect(error="小号不存在。")
    if not account.enabled:
        return _redirect(
            error="该小号未启用，先启用并确认风险再扫码。",
            account=account.id,
        )
    ok, data = gateway.connect(account.id)
    if not ok:
        return _redirect(error=str(data), account=account.id)
    message = _enforce_bound_number(
        db, account, gateway.fetch_status(account.id)
    )
    if message:
        return _redirect(error=message, account=account.id)
    return _redirect(
        ok=f"已开始扫码登录，请用小号「{account.label}」手机扫二维码。",
        account=account.id,
    )


@router.post("/whatsapp-qr/accounts/{account_id}/logout")
def whatsapp_qr_account_logout(
    account_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    account = whatsapp_qr.get_account(db, account_id)
    if account is None:
        return _redirect(error="小号不存在。")
    ok, data = gateway.logout(account.id)
    if not ok:
        return _redirect(error=str(data), account=account.id)
    return _redirect(
        ok=f"小号「{account.label}」网关已断开并清除登录态，"
           "下次需重新扫码。",
        account=account.id,
    )


# --- Legacy single-account endpoints (first account) ---

@router.post("/whatsapp-qr/enable")
def whatsapp_qr_enable(
    phone: str = Form(""),
    risk_confirmed: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    error = whatsapp_qr.enable_qr_channel(
        db,
        phone=phone,
        risk_confirmed=risk_confirmed in ("on", "true", "1", "yes"),
    )
    if error:
        return _redirect(error=error)
    account = whatsapp_qr.find_account_by_phone(db, phone)
    return _redirect(
        ok="扫码通道已启用。下一步点「开始扫码」用小号手机扫二维码登录。",
        account=account.id if account else None,
    )


@router.post("/whatsapp-qr/disable")
def whatsapp_qr_disable(
    account_id: int = Form(0),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    account = _resolve_account(db, account_id)
    if account is not None:
        gateway.logout(account.id)
        whatsapp_qr.disable_account(db, account)
        return _redirect(
            ok="扫码通道已关闭，网关登录态已断开。", account=account.id
        )
    return _redirect(ok="扫码通道已关闭。")


@router.post("/whatsapp-qr/connect")
def whatsapp_qr_connect(
    account_id: int = Form(0),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    account = _resolve_account(db, account_id, enabled_only=True)
    if account is None or not account.enabled:
        return _redirect(error="扫码通道未启用，先启用并确认风险再扫码。")
    return whatsapp_qr_account_connect(account.id, db=db, user=user)


@router.post("/whatsapp-qr/logout")
def whatsapp_qr_logout(
    account_id: int = Form(0),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    account = _resolve_account(db, account_id)
    if account is None:
        return _redirect(error="还没有小号。")
    return whatsapp_qr_account_logout(account.id, db=db, user=user)


# Outgoing image: magic-byte sniffed (never trust the filename),
# <=10MB, stored under uploads/whatsapp-qr/<account_id>/ and sent
# through the gateway as a native Baileys image message.
_IMAGE_TYPES = (
    (b"\xff\xd8\xff", "image/jpeg", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", ".png"),
    (b"GIF87a", "image/gif", ".gif"),
    (b"GIF89a", "image/gif", ".gif"),
)
_MAX_IMAGE_BYTES = 10 * 1024 * 1024


def _sniff_image(data: bytes):
    """(mime, ext) from magic bytes, or None. WebP is RIFF....WEBP."""
    for magic, mime, ext in _IMAGE_TYPES:
        if data.startswith(magic):
            return mime, ext
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    return None


@router.post("/whatsapp-qr/send")
async def whatsapp_qr_send(
    to: str = Form(""),
    text: str = Form(""),
    account_id: int = Form(0),
    auto_translate: str = Form(""),
    preview_text: str = Form(""),
    preview_source: str = Form(""),
    image: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    """Single manual reply (text and/or one image) from one
    account — no broadcast. The typed text becomes the image
    caption when an image is attached."""
    account = _resolve_account(db, account_id, enabled_only=True)
    if account is None or not account.enabled:
        return _redirect(error="扫码通道未启用，不能发送。")
    peer, error = whatsapp_qr.validate_trial_phone(to)
    if error:
        return _redirect(error=error, account=account.id)
    body = (text or "").strip()
    image_data = b""
    image_mime = image_ext = ""
    if image is not None and image.filename:
        image_data = await image.read()
        if len(image_data) > _MAX_IMAGE_BYTES:
            return _redirect(
                error="图片超过 10MB，请压缩后再发。",
                account=account.id,
            )
        sniffed = _sniff_image(image_data)
        if sniffed is None:
            return _redirect(
                error="只支持 JPG / PNG / GIF / WebP 图片。",
                account=account.id,
            )
        image_mime, image_ext = sniffed
    if not body and not image_data:
        return _redirect(error="消息不能为空。", account=account.id)
    sent_today = whatsapp_qr.count_sent_today(db, account.id)
    daily_limit = whatsapp_qr.daily_limit_for(account)
    if sent_today >= daily_limit:
        return _redirect(
            error=(
                f"小号「{account.label}」今日已发 {sent_today} 条，"
                f"达到今日上限 {daily_limit} 条"
                f"（养号第 {whatsapp_qr.warmup_day(account)} 天）。"
                "限流是防封措施，明天再发；正式客户沟通请走官方 "
                "WhatsApp 通道。"
            ),
            account=account.id,
        )
    conv = _get_or_create_conversation(db, account, peer)
    # Chinese typed by the operator -> buyer's language. A
    # preview the operator already reviewed (same source text)
    # is sent as-is; otherwise translate now. Failure = not sent.
    sent_body = body
    original_body = ""
    if auto_translate == "1" and body:
        from app.services.language import contains_cjk

        if contains_cjk(body):
            target = whatsapp_qr.peer_language(db, conv)
            if target != "zh":
                if preview_text.strip() and \
                        preview_source.strip() == body:
                    sent_body = preview_text.strip()
                else:
                    from app.services.translation import (
                        TranslateError,
                        translate_chat_text,
                    )

                    try:
                        sent_body = translate_chat_text(
                            db, body, target,
                            context=whatsapp_qr.chat_context(db, conv),
                        )
                    except TranslateError:
                        return _redirect(
                            error=(
                                "自动翻译失败，消息未发送。请重试，"
                                "或关掉「翻译发送」改用外语直发。"
                            ),
                            conv=conv.id, account=account.id,
                        )
                original_body = body
    media_path = ""
    if image_data:
        rel = (
            f"whatsapp-qr/{account.id}/"
            f"{secrets.token_hex(8)}{image_ext}"
        )
        dest = Path(settings.uploads_dir) / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(image_data)
        media_path = rel
        ok, data = gateway.send_image(
            peer,
            base64.b64encode(image_data).decode("ascii"),
            image_mime,
            sent_body,
            account.id,
        )
    else:
        ok, data = gateway.send_text(peer, sent_body, account.id)
    db.add(
        WhatsappQrMessage(
            conversation_id=conv.id,
            direction=DIRECTION_OUTGOING,
            body_text=sent_body,
            original_body=original_body,
            media_path=media_path,
            provider_id=(data.get("provider_id") if ok else None),
            status=STATUS_SENT if ok else STATUS_FAILED,
        )
    )
    conv.last_message_at = datetime.utcnow()
    db.commit()
    if not ok:
        return _redirect(
            error=f"发送失败：{data}", conv=conv.id, account=account.id
        )
    return _redirect(ok="已发送。", conv=conv.id, account=account.id)


@router.post("/whatsapp-qr/translate-preview")
def whatsapp_qr_translate_preview(
    to: str = Form(""),
    text: str = Form(""),
    account_id: int = Form(0),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    """Preview the buyer-language translation before sending.
    Human reviews the exact text that will go out."""
    from app.services.language import contains_cjk, language_name
    from app.services.translation import (
        TranslateError,
        translate_chat_text,
    )

    account = _resolve_account(db, account_id, enabled_only=True)
    if account is None:
        return JSONResponse(
            {"ok": False, "error": "扫码通道未启用。"}, status_code=400
        )
    peer, error = whatsapp_qr.validate_trial_phone(to)
    if error:
        return JSONResponse(
            {"ok": False, "error": error}, status_code=400
        )
    body = (text or "").strip()
    if not body:
        return JSONResponse(
            {"ok": False, "error": "先输入中文消息再预览译文。"},
            status_code=400,
        )
    conv = _get_or_create_conversation(db, account, peer)
    db.commit()
    target = whatsapp_qr.peer_language(db, conv)
    if target == "zh" or not contains_cjk(body):
        return {
            "ok": True, "target": target,
            "target_name": language_name(target),
            "translated": body, "unchanged": True,
        }
    try:
        translated = translate_chat_text(
            db, body, target,
            context=whatsapp_qr.chat_context(db, conv),
        )
    except TranslateError as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=502
        )
    return {
        "ok": True, "target": target,
        "target_name": language_name(target),
        "translated": translated, "unchanged": False,
    }



@router.post("/whatsapp-qr/outreach/enqueue")
def whatsapp_qr_outreach_enqueue(
    peer_phone: str = Form(""),
    company_name: str = Form(""),
    peer_name: str = Form(""),
    template_key: str = Form("presenter_intro"),
    candidate_id: int = Form(0),
    product_name: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    """Candidate/lead -> outreach queue (one named company, one
    phone, one template; translated text reviewed before send)."""
    cand_company = company_name
    cand_country = ""
    if candidate_id:
        from app.models.acquisition import AcquisitionCandidate

        cand = db.get(AcquisitionCandidate, candidate_id)
        if cand is not None:
            cand_company = cand_company or cand.company_name
            cand_country = cand.country or ""
            if not peer_phone and cand.whatsapp_phone:
                peer_phone = cand.whatsapp_phone
    row, error = outreach.enqueue(
        db, peer_phone=peer_phone, company_name=cand_company,
        peer_name=peer_name, template_key=template_key,
        candidate_id=candidate_id or None,
        product_name=product_name, country=cand_country,
        gateway=gateway,
    )
    if error:
        return _redirect(error=error)
    return _redirect(
        ok=f"已入获客队列（小号轮换分配），请人工确认译文后发送。",
        account=row.account_id,
    )


@router.post("/whatsapp-qr/outreach/{outreach_id}/approve")
def whatsapp_qr_outreach_approve(
    outreach_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    row = db.get(WhatsappQrOutreach, outreach_id)
    if row is None:
        return _redirect(error="获客条目不存在。")
    ok, message = outreach.approve_and_send(db, row, gateway)
    return _redirect(
        ok=message if ok else "", error="" if ok else message,
        account=row.account_id,
    )


@router.post("/whatsapp-qr/outreach/{outreach_id}/reject")
def whatsapp_qr_outreach_reject(
    outreach_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    row = db.get(WhatsappQrOutreach, outreach_id)
    if row is not None and row.status == "pending":
        row.status = "rejected"
        db.commit()
    return _redirect(ok="已拒绝该获客条目。")


@router.get("/whatsapp-qr/jump")
def whatsapp_qr_jump(
    phone: str = "",
    company_name: str = "",
    peer_name: str = "",
    template_key: str = "presenter_intro",
    candidate_id: int = 0,
    opportunity_id: int = 0,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    """One-click from opportunity / candidate / contact with a
    customer WhatsApp number: validate -> rotation-pick small
    number -> create conversation -> enqueue translated script ->
    land on the small-number page ready for human-confirm send."""
    if opportunity_id and not phone:
        from app.models import Opportunity, Person

        opp = db.get(Opportunity, opportunity_id)
        if opp is not None:
            if opp.person_id:
                person = db.get(Person, opp.person_id)
                if person is not None:
                    phone = person.phone or ""
                    peer_name = peer_name or person.name
            if opp.company_id and not company_name:
                from app.models import Company

                comp = db.get(Company, opp.company_id)
                if comp is not None:
                    company_name = comp.name
    row, error = outreach.enqueue(
        db, peer_phone=phone, company_name=company_name,
        peer_name=peer_name, template_key=template_key,
        candidate_id=candidate_id or None, gateway=gateway,
    )
    if error:
        return _redirect(error=error)
    account = whatsapp_qr.get_account(db, row.account_id)
    conv = _get_or_create_conversation(
        db, account, row.peer_phone, peer_name or company_name
    )
    db.commit()
    return RedirectResponse(
        url=(
            f"/whatsapp-qr?a={account.id}&c={conv.id}"
            f"&ok={quote('已自动选号并预填话术译文，确认后点获客队列「确认发送」直接发。')}"
        ),
        status_code=303,
    )

@router.post("/whatsapp-qr/outreach/{outreach_id}/recheck")
def whatsapp_qr_outreach_recheck(
    outreach_id: int,
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    row = db.get(WhatsappQrOutreach, outreach_id)
    if row is None:
        return _redirect(error="获客条目不存在。")
    _state, message = outreach.recheck_number(db, row, gateway)
    return _redirect(ok=f"号码预检：{message}", account=row.account_id)


@router.post("/whatsapp-qr/candidate/{candidate_id}/harvest-enqueue")
def whatsapp_qr_candidate_harvest_enqueue(
    candidate_id: int,
    template_key: str = Form("presenter_intro"),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    """Candidate website -> published WhatsApp number -> queue.
    Ecosystem bridge: 海外获客候选 -> 官网号码补全 -> 小号获客
    队列 (pre-check + A/B + buyer window), human-confirm send."""
    from app.models.acquisition import AcquisitionCandidate

    cand = db.get(AcquisitionCandidate, candidate_id)
    if cand is None:
        return _redirect(error="候选不存在。")
    phone = cand.whatsapp_phone
    if not phone:
        phone, error = outreach.harvest_candidate_whatsapp(db, cand)
        if error:
            return RedirectResponse(
                url="/acquisition/candidates?status=pending&notice="
                    + quote(error),
                status_code=303,
            )
    row, error = outreach.enqueue(
        db, peer_phone=phone, company_name=cand.company_name,
        template_key=template_key, candidate_id=cand.id,
        country=cand.country or "", gateway=gateway,
    )
    if error:
        return _redirect(error=error)
    return _redirect(
        ok=f"已从官网补全号码 +{phone} 并入获客队列，人工确认后发送。",
        account=row.account_id,
    )


@router.post("/api/whatsapp-qr/events")
async def whatsapp_qr_events(
    request: Request,
    db: Session = Depends(get_db),
):
    """Gateway inbound: messages + connection-state changes,
    scoped by account_id. Secret-authenticated; unconfigured
    secret rejects everything. Lands ONLY in whatsapp_qr_*
    tables, only in the owning account's conversations."""
    secret = gateway.gateway_secret()
    given = request.headers.get("x-gateway-secret", "")
    if not secret or not hmac.compare_digest(given, secret):
        return JSONResponse(
            {"ok": False, "error": "bad secret"}, status_code=401
        )
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            {"ok": False, "error": "bad json"}, status_code=400
        )
    if not isinstance(payload, dict):
        return JSONResponse(
            {"ok": False, "error": "bad payload"}, status_code=400
        )

    # Resolve the owning account: explicit id, else by bound
    # number, else first enabled (legacy gateway).
    account = whatsapp_qr.get_account(db, payload.get("account_id"))
    me_phone = payload.get("me_phone")
    if account is None and me_phone:
        account = whatsapp_qr.find_account_by_phone(db, me_phone)
    if account is None:
        account = _resolve_account(db, 0, enabled_only=True)

    # Bound-number gate on every event that carries it.
    if me_phone and account is not None:
        message = _enforce_bound_number(
            db, account, {"me_phone": me_phone}
        )
        if message:
            action = (
                "logout_blacklisted_me"
                if whatsapp_qr.is_blacklisted(me_phone)
                else "logout_mismatched_me"
            )
            return {"ok": False, "action": action,
                    "account_id": account.id}
    elif me_phone and whatsapp_qr.is_blacklisted(me_phone):
        gateway.logout(payload.get("account_id"))
        return {"ok": False, "action": "logout_blacklisted_me"}

    event_type = payload.get("type")
    if event_type == "connection":
        if account is not None:
            if payload.get("state") == "connected":
                whatsapp_qr.note_connected(db, account)
            _maybe_circuit_break(db, account, {
                "state": payload.get("state"),
                "disconnect_code": payload.get("disconnect_code"),
            })
        return {"ok": True, "state": payload.get("state"),
                "account_id": account.id if account else None}
    if event_type != "message":
        return {"ok": True, "ignored": event_type}

    if account is None or not account.enabled:
        return {"ok": True, "dropped": "channel_disabled"}

    peer = whatsapp_qr.normalize_phone(payload.get("peer_phone"))
    if not peer:
        return {"ok": True, "dropped": "no_peer"}
    if whatsapp_qr.is_blacklisted(peer):
        return {"ok": True, "dropped": "blacklisted_peer"}

    conv = _get_or_create_conversation(
        db, account, peer, str(payload.get("peer_name") or "")
    )
    provider_id = payload.get("provider_id") or None
    if provider_id:
        exists = (
            db.query(WhatsappQrMessage)
            .filter(
                WhatsappQrMessage.conversation_id == conv.id,
                WhatsappQrMessage.provider_id == provider_id,
            )
            .first()
        )
        if exists is not None:
            db.rollback()
            return {"ok": True, "dropped": "duplicate"}
    direction = (
        DIRECTION_OUTGOING
        if payload.get("direction") == DIRECTION_OUTGOING
        else DIRECTION_INCOMING
    )
    db.add(
        WhatsappQrMessage(
            conversation_id=conv.id,
            direction=direction,
            body_text=str(payload.get("text") or ""),
            provider_id=provider_id,
            status=(
                STATUS_SENT
                if direction == DIRECTION_OUTGOING
                else STATUS_RECEIVED
            ),
        )
    )
    conv.last_message_at = datetime.utcnow()
    if direction == DIRECTION_INCOMING:
        conv.unread = (conv.unread or 0) + 1
        if not conv.language:
            from app.services.language import detect_from_text

            conv.language = detect_from_text(
                str(payload.get("text") or "")
            ) or ""
        # Acquisition reply: mark replied / opt-out, build
        # company + opportunity automatically.
        outreach.handle_reply(
            db, account.id, peer, str(payload.get("text") or "")
        )
    db.commit()
    return {"ok": True, "conversation_id": conv.id,
            "account_id": account.id}
