"""GA4 credentials + cached report fetching (port of the WagNest admin
panel's app/ga4_sync.py).

One connected Google account (refresh token, Fernet-encrypted in the
visitor_accounts table). Reports are cached in visitor_cache for 6
hours; the page never fails because GA4 is unreachable — callers catch
GA4ApiError and fall back to the cached copy (or to the unconnected
state).
"""

import json
from datetime import datetime

from sqlalchemy.orm import Session

from app.config import settings
from app.models import VisitorAccount, VisitorCache
from app.services import ga4 as ga4_api
from app.services.crypto import decrypt_str, encrypt_str

CACHE_TTL_SECONDS = 6 * 3600
PROVIDER = "ga4"


def get_credentials(db: Session) -> dict:
    acct = db.get(VisitorAccount, PROVIDER)
    if not acct or not acct.refresh_token_encrypted:
        return {}
    token = decrypt_str(acct.refresh_token_encrypted)
    if not token:
        return {}
    return {
        "refresh_token": token,
        "email": acct.email or "",
        "property_id": acct.resource or "",
    }


def save_credentials(db: Session, email: str, refresh_token: str, property_id: str) -> None:
    acct = db.get(VisitorAccount, PROVIDER)
    if acct is None:
        acct = VisitorAccount(provider=PROVIDER)
        db.add(acct)
    acct.email = email
    acct.refresh_token_encrypted = encrypt_str(refresh_token)
    acct.resource = property_id
    acct.connected_at = datetime.utcnow()
    db.commit()


def clear_credentials(db: Session) -> None:
    acct = db.get(VisitorAccount, PROVIDER)
    if acct is not None:
        db.delete(acct)
    db.query(VisitorCache).filter(VisitorCache.key.like("ga4_report_%")).delete(
        synchronize_session=False
    )
    db.commit()


def is_connected(db: Session) -> bool:
    from app.services import service_account

    return service_account.is_configured(db) or bool(
        get_credentials(db).get("refresh_token")
    )


def _access_token(db: Session) -> str:
    from app.services import service_account

    # Service account first: its key never expires, unlike the
    # user OAuth refresh token (7-day expiry in Testing status).
    if service_account.is_configured(db):
        try:
            return service_account.get_access_token(db, [service_account.GA4_SCOPE])
        except service_account.ServiceAccountError as e:
            raise ga4_api.GA4ApiError(str(e)) from e
    creds = get_credentials(db)
    if not creds.get("refresh_token"):
        raise ga4_api.GA4ApiError("GA4 账号没有 refresh token，请重新连接账号")
    refreshed = ga4_api.refresh_access_token(creds["refresh_token"])
    return refreshed["access_token"]


def _cache_age_seconds(row: VisitorCache | None) -> float:
    try:
        fetched = row.fetched_at
        if fetched is None:
            return float("inf")
        return (datetime.utcnow() - fetched).total_seconds()
    except (AttributeError, TypeError):
        return float("inf")


def get_cached_report(db: Session, days: int) -> dict | None:
    row = db.get(VisitorCache, f"ga4_report_{days}d")
    if not row or not row.data_json:
        return None
    try:
        return json.loads(row.data_json)
    except ValueError:
        return None


def get_report(db: Session, days: int, force: bool = False) -> dict:
    """Cached report if fresh (6h TTL), else fetch from the Data API.
    Raises GA4ApiError on failure."""
    key = f"ga4_report_{days}d"
    if not force:
        row = db.get(VisitorCache, key)
        if row and row.data_json and _cache_age_seconds(row) < CACHE_TTL_SECONDS:
            try:
                return json.loads(row.data_json)
            except ValueError:
                pass
    property_id = settings.ga4_property_id
    if not property_id:
        raise ga4_api.GA4ApiError(
            "服务器还没配置 GA4_PROPERTY_ID（GA4 数字资产 ID，不是 G- 开头的衡量 ID）"
        )
    access = _access_token(db)
    data = ga4_api.fetch_all(access, property_id, days)
    data["fetched_at"] = datetime.utcnow().isoformat()
    row = db.get(VisitorCache, key)
    if row is None:
        row = VisitorCache(key=key)
        db.add(row)
    row.data_json = json.dumps(data, ensure_ascii=False)
    row.fetched_at = datetime.utcnow()
    db.commit()
    return data
