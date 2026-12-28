"""HTTP client for the Baileys QR gateway (gateway/whatsapp-qr).

Configured purely by env, read on every call so deployment changes
need no code change:

- WHATSAPP_QR_GATEWAY_URL    e.g. http://whatsapp-qr-gateway:8791
  (compose-internal only, never a public port)
- WHATSAPP_QR_GATEWAY_SECRET shared secret, sent as
  X-Gateway-Secret; the gateway posts inbound events back to
  /api/whatsapp-qr/events with the same header.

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


def _call(method: str, path: str, payload: dict | None = None):
    """Returns (ok, data). data is the gateway JSON on success, an
    error string otherwise. Never raises."""
    if not is_configured():
        return False, "网关未部署（未配置 WHATSAPP_QR_GATEWAY_URL / SECRET）"
    try:
        # trust_env=False: the gateway is a compose-internal
        # service and must never go through an HTTP proxy from
        # the environment.
        with httpx.Client(trust_env=False, timeout=_TIMEOUT) as client:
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


def fetch_status() -> dict:
    """Gateway status for the page. Always returns a dict with
    `configured` and `state`; state is 'unconfigured' when the
    gateway env is missing and 'unreachable' when it does not
    answer — the page renders both honestly instead of erroring."""
    if not is_configured():
        return {
            "configured": False,
            "state": "unconfigured",
            "qr_png_data_url": None,
            "me_phone": None,
            "me_name": None,
            "error": "",
        }
    ok, data = _call("GET", "/status")
    if not ok:
        return {
            "configured": True,
            "state": "unreachable",
            "qr_png_data_url": None,
            "me_phone": None,
            "me_name": None,
            "error": str(data),
        }
    return {
        "configured": True,
        "state": data.get("state") or "disconnected",
        "qr_png_data_url": data.get("qr_png_data_url"),
        "me_phone": data.get("me_phone"),
        "me_name": data.get("me_name"),
        "error": "",
    }


def connect():
    """Start QR login on the gateway. Returns (ok, data_or_error)."""
    return _call("POST", "/connect", {})


def logout():
    """Disconnect + wipe gateway auth. Returns (ok, data_or_error)."""
    return _call("POST", "/logout", {})


def send_text(to: str, text: str):
    """Single text message. Returns (ok, data_or_error); data
    carries provider_id on success. No broadcast exists."""
    return _call("POST", "/send", {"to": to, "text": text})
