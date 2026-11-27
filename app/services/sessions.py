"""Signed session cookies.

The cookie value is "<user id>.<hmac>" where the HMAC is keyed by
SECRET_KEY. No server-side session store is needed; the signature is
verified on every request. Cookies are httponly, same-site=lax, and last
30 days.
"""

import hashlib
import hmac

from app.config import settings

COOKIE_NAME = "gnker_session"
MAX_AGE = 30 * 24 * 3600  # 30 days


def _signature(user_id: int) -> str:
    return hmac.new(
        settings.secret_key.encode("utf-8"),
        str(user_id).encode("ascii"),
        hashlib.sha256,
    ).hexdigest()


def make_session_cookie(user_id: int) -> str:
    return f"{user_id}.{_signature(user_id)}"


def parse_session_cookie(value: str | None) -> int | None:
    """Return the user id when the cookie is well-formed and signed."""
    if not value:
        return None
    try:
        raw_id, sig = value.split(".", 1)
        user_id = int(raw_id)
    except (ValueError, AttributeError):
        return None
    if not hmac.compare_digest(sig, _signature(user_id)):
        return None
    return user_id
