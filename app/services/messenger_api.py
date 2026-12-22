"""Facebook Messenger Platform client — Graph API via httpx.

Mirrors app/services/whatsapp_api.py: callers pass the Page's
decrypted token; nothing here stores tokens, and Meta error bodies
are scrubbed of the token before they are raised or logged.

Sending uses messaging_type RESPONSE only (a reply inside the 24h
standard messaging window). No message tags, no proactive sends —
the window check lives in messenger_sync.send_text_message.
"""

import httpx

from app.config import settings

MAX_TEXT_CHARS = 2000


class MessengerApiError(Exception):
    """Meta returned an error, or the call failed. `status` is the
    HTTP status when known; `meta_code` is Meta's error code."""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        meta_code: int | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.meta_code = meta_code


def _base() -> str:
    # Same Graph host/version settings as WhatsApp (one Meta app).
    return (
        f"{settings.whatsapp_graph_base.rstrip('/')}"
        f"/{settings.whatsapp_api_version}"
    )


def _headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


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
    raise MessengerApiError(
        f"{action}失败：{_scrub(message, token)[:300]}",
        resp.status_code,
        code,
    )


def _post(
    path: str, token: str, payload: dict | None = None, action: str = "调用 Meta 接口"
) -> dict:
    try:
        resp = httpx.post(
            f"{_base()}/{path.lstrip('/')}",
            headers=_headers(token),
            json=payload or {},
            timeout=30,
        )
    except httpx.HTTPError as e:
        raise MessengerApiError(
            f"{action}失败：网络错误（{e.__class__.__name__}）"
        ) from e
    return _raise_for_status(resp, token, action)


def _get(
    path: str, token: str, params: dict | None = None, action: str = "调用 Meta 接口"
) -> dict:
    try:
        resp = httpx.get(
            f"{_base()}/{path.lstrip('/')}",
            headers=_headers(token),
            params=params or {},
            timeout=30,
        )
    except httpx.HTTPError as e:
        raise MessengerApiError(
            f"{action}失败：网络错误（{e.__class__.__name__}）"
        ) from e
    return _raise_for_status(resp, token, action)


def send_text(token: str, psid: str, body: str) -> str:
    """Send a free-form text reply inside the 24h window.

    POST /me/messages with the Page token (the token itself scopes
    the call to the Page). Returns the Meta message id (mid.…).
    Raises MessengerApiError.
    """
    body = (body or "").strip()
    if not body:
        raise MessengerApiError("消息内容不能为空")
    if len(body) > MAX_TEXT_CHARS:
        raise MessengerApiError(f"消息太长（最多 {MAX_TEXT_CHARS} 字符）")
    data = _post(
        "me/messages",
        token,
        {
            "recipient": {"id": psid},
            "messaging_type": "RESPONSE",
            "message": {"text": body},
        },
        action="发送 Messenger 消息",
    )
    return str(data.get("message_id") or "")


def get_page_info(page_id: str, token: str) -> dict:
    """Connection test: fetch the Page's id + name with its token.

    Owner-triggered only (accounts page button) — never called on
    page load or from the webhook path.
    """
    return _get(
        page_id,
        token,
        params={"fields": "id,name"},
        action="测试 Messenger 主页连接",
    )
