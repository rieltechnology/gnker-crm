"""WhatsApp Business Platform (Cloud API) client — Graph API via httpx.

Callers pass the account's decrypted token; nothing here stores
tokens. Meta error bodies are scrubbed of the token before they are
raised or logged (the token must only ever appear in the in-memory
Authorization header and in the database's encrypted field).
"""

import httpx

from app.config import settings

MAX_TEXT_CHARS = 4096
MAX_MEDIA_BYTES = 10 * 1024 * 1024


class WhatsAppApiError(Exception):
    """Meta returned an error, or the call failed. `status` is the
    HTTP status when known; `meta_code` is Meta's error code."""

    def __init__(self, message: str, status: int | None = None, meta_code: int | None = None):
        super().__init__(message)
        self.status = status
        self.meta_code = meta_code


def _base() -> str:
    return f"{settings.whatsapp_graph_base.rstrip('/')}/{settings.whatsapp_api_version}"


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _scrub(text: str, token: str) -> str:
    if token and token in text:
        return text.replace(token, "[token]")
    return text


def _meta_message(data: dict) -> tuple[str, int | None]:
    """(human message, Meta error code) from a Graph error body."""
    err = data.get("error") or {}
    message = err.get("message") or "Meta 接口返回了错误"
    code = err.get("code")
    try:
        code = int(code) if code is not None else None
    except (TypeError, ValueError):
        code = None
    return str(message), code


def _raise_for_status(resp: httpx.Response, token: str, action: str) -> dict:
    if resp.status_code in (200, 201):
        try:
            return resp.json()
        except ValueError:
            return {}
    try:
        data = resp.json()
    except ValueError:
        data = {}
    message, code = _meta_message(data)
    raise WhatsAppApiError(
        f"{action}失败：{_scrub(message, token)[:300]}",
        resp.status_code,
        code,
    )


def _post(path: str, token: str, payload: dict | None = None, action: str = "调用 Meta 接口") -> dict:
    try:
        resp = httpx.post(
            f"{_base()}/{path.lstrip('/')}",
            headers=_headers(token),
            json=payload or {},
            timeout=30,
        )
    except httpx.HTTPError as e:
        raise WhatsAppApiError(f"{action}失败：网络错误（{e.__class__.__name__}）") from e
    return _raise_for_status(resp, token, action)


def _get(path: str, token: str, params: dict | None = None, action: str = "调用 Meta 接口") -> dict:
    try:
        resp = httpx.get(
            f"{_base()}/{path.lstrip('/')}",
            headers=_headers(token),
            params=params or {},
            timeout=30,
        )
    except httpx.HTTPError as e:
        raise WhatsAppApiError(f"{action}失败：网络错误（{e.__class__.__name__}）") from e
    return _raise_for_status(resp, token, action)


# ---- Sending ----

def send_text(phone_number_id: str, token: str, to_wa_id: str, body: str) -> str:
    """Send a free-form text message inside the 24h window.

    Returns the Meta message id (wamid.…). Raises WhatsAppApiError.
    """
    body = (body or "").strip()
    if not body:
        raise WhatsAppApiError("消息内容不能为空")
    if len(body) > MAX_TEXT_CHARS:
        raise WhatsAppApiError(f"消息太长（最多 {MAX_TEXT_CHARS} 字符）")
    data = _post(
        f"{phone_number_id}/messages",
        token,
        {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_wa_id,
            "type": "text",
            "text": {"preview_url": False, "body": body},
        },
        action="发送 WhatsApp 消息",
    )
    messages = data.get("messages") or []
    if not messages or not messages[0].get("id"):
        raise WhatsAppApiError("发送 WhatsApp 消息失败：Meta 没有返回消息 ID")
    return str(messages[0]["id"])


def send_template(
    phone_number_id: str,
    token: str,
    to_wa_id: str,
    template_name: str,
    language: str,
    params: list[str],
) -> str:
    """Send an approved template message. `params` fills {{1}}, {{2}}…
    in order. Returns the Meta message id (wamid.…)."""
    components = []
    clean = [str(p) for p in (params or []) if str(p) != ""]
    if clean:
        components.append(
            {
                "type": "body",
                "parameters": [{"type": "text", "text": p} for p in clean],
            }
        )
    data = _post(
        f"{phone_number_id}/messages",
        token,
        {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_wa_id,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language or "en_US"},
                **({"components": components} if components else {}),
            },
        },
        action="发送 WhatsApp 模板消息",
    )
    messages = data.get("messages") or []
    if not messages or not messages[0].get("id"):
        raise WhatsAppApiError("发送 WhatsApp 模板消息失败：Meta 没有返回消息 ID")
    return str(messages[0]["id"])


# ---- Phone number ----

PHONE_NUMBER_FIELDS = (
    "verified_name,name_status,new_display_name,new_name_status,"
    "code_verification_status,display_phone_number,quality_rating,status"
)


def get_phone_number(phone_number_id: str, token: str) -> dict:
    """Read the number's live fields (display name, review status…)."""
    return _get(
        phone_number_id,
        token,
        params={"fields": PHONE_NUMBER_FIELDS},
        action="读取号码信息",
    )


def submit_display_name(phone_number_id: str, token: str, new_name: str) -> dict:
    """Submit a new display name for review. Meta's endpoint is
    POST /{phone-number-id}?new_display_name=<name> (empty body).
    Returns Meta's response."""
    new_name = (new_name or "").strip()
    if not new_name:
        raise WhatsAppApiError("显示名称不能为空")
    try:
        resp = httpx.post(
            f"{_base()}/{phone_number_id}",
            headers=_headers(token),
            params={"new_display_name": new_name},
            timeout=30,
        )
    except httpx.HTTPError as e:
        raise WhatsAppApiError(f"提交显示名称失败：网络错误（{e.__class__.__name__}）") from e
    return _raise_for_status(resp, token, "提交显示名称")


def register_phone_number(phone_number_id: str, token: str, pin: str) -> dict:
    """(Re-)register the number after a display-name approval.

    The PIN is used for this one call only and is never stored.
    """
    pin = (pin or "").strip()
    if not pin.isdigit() or len(pin) != 6:
        raise WhatsAppApiError("注册 PIN 必须是 6 位数字")
    return _post(
        f"{phone_number_id}/register",
        token,
        {"messaging_product": "whatsapp", "pin": pin},
        action="注册号码",
    )


# ---- Templates ----

def list_templates(waba_id: str, token: str, limit: int = 100) -> list[dict]:
    """List the WABA's message templates (newest first)."""
    data = _get(
        f"{waba_id}/message_templates",
        token,
        params={
            "limit": max(1, min(limit, 250)),
            "fields": "id,name,language,category,status,components,quality_score",
        },
        action="同步模板列表",
    )
    return data.get("data") or []


def create_template(
    waba_id: str,
    token: str,
    name: str,
    language: str,
    category: str,
    body_text: str,
) -> dict:
    """Create a template (goes to PENDING review). Returns Meta's
    response: {id, status, category}."""
    name = (name or "").strip().lower()
    if not name.replace("_", "").replace("-", "").isalnum():
        raise WhatsAppApiError("模板名称只能用小写字母、数字和下划线")
    if category not in ("MARKETING", "UTILITY", "AUTHENTICATION"):
        raise WhatsAppApiError("模板分类必须是 MARKETING、UTILITY 或 AUTHENTICATION")
    if not (body_text or "").strip():
        raise WhatsAppApiError("模板正文不能为空")
    return _post(
        f"{waba_id}/message_templates",
        token,
        {
            "name": name,
            "language": language or "en_US",
            "category": category,
            "components": [
                {"type": "BODY", "text": body_text.strip()},
            ],
        },
        action="创建模板",
    )


def get_template(template_id: str, token: str) -> dict:
    """Read one template's current status."""
    return _get(
        template_id,
        token,
        params={"fields": "id,name,language,category,status,components,quality_score"},
        action="读取模板状态",
    )


# ---- Media ----

def download_media_bytes(media_id: str, token: str) -> tuple[bytes, str]:
    """Download a media file Meta sent us: first GET the temporary
    download URL, then fetch the bytes. Returns (bytes, mime_type).
    The URL is only valid ~5 minutes, so fetch immediately."""
    info = _get(media_id, token, action="读取媒体信息")
    url = info.get("url") or ""
    if not url:
        raise WhatsAppApiError("读取媒体信息失败：Meta 没有返回下载地址")
    mime = info.get("mime_type") or ""
    try:
        with httpx.stream(
            "GET", url, headers={"Authorization": f"Bearer {token}"},
            timeout=60, follow_redirects=True,
        ) as resp:
            resp.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_bytes(65536):
                total += len(chunk)
                if total > MAX_MEDIA_BYTES:
                    raise WhatsAppApiError(
                        f"媒体文件超过 {MAX_MEDIA_BYTES // (1024 * 1024)}MB 上限，跳过下载"
                    )
                chunks.append(chunk)
            return b"".join(chunks), mime
    except httpx.HTTPError as e:
        raise WhatsAppApiError(f"下载媒体失败：网络错误（{e.__class__.__name__}）") from e


def upload_media(phone_number_id: str, token: str, data: bytes,
                 mime: str, filename: str = "image.jpg") -> str:
    """Upload media to Meta, returns media id. Image messages on
    Cloud API accept JPEG/PNG (<=5MB per Meta; caller enforces)."""
    if not data:
        raise WhatsAppApiError("图片内容为空")
    if len(data) > MAX_MEDIA_BYTES:
        raise WhatsAppApiError("图片超过 10MB 上限")
    try:
        resp = httpx.post(
            f"{_base()}/{phone_number_id}/media",
            headers={"Authorization": f"Bearer {token}"},
            data={"messaging_product": "whatsapp", "type": mime},
            files={"file": (filename, data, mime)},
            timeout=60,
        )
    except httpx.HTTPError as e:
        raise WhatsAppApiError(
            f"上传图片失败：网络错误（{e.__class__.__name__}）") from e
    out = _raise_for_status(resp, token, "上传图片")
    media_id = out.get("id")
    if not media_id:
        raise WhatsAppApiError("上传图片失败：Meta 没有返回媒体 ID")
    return str(media_id)


def send_image(phone_number_id: str, token: str, to_wa_id: str,
               media_id: str, caption: str = "") -> str:
    """Send an image message by uploaded media id (24h window)."""
    image = {"id": media_id}
    caption = (caption or "").strip()
    if caption:
        image["caption"] = caption[:1024]
    data = _post(
        f"{phone_number_id}/messages", token,
        {"messaging_product": "whatsapp",
         "recipient_type": "individual", "to": to_wa_id,
         "type": "image", "image": image},
        action="发送 WhatsApp 图片",
    )
    messages = data.get("messages") or []
    if not messages or not messages[0].get("id"):
        raise WhatsAppApiError("发送 WhatsApp 图片失败：Meta 没有返回消息 ID")
    return str(messages[0]["id"])
