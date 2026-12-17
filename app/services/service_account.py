"""Google service-account auth for GA4 / Search Console (permanent).

User OAuth refresh tokens die: the CRM's OAuth consent screen runs
in Testing status, so Google expires refresh tokens after 7 days
(invalid_grant, seen 2026-12-17). A service account has no user
token to expire — the CRM signs a short JWT with its RSA key and
exchanges it for an access token (RFC 7523 JWT bearer flow).

The keypair is generated server-side; the private key is stored
Fernet-encrypted in app_settings (``service_account_private_key``)
and never leaves the server. Only the public certificate is
uploaded to Google Cloud. Access is granted at the resource level
(GA4 property Viewer, Search Console user), not via project roles.
"""

from __future__ import annotations

import base64
import json
import time

import httpx
from sqlalchemy.orm import Session

TOKEN_URL = "https://oauth2.googleapis.com/token"
GRANT_TYPE = "urn:ietf:params:oauth:grant-type:jwt-bearer"

GA4_SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
GSC_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"

_cache: dict[str, tuple[str, float]] = {}


class ServiceAccountError(Exception):
    pass


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def get_config(db: Session) -> dict:
    """{email, key_id, private_key_pem} or {} when not configured."""
    from app.services import app_settings
    from app.services.crypto import decrypt_str

    email = (app_settings.get_setting(db, "service_account_email") or "").strip()
    key_id = (app_settings.get_setting(db, "service_account_key_id") or "").strip()
    enc = app_settings.get_setting(db, "service_account_private_key") or ""
    if not email or not key_id or not enc:
        return {}
    try:
        pem = decrypt_str(enc)
    except Exception:
        return {}
    if not pem:
        return {}
    return {"email": email, "key_id": key_id, "private_key_pem": pem}


def is_configured(db: Session) -> bool:
    return bool(get_config(db))


def _sign_jwt(config: dict, scopes: list[str], now: int | None = None) -> str:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    now = int(time.time()) if now is None else now
    header = {"alg": "RS256", "typ": "JWT", "kid": config["key_id"]}
    claims = {
        "iss": config["email"],
        "scope": " ".join(scopes),
        "aud": TOKEN_URL,
        "iat": now,
        "exp": now + 3600,
    }
    signing_input = (
        _b64url(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + _b64url(json.dumps(claims, separators=(",", ":")).encode())
    )
    key = serialization.load_pem_private_key(
        config["private_key_pem"].encode(), password=None
    )
    signature = key.sign(
        signing_input.encode(), padding.PKCS1v15(), hashes.SHA256()
    )
    return signing_input + "." + _b64url(signature)


def get_access_token(db: Session, scopes: list[str]) -> str:
    """Access token for the given scopes, cached until near expiry."""
    config = get_config(db)
    if not config:
        raise ServiceAccountError("服务账号未配置")
    cache_key = " ".join(sorted(scopes))
    cached = _cache.get(cache_key)
    if cached and cached[1] > time.time() + 300:
        return cached[0]
    assertion = _sign_jwt(config, scopes)
    resp = httpx.post(
        TOKEN_URL,
        data={"grant_type": GRANT_TYPE, "assertion": assertion},
        timeout=30,
    )
    if resp.status_code != 200:
        raise ServiceAccountError(
            f"服务账号 token 交换失败：{resp.text[:300]}"
        )
    data = resp.json()
    token = data.get("access_token") or ""
    if not token:
        raise ServiceAccountError("服务账号 token 交换失败：响应无 access_token")
    _cache[cache_key] = (token, time.time() + int(data.get("expires_in", 3600)))
    return token
