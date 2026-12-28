"""HTTP client for the Baileys QR gateway (gateway/whatsapp-qr).

One gateway process holds one session PER small-number account
(multi-session, auth dir per account). Every call carries the
account_id so sessions never cross.

Configured purely by env, read on every call:

- WHATSAPP_QR_GATEWAY_URL    e.g. http://whatsapp-qr-gateway:8791
  (compose-internal only, never a public port)
- WHATSAPP_QR_GATEWAY_SECRET shared secret, sent as
  X-Gateway-Secret; the gateway posts inbound events back to
  /api/whatsapp-qr/events with the same header and account_id.

Unconfigured or unreachable gateway is an honest, non-error state:
the page shows 「网关未部署」 and nothing raises. This client never
touches the official Cloud API channel.
"""

import os

import httpx

_TIMEOUT = 8.0


def gateway_url() -> str:
    return (os.environ.get("WHATSAPP_QR_GATEWAY_URL") or "").strip().rstrip("/")


def gateway_secret() -> str:
    return (os.environ.get("WHATSAPP_QR_GATEWAY_SECRET") or "").strip()


def is_configured() -> bool:
    return bool(gateway_url() and gateway_secret())


def _call(method: str, path: str, payload: dict | None = None,
          timeout: float = _TIMEOUT):
    if not is_configured():
        return False, "网关未部署（未配置 WHATSAPP_QR_GATEWAY_URL / SECRET）"
    try:
        with httpx.Client(trust_env=False, timeout=timeout) as client:
            resp = client.request(
                method,
                gateway_url() + path,
                json=payload,
                headers={"X-Gateway-Secret": gateway_secret()},
            )
    except httpx.HTTPError as exc:
        return False, f"网关不可达：{exc.__class__.__name__}"
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400:
        return False, str(data.get("error") or f"网关返回 {resp.status_code}")
    return True, data


def _status_dict(state, data=None, error=""):
    data = data or {}
    return {
        "configured": state != "unconfigured",
        "state": state,
        "qr_png_data_url": data.get("qr_png_data_url"),
        "me_phone": data.get("me_phone"),
        "me_name": data.get("me_name"),
        "disconnect_code": data.get("disconnect_code"),
        "error": error,
    }


def fetch_status(account_id=None) -> dict:
    """One account's gateway status. Always returns a dict with
    `configured` and `state`."""
    if not is_configured():
        return _status_dict("unconfigured")
    path = "/status"
    if account_id:
        path += f"?account_id={int(account_id)}"
    ok, data = _call("GET", path)
    if not ok:
        return _status_dict("unreachable", error=str(data))
    return _status_dict(data.get("state") or "disconnected", data)


def fetch_statuses() -> dict:
    """All sessions: {configured, error, sessions: {account_id:
    status_dict}}. One HTTP call for the account list page."""
    if not is_configured():
        return {"configured": False, "error": "", "sessions": {}}
    ok, data = _call("GET", "/statuses")
    if not ok:
        return {"configured": True, "error": str(data), "sessions": {}}
    sessions = {}
    for key, value in (data.get("sessions") or {}).items():
        if isinstance(value, dict):
            sessions[str(key)] = _status_dict(
                value.get("state") or "disconnected", value
            )
    return {"configured": True, "error": "", "sessions": sessions}


def connect(account_id=None):
    return _call("POST", "/connect", {"account_id": account_id})


def logout(account_id=None):
    """Disconnect + wipe that account's gateway auth."""
    return _call("POST", "/logout", {"account_id": account_id})


def check_number(to: str, account_id=None):
    """Is `to` registered on WhatsApp? Baileys onWhatsApp via
    the gateway. Returns (state, detail): state is "valid",
    "invalid" or "unknown" (gateway/session unavailable — the
    caller must not treat unknown as invalid)."""
    ok, data = _call(
        "POST", "/check", {"to": to, "account_id": account_id},
    )
    if not ok:
        return "unknown", str(data)
    if isinstance(data, dict) and data.get("exists") is True:
        return "valid", ""
    if isinstance(data, dict) and data.get("exists") is False:
        return "invalid", ""
    return "unknown", "网关未返回校验结果"


def send_text(to: str, text: str, account_id=None):
    """Single text message from one account. No broadcast exists."""
    return _call(
        "POST", "/send",
        {"to": to, "text": text, "account_id": account_id},
    )


def send_image(to: str, image_base64: str, mime: str, caption: str = "",
               account_id=None):
    """Single image (base64) from one account, optional caption.
    Baileys native image message; no broadcast exists."""
    return _call(
        "POST", "/send-image",
        {"to": to, "image_base64": image_base64, "mime": mime,
         "caption": caption, "account_id": account_id},
        timeout=30.0,
    )
