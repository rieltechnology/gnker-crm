"""Signed session cookies with a server-enforced expiry.

The cookie value is "<user id>.<issued-at unix ts>.<hmac>" where the
HMAC is keyed by SECRET_KEY over "<user id>.<issued-at>". The server
rejects cookies older than MAX_AGE (30 days) regardless of the
browser-side max-age, so a copied cookie cannot live forever.

NOTE (2026-12-23 audit fix): the previous format was "<user id>.<hmac>"
with no issued-at. Old-format cookies are deliberately NOT accepted —
everyone must log in once after this deploy. Accepting them would
keep the no-expiry hole open for already-issued cookies.
"""

import hashlib
import hmac
import time

from app.config import settings

COOKIE_NAME = "gnker_session"
MAX_AGE = 30 * 24 * 3600  # 30 days
_CLOCK_SKEW = 300  # tolerate small clock skew on fresh cookies


def _signature(payload: str) -> str:
    return hmac.new(
        settings.secret_key.encode("utf-8"),
        payload.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()


def make_session_cookie(user_id: int, issued_at: int | None = None) -> str:
    iat = int(time.time()) if issued_at is None else int(issued_at)
    payload = f"{user_id}.{iat}"
    return f"{payload}.{_signature(payload)}"


def parse_session_cookie(value: str | None, now: int | None = None) -> int | None:
    """User id when the cookie is well-formed, signed and unexpired."""
    if not value:
        return None
    parts = value.split(".")
    if len(parts) != 3:  # old "<id>.<hmac>" cookies: expired, re-login
        return None
    raw_id, raw_iat, sig = parts
    try:
        user_id = int(raw_id)
        iat = int(raw_iat)
    except ValueError:
        return None
    if not hmac.compare_digest(sig, _signature(f"{user_id}.{iat}")):
        return None
    current = int(time.time()) if now is None else int(now)
    if iat > current + _CLOCK_SKEW:
        return None
    if current - iat > MAX_AGE:
        return None
    return user_id
