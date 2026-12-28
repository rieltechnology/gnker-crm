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
    WhatsappQrAccount,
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


@router.get("/whatsapp-qr")
def whatsapp_qr_page(
    request: Request,
    a: int = 0,
    c: int = 0,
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
        })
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
            sent_today=sent_today,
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


@router.post("/whatsapp-qr/send")
def whatsapp_qr_send(
    to: str = Form(""),
    text: str = Form(""),
    account_id: int = Form(0),
    db: Session = Depends(get_db),
    user=Depends(get_admin_user),
):
    """Single manual reply from one account — no broadcast."""
    account = _resolve_account(db, account_id, enabled_only=True)
    if account is None or not account.enabled:
        return _redirect(error="扫码通道未启用，不能发送。")
    peer, error = whatsapp_qr.validate_trial_phone(to)
    if error:
        return _redirect(error=error, account=account.id)
    body = (text or "").strip()
    if not body:
        return _redirect(error="消息不能为空。", account=account.id)
    sent_today = whatsapp_qr.count_sent_today(db, account.id)
    if sent_today >= whatsapp_qr.DAILY_SEND_LIMIT:
        return _redirect(
            error=(
                f"小号「{account.label}」今日已发 {sent_today} 条，"
                f"达到每号每日上限 {whatsapp_qr.DAILY_SEND_LIMIT} 条。"
                "限流是防封措施，明天再发；正式客户沟通请走官方 "
                "WhatsApp 通道。"
            ),
            account=account.id,
        )
    conv = _get_or_create_conversation(db, account, peer)
    ok, data = gateway.send_text(peer, body, account.id)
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
        return _redirect(
            error=f"发送失败：{data}", conv=conv.id, account=account.id
        )
    return _redirect(ok="已发送。", conv=conv.id, account=account.id)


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
    db.commit()
    return {"ok": True, "conversation_id": conv.id,
            "account_id": account.id}
