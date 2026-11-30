"""Search Console API client (OAuth 2.0 + searchAnalytics, via httpx).

Port of the WagNest admin panel's app/gsc.py: no tokens are stored
here — callers pass a valid access token and save refreshed tokens
back themselves. Only plain HTTPS calls, no Google SDK dependency.

The property is the URL-prefix property https://www.gnker.com/ (the
trailing slash is part of the property name and must be URL-encoded in
the endpoint path). Data lags ~2 days behind real time; requesting
through yesterday with dataState "all" returns the freshest available
rows, including not-yet-finalized data.
"""

import time
import urllib.parse
from datetime import date, timedelta

import httpx

from app.config import settings

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
API_BASE = "https://searchconsole.googleapis.com/webmasters/v3"
# openid + email are REQUIRED alongside the data scope: tokeninfo only
# returns the account email when the token carries the email scope. Without
# them the callback's account check sees an empty email and rejects every
# authorization (bug found by a real browser test on the WagNest panel,
# 2026-11-28).
SCOPE = "https://www.googleapis.com/auth/webmasters.readonly openid email"
DAYS = 28

# Search Console returns 3-letter ISO country codes (unlike the 2-letter
# codes in the Nginx log). Map the common ones to Chinese names.
COUNTRY_NAMES_3 = {
    "USA": "美国", "GBR": "英国", "DEU": "德国", "FRA": "法国", "ITA": "意大利",
    "ESP": "西班牙", "CAN": "加拿大", "AUS": "澳大利亚", "JPN": "日本",
    "KOR": "韩国", "IND": "印度", "BRA": "巴西", "MEX": "墨西哥",
    "NLD": "荷兰", "SWE": "瑞典", "NOR": "挪威", "DNK": "丹麦",
    "FIN": "芬兰", "IRL": "爱尔兰", "SGP": "新加坡", "MYS": "马来西亚",
    "THA": "泰国", "VNM": "越南", "IDN": "印度尼西亚", "PHL": "菲律宾",
    "NZL": "新西兰", "CHE": "瑞士", "AUT": "奥地利", "BEL": "比利时",
    "POL": "波兰", "CZE": "捷克", "HKG": "香港", "TWN": "台湾",
    "CHN": "中国", "RUS": "俄罗斯", "TUR": "土耳其", "ARE": "阿联酋",
    "SAU": "沙特阿拉伯", "ISR": "以色列", "ZAF": "南非", "ARG": "阿根廷",
    "CHL": "智利", "COL": "哥伦比亚", "PER": "秘鲁", "EGY": "埃及",
    "NGA": "尼日利亚", "KEN": "肯尼亚", "UKR": "乌克兰", "ROU": "罗马尼亚",
    "GRC": "希腊", "PRT": "葡萄牙", "HUN": "匈牙利", "HRV": "克罗地亚",
}

DEVICE_NAMES = {"DESKTOP": "桌面", "MOBILE": "手机", "TABLET": "平板"}


class GSCApiError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def build_auth_url(state: str) -> str:
    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": settings.gsc_redirect_uri,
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
            "redirect_uri": settings.gsc_redirect_uri,
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise GSCApiError(f"token exchange failed: {resp.text[:300]}", resp.status_code)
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
        raise GSCApiError(f"token refresh failed: {resp.text[:300]}", resp.status_code)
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
    Raises GSCApiError if neither source can confirm the account."""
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
        raise GSCApiError(
            f"email lookup failed (userinfo {resp.status_code}): {resp.text[:300]}",
            resp.status_code)
    return (resp.json().get("email") or "").strip().lower()


def _search_analytics(access_token: str, site_url: str, dimensions: list[str],
                      start_date: str, end_date: str, row_limit: int) -> dict:
    encoded_site = urllib.parse.quote(site_url, safe="")
    resp = httpx.post(
        f"{API_BASE}/sites/{encoded_site}/searchAnalytics/query",
        headers={"Authorization": f"Bearer {access_token}"},
        json={
            "startDate": start_date,
            "endDate": end_date,
            "dimensions": dimensions,
            "rowLimit": row_limit,
            "dataState": "all",
        },
        timeout=60,
    )
    if resp.status_code >= 400:
        raise GSCApiError(
            f"Search Console 查询失败 ({resp.status_code}): {resp.text[:300]}",
            resp.status_code)
    return resp.json()


def _rows(data: dict) -> list[dict]:
    """Flatten a searchAnalytics response into [{key, clicks, impressions,
    ctr, position}] rows. Values come back as floats."""
    out = []
    for row in data.get("rows", []) or []:
        keys = row.get("keys", []) or []
        out.append({
            "key": keys[0] if keys else "",
            "clicks": int(round(float(row.get("clicks", 0)))),
            "impressions": int(round(float(row.get("impressions", 0)))),
            "ctr": float(row.get("ctr", 0)),
            "position": float(row.get("position", 0)),
        })
    return out


def fetch_all(access_token: str, site_url: str, days: int = DAYS) -> dict:
    """The five queries the visitors page needs, all over the last `days`
    days (default 28, Search Console's standard window). Returns a plain
    dict ready to be cached as JSON."""
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    start_s, end_s = start.isoformat(), end.isoformat()
    queries = _search_analytics(access_token, site_url, ["query"], start_s, end_s, 50)
    pages = _search_analytics(access_token, site_url, ["page"], start_s, end_s, 10)
    countries = _search_analytics(access_token, site_url, ["country"], start_s, end_s, 10)
    devices = _search_analytics(access_token, site_url, ["device"], start_s, end_s, 3)
    # Site totals come from a separate no-dimension query. Summing the
    # query-dimension rows undercounts: Search Console anonymises rare
    # queries, so the query table misses most of the site's impressions
    # and clicks (on gnker.com: 35 impressions in the query table vs 246
    # across devices). The totals row is the API's own site total.
    totals_rows = _rows(_search_analytics(access_token, site_url, [], start_s, end_s, 1))
    query_rows = _rows(queries)
    if totals_rows:
        total_clicks = totals_rows[0]["clicks"]
        total_impr = totals_rows[0]["impressions"]
        total_ctr = totals_rows[0]["ctr"]
        total_pos = totals_rows[0]["position"]
    else:
        # Empty site: no totals row — fall back to the query rows.
        total_clicks = sum(r["clicks"] for r in query_rows)
        total_impr = sum(r["impressions"] for r in query_rows)
        weighted_pos = sum(r["position"] * r["impressions"] for r in query_rows)
        total_ctr = (total_clicks / total_impr) if total_impr else 0
        total_pos = (weighted_pos / total_impr) if total_impr else 0
    return {
        "days": days,
        "start_date": start_s,
        "end_date": end_s,
        "totals": {
            "clicks": total_clicks,
            "impressions": total_impr,
            "ctr": total_ctr,
            "avg_position": total_pos,
        },
        "queries": [
            {"query": r["key"], "clicks": r["clicks"], "impressions": r["impressions"],
             "ctr": r["ctr"], "position": r["position"]}
            for r in query_rows
        ],
        "pages": [
            {"page": r["key"], "clicks": r["clicks"], "impressions": r["impressions"],
             "ctr": r["ctr"], "position": r["position"]}
            for r in _rows(pages)
        ],
        "countries": [
            {"country": r["key"],
             "country_name": COUNTRY_NAMES_3.get(r["key"], r["key"]),
             "clicks": r["clicks"], "impressions": r["impressions"]}
            for r in _rows(countries)
        ],
        "devices": [
            {"device": DEVICE_NAMES.get(r["key"], r["key"]),
             "clicks": r["clicks"], "impressions": r["impressions"]}
            for r in _rows(devices)
        ],
    }
