"""GA4 Data API client (OAuth 2.0 + Analytics Data API v1beta, via httpx).

Port of the WagNest admin panel's app/ga4.py: no tokens are stored
here — callers pass a valid access token and save refreshed tokens
back themselves. Only plain HTTPS calls, no Google SDK dependency.
"""

import time
import urllib.parse

import httpx

from app.config import settings

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
API_BASE = "https://analyticsdata.googleapis.com/v1beta"
# openid + email are REQUIRED alongside the data scope: tokeninfo only
# returns the account email when the token carries the email scope. Without
# them the callback's account check sees an empty email and rejects every
# authorization (bug found by a real browser test on the WagNest panel,
# 2026-11-28).
SCOPE = "https://www.googleapis.com/auth/analytics.readonly openid email"


class GA4ApiError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def build_auth_url(state: str) -> str:
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.ga4_redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return AUTH_URL + "?" + urllib.parse.urlencode(params)


def exchange_code(code: str) -> dict:
    """Trade an authorization code for access + refresh tokens."""
    resp = httpx.post(
        TOKEN_URL,
        data={
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": settings.ga4_redirect_uri,
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise GA4ApiError(f"token exchange failed: {resp.text[:300]}", resp.status_code)
    data = resp.json()
    return {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token", ""),
        "expires_at": int(time.time()) + int(data.get("expires_in", 3600)),
    }


def refresh_access_token(refresh_token: str) -> dict:
    resp = httpx.post(
        TOKEN_URL,
        data={
            "client_id": settings.google_client_id,
            "client_secret": settings.google_client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise GA4ApiError(f"token refresh failed: {resp.text[:300]}", resp.status_code)
    data = resp.json()
    return {
        "access_token": data["access_token"],
        "expires_at": int(time.time()) + int(data.get("expires_in", 3600)),
    }


def get_token_email(access_token: str) -> str:
    """Email of the Google account that owns this access token. tokeninfo
    only includes the email when the token carries the email scope (the
    auth URL requests openid + email for exactly this reason). If tokeninfo
    still comes back without one, fall back to the OpenID userinfo endpoint.
    Raises GA4ApiError if neither source can confirm the account."""
    resp = httpx.get(TOKENINFO_URL, params={"access_token": access_token}, timeout=30)
    if resp.status_code == 200:
        email = (resp.json().get("email") or "").strip().lower()
        if email:
            return email
    resp = httpx.get(
        USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
    )
    if resp.status_code != 200:
        raise GA4ApiError(
            f"email lookup failed (userinfo {resp.status_code}): {resp.text[:300]}",
            resp.status_code)
    return (resp.json().get("email") or "").strip().lower()


def _run_report(access_token: str, property_id: str, body: dict) -> dict:
    resp = httpx.post(
        f"{API_BASE}/properties/{property_id}:runReport",
        headers={"Authorization": f"Bearer {access_token}"},
        json=body,
        timeout=60,
    )
    if resp.status_code >= 400:
        raise GA4ApiError(
            f"GA4 report failed ({resp.status_code}): {resp.text[:300]}", resp.status_code)
    return resp.json()


def _date_range(days: int) -> dict:
    return {"startDate": f"{days}daysAgo", "endDate": "today"}


def _rows(data: dict) -> list[dict]:
    """Flatten a runReport response into [{dim..., metric...}] rows."""
    out = []
    dims = [d.get("name", "") for d in data.get("dimensionHeaders", [])]
    mets = [m.get("name", "") for m in data.get("metricHeaders", [])]
    for row in data.get("rows", []):
        item = {}
        for i, dv in enumerate(row.get("dimensionValues", [])):
            if i < len(dims):
                item[dims[i]] = dv.get("value", "")
        for i, mv in enumerate(row.get("metricValues", [])):
            if i < len(mets):
                try:
                    item[mets[i]] = int(float(mv.get("value", "0")))
                except ValueError:
                    item[mets[i]] = 0
        out.append(item)
    return out


def _totals(data: dict) -> dict:
    totals = {}
    mets = [m.get("name", "") for m in data.get("metricHeaders", [])]
    tot_rows = data.get("totals", [])
    if tot_rows:
        for i, mv in enumerate(tot_rows[0].get("metricValues", [])):
            if i < len(mets):
                try:
                    totals[mets[i]] = int(float(mv.get("value", "0")))
                except ValueError:
                    totals[mets[i]] = 0
    return totals


def fetch_all(access_token: str, property_id: str, days: int) -> dict:
    """The four queries the visitors page needs. Returns a plain dict
    ready to be cached as JSON (dates normalized to YYYY-MM-DD)."""
    daily = _run_report(access_token, property_id, {
        "dimensions": [{"name": "date"}],
        "metrics": [{"name": "sessions"}, {"name": "totalUsers"},
                    {"name": "screenPageViews"}],
        "dateRanges": [_date_range(days)],
        "orderBys": [{"dimension": {"dimensionName": "date"}}],
    })
    sources = _run_report(access_token, property_id, {
        "dimensions": [{"name": "sessionSource"}, {"name": "sessionMedium"}],
        "metrics": [{"name": "sessions"}],
        "dateRanges": [_date_range(days)],
        "limit": 10,
        "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}],
    })
    countries = _run_report(access_token, property_id, {
        "dimensions": [{"name": "country"}],
        "metrics": [{"name": "sessions"}],
        "dateRanges": [_date_range(days)],
        "limit": 10,
        "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}],
    })
    landing = _run_report(access_token, property_id, {
        "dimensions": [{"name": "landingPage"}],
        "metrics": [{"name": "sessions"}],
        "dateRanges": [_date_range(days)],
        "limit": 10,
        "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}],
    })
    totals = _totals(daily)
    daily_rows = []
    for r in _rows(daily):
        raw = r.get("date", "")
        day = f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}" if len(raw) == 8 else raw
        daily_rows.append({
            "date": day,
            "sessions": r.get("sessions", 0),
            "totalUsers": r.get("totalUsers", 0),
            "screenPageViews": r.get("screenPageViews", 0),
        })
    return {
        "days": days,
        "totals": {
            "sessions": totals.get("sessions", 0),
            "totalUsers": totals.get("totalUsers", 0),
            "screenPageViews": totals.get("screenPageViews", 0),
        },
        "daily": daily_rows,
        "sources": [
            {"source": r.get("sessionSource", ""),
             "medium": r.get("sessionMedium", ""),
             "sessions": r.get("sessions", 0)}
            for r in _rows(sources)
        ],
        "countries": [
            {"country": r.get("country", ""),
             "sessions": r.get("sessions", 0)}
            for r in _rows(countries)
        ],
        "landing": [
            {"page": r.get("landingPage", ""),
             "sessions": r.get("sessions", 0)}
            for r in _rows(landing)
        ],
    }
