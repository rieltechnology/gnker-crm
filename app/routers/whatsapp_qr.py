"""WhatsApp 扫码通道（非官方 Baileys 协议）— 独立页面与路由。

Completely separate from the official Cloud API channel
(app/routers/whatsapp.py): own page /whatsapp-qr, own tables
(whatsapp_qr_*), own gateway process. Nothing here reads or
writes official conversations, broadcast quotas or automation.

Guardrails (app/services/whatsapp_qr.py): default OFF, admin-only
enable with risk confirmation, company numbers 180/188
blacklisted twice (typed number + gateway-bound me_phone),
single manual replies only with a daily send cap. The gateway
inbound endpoint /api/whatsapp-qr/events is public-path listed in
main.py and authenticated by the shared secret header; with no
secret configured it rejects everything.
"""

import hmac
from datetime import datetime
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.whatsapp_qr import (
    DIRECTION_INCOMING,
    DIRECTION_OUTGOING,
    STATUS_FAILED,
    STATUS_RECEIVED,
    STATUS_SENT,
    WhatsappQrConversation,
    WhatsappQrMessage,
)
from app.rendering import templates
from app.routers.common import page_ctx
from app.services import whatsapp_qr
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


def _redirect(ok: str = "", error: str = "", conv: int | None = None):
    params = []
    if conv:
        params.append(f"c={conv}")
    if ok:
        params.append("ok=" + quote(ok))
    if error:
        params.append("error=" + quote(error))
    url = "/whatsapp-qr" + ("?" + "&".join(params) if params else "")
    return RedirectResponse(url=url, status_code=303)


def _enforce_bound_number_blacklist(db: Session, status: dict) -> bool:
    """Second blacklist gate: if the gateway actually bound a
    company main number (wrong phone scanned), log the gateway
    out, disable the channel and record the error. Returns True
    when the bound number was blacklisted."""
    me = status.get("me_phone")
    if not me or not whatsapp_qr.is_blacklisted(me):
        return False
    gateway.logout()
    whatsapp_qr.disable_qr_channel(db)
    whatsapp_qr.record_error(
        db,
        f"网关实绑号码 {whatsapp_qr.normalize_phone(me)} 是公司主号"
        "（180/188），已自动断开并关闭扫码通道。只能用一次性小号。",
    )
    return True


def _get_or_create_conversation(
    db: Session, peer_phone: str, peer_name: str = ""
) -> WhatsappQrConversation:
    conv = (
        db.query(WhatsappQrConversation)
        .filter(WhatsappQrConversation.peer_phone == peer_phone)
        .first()
    )
    if conv is None:
        conv = WhatsappQrConversation(
            site_id=1, peer_phone=peer_phone, peer_name=peer_name or ""
        )
        db.add(conv)
        db.flush()
    elif peer_name and not conv.peer_name:
        conv.peer_name = peer_name
    return conv


@router.get("/whatsapp-qr")
def whatsapp_qr_page(
    request: Request,
    c: int = 0,
    ok: str = "",
    error: str = "",
    db: Session = Depends(get_db),
    user=Depends(get_current_user),
):
    qr = whatsapp_qr.get_qr_channel_settings(db)
    status = gateway.fetch_status()
    if _enforce_bound_number_blacklist(db, status):
        qr = whatsapp_qr.get_qr_channel_settings(db)
        status = gateway.fetch_status()
        if not error:
            error = qr["last_error"]
    conversations = (
        db.query(WhatsappQrConversation)
        .order_by(
            WhatsappQrConversation.last_message_at.desc().nullslast(),
            WhatsappQrConversation.id.desc(),
        )
        .limit(100)
        .all()
    )
    selected = None
    messages = []
    if c:
        selected = db.get(WhatsappQrConversation, c)
    if selected is None and conversations:
        selected = conversations[0]
    if selected is not None:
        messages = (
            db.query(WhatsappQrMessage)
            .filter(WhatsappQrMessage.conversation_id == selected.id)
            .order_by(WhatsappQrMessage.id.asc())
            .limit(200)
            .all()
        )
        if selected.unread:
            selected.unread = 0
            db.commit()
    return templates.TemplateResponse(
        request,
        "whatsapp_qr/index.html",
        page_ctx(
            request,
            "whatsapp_qr",
            qr=qr,
            gw=status,
            gw_state_label=_STATE_LABELS.get(status["state"], status["state"]),
            conversations=conversations,
            selected=selected,
            messages=messages,
            sent_today=whatsapp_qr.count_sent_today(db),
            ok=ok,
            error=error,
        ),
    )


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
    return _redirect(
        ok="扫码通道已启用。下一步点「开始扫码」用小号手机扫二维码登录。"
    )


@router.post("/whatsapp-qr/disable")
def whatsapp_qr_disable(
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    # Closing the channel also disconnects the gateway session.
    gateway.logout()
    whatsapp_qr.disable_qr_channel(db)
    return _redirect(ok="扫码通道已关闭，网关登录态已断开。")


@router.post("/whatsapp-qr/connect")
def whatsapp_qr_connect(
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    if not whatsapp_qr.get_qr_channel_settings(db)["enabled"]:
        return _redirect(error="扫码通道未启用，先启用并确认风险再扫码。")
    ok, data = gateway.connect()
    if not ok:
        return _redirect(error=str(data))
    status = gateway.fetch_status()
    if _enforce_bound_number_blacklist(db, status):
        return _redirect(
            error=whatsapp_qr.get_qr_channel_settings(db)["last_error"]
        )
    return _redirect(ok="已开始扫码登录，请用小号手机扫下方二维码。")


@router.post("/whatsapp-qr/logout")
def whatsapp_qr_logout(
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    ok, data = gateway.logout()
    if not ok:
        return _redirect(error=str(data))
    return _redirect(ok="网关已断开并清除登录态，下次需重新扫码。")


@router.post("/whatsapp-qr/send")
def whatsapp_qr_send(
    to: str = Form(""),
    text: str = Form(""),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    """Single manual reply only — no broadcast on this channel."""
    if not whatsapp_qr.get_qr_channel_settings(db)["enabled"]:
        return _redirect(error="扫码通道未启用，不能发送。")
    peer, error = whatsapp_qr.validate_trial_phone(to)
    if error:
        # validate_trial_phone also hard-rejects 180/188 as peer:
        # the small number must never message company main numbers
        # through the unofficial channel either.
        return _redirect(error=error)
    body = (text or "").strip()
    if not body:
        return _redirect(error="消息不能为空。")
    sent_today = whatsapp_qr.count_sent_today(db)
    if sent_today >= whatsapp_qr.DAILY_SEND_LIMIT:
        return _redirect(
            error=(
                f"今日扫码通道已发 {sent_today} 条，达到每日上限 "
                f"{whatsapp_qr.DAILY_SEND_LIMIT} 条。限流是防封措施，"
                "明天再发；正式客户沟通请走官方 WhatsApp 通道。"
            )
        )
    conv = _get_or_create_conversation(db, peer)
    ok, data = gateway.send_text(peer, body)
    db.add(
        WhatsappQrMessage(
            conversation_id=conv.id,
            direction=DIRECTION_OUTGOING,
            body_text=body,
            provider_id=(data.get("provider_id") if ok else None),
            status=STATUS_SENT if ok else STATUS_FAILED,
        )
    )
    conv.last_message_at = datetime.utcnow()
    db.commit()
    if not ok:
        return _redirect(error=f"发送失败：{data}", conv=conv.id)
    return _redirect(ok="已发送。", conv=conv.id)


@router.post("/api/whatsapp-qr/events")
async def whatsapp_qr_events(
    request: Request,
    db: Session = Depends(get_db),
):
    """Gateway inbound: messages + connection-state changes.

    Secret-authenticated (X-Gateway-Secret vs env
    WHATSAPP_QR_GATEWAY_SECRET); unconfigured secret rejects
    everything. Lands ONLY in whatsapp_qr_* tables.
    """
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

    # Bound-number blacklist gate on every event that carries it.
    me_phone = payload.get("me_phone")
    if me_phone and whatsapp_qr.is_blacklisted(me_phone):
        gateway.logout()
        whatsapp_qr.disable_qr_channel(db)
        whatsapp_qr.record_error(
            db,
            f"网关实绑号码 {whatsapp_qr.normalize_phone(me_phone)} 是"
            "公司主号（180/188），已自动断开并关闭扫码通道。"
            "只能用一次性小号。",
        )
        return {"ok": False, "action": "logout_blacklisted_me"}

    event_type = payload.get("type")
    if event_type == "connection":
        return {"ok": True, "state": payload.get("state")}
    if event_type != "message":
        return {"ok": True, "ignored": event_type}

    if not whatsapp_qr.get_qr_channel_settings(db)["enabled"]:
        return {"ok": True, "dropped": "channel_disabled"}

    peer = whatsapp_qr.normalize_phone(payload.get("peer_phone"))
    if not peer:
        return {"ok": True, "dropped": "no_peer"}
    if whatsapp_qr.is_blacklisted(peer):
        # Company main numbers never enter the QR channel, even
        # as a peer.
        return {"ok": True, "dropped": "blacklisted_peer"}

    provider_id = payload.get("provider_id") or None
    if provider_id:
        exists = (
            db.query(WhatsappQrMessage)
            .filter(WhatsappQrMessage.provider_id == provider_id)
            .first()
        )
        if exists is not None:
            return {"ok": True, "dropped": "duplicate"}

    direction = (
        DIRECTION_OUTGOING
        if payload.get("direction") == DIRECTION_OUTGOING
        else DIRECTION_INCOMING
    )
    conv = _get_or_create_conversation(
        db, peer, str(payload.get("peer_name") or "")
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
    db.commit()
    return {"ok": True, "conversation_id": conv.id}
