"""The Company Atlas customs source — official MCP, OAuth 2.1.

Verified against the official metadata 2026-12-27:
- MCP endpoint https://thecompanyatlas.com/mcp (Streamable HTTP)
- Auth: OAuth 2.1 with Google sign-in, no API key. Authorization
  https://thecompanyatlas.com/api/auth/mcp/authorize, token
  /api/auth/mcp/token, dynamic client registration
  /api/auth/mcp/register; scopes openid profile email
  offline_access; grants authorization_code + refresh_token;
  PKCE S256; token endpoint auth none / client_secret.
- Free tier: 50 credits/month, 1 credit per tool call.
- Tool Trade_company_trade_volume_by_year ranks matched companies
  by HS prefix + buyer/seller country + line type (import=2), up
  to 2000 rows. Trade_search_trades returns only 10 rows/call and
  is not used.

Pull plan (within quota, headroom kept): the 12 markets the
existing automatic sources do not cover — ID VN IN PH PK BD KZ UA
NG KE TZ CL — each queried for presenter HS 847160 and AIO
HS 847141 separately = 24 credits/month of the 50. Per
market/line at most 50 companies are kept.

The owner connects once from the workbench settings page
(/settings/company-atlas): dynamic registration, PKCE + state,
code exchange. client_secret / access token / refresh token are
Fernet-encrypted in app_settings (app.services.crypto); they
never appear in code, logs or pages. The access token is renewed
via the refresh token automatically. With no token stored the
pull is skipped silently (not an error, card not marked pulled).

Tool arguments are mapped at runtime from the tools/list input
schema (property names vary: hs_code/hsCode/hs_prefix,
buyer_country/country, year_from/year_to/years ...); properties
absent from the schema are not sent. The real schema carries
both tradeDirection="import" and tradeLineType=2, and both are
sent together when present (verified 2026-12-27 after the owner
connected); older single-field variants (line_type/direction)
remain a fallback only.
Responses are parsed flexibly (structuredContent or content text
JSON, company rows found recursively). Rows land in the
confirm_customs_import shape {company_name, website, country,
city, notes} and from there into PENDING candidates — nothing
becomes a lead and no mail is sent.
"""

import base64
import hashlib
import json
import secrets
from datetime import datetime, timedelta
from urllib.parse import urlencode

import httpx
from sqlalchemy.orm import Session

from app.services import app_settings
from app.services.crypto import decrypt_str, encrypt_str

SOURCE_KEY = "customs-company-atlas"

MCP_URL = "https://thecompanyatlas.com/mcp"
AUTHORIZE_URL = "https://thecompanyatlas.com/api/auth/mcp/authorize"
TOKEN_URL = "https://thecompanyatlas.com/api/auth/mcp/token"
REGISTER_URL = "https://thecompanyatlas.com/api/auth/mcp/register"
SCOPES = "openid profile email offline_access"
DEFAULT_REDIRECT_URI = (
    "https://crm.gnker.com/settings/company-atlas/callback")
CALLBACK_PATH = "/settings/company-atlas/callback"
TOOL_NAME = "Trade_company_trade_volume_by_year"

MONTHLY_CREDITS = 50
MAX_PER_MARKET_LINE = 50
# Markets not covered by the existing automatic sources (Asia
# first — that is the gap this source fills), each with the
# Chinese label stamped on candidates and the English name used
# only if the tool schema enumerates country names.
MARKETS = [
    ("ID", "印度尼西亚", "Indonesia"),
    ("VN", "越南", "Vietnam"),
    ("IN", "印度", "India"),
    ("PH", "菲律宾", "Philippines"),
    ("PK", "巴基斯坦", "Pakistan"),
    ("BD", "孟加拉国", "Bangladesh"),
    ("KZ", "哈萨克斯坦", "Kazakhstan"),
    ("UA", "乌克兰", "Ukraine"),
    ("NG", "尼日利亚", "Nigeria"),
    ("KE", "肯尼亚", "Kenya"),
    ("TZ", "坦桑尼亚", "Tanzania"),
    ("CL", "智利", "Chile"),
]
HS_LINES = [("847160", "演示器线 HS 8471.60"),
            ("847141", "一体机线 HS 8471.41")]
# 12 markets x 2 HS lines, 1 credit per tool call.
PLAN_CREDITS = len(MARKETS) * len(HS_LINES)

# app_settings keys. Secret values are stored Fernet-encrypted;
# client_id / redirect URI / timestamps are plain.
K_CLIENT_ID = "company_atlas_client_id"
K_CLIENT_SECRET = "company_atlas_client_secret"      # encrypted
K_REDIRECT_URI = "company_atlas_redirect_uri"
K_ACCESS_TOKEN = "company_atlas_access_token"        # encrypted
K_REFRESH_TOKEN = "company_atlas_refresh_token"      # encrypted
K_TOKEN_EXPIRES_AT = "company_atlas_token_expires_at"
K_CONNECTED_AT = "company_atlas_connected_at"
K_OAUTH_STATE = "company_atlas_oauth_state"          # encrypted
K_CODE_VERIFIER = "company_atlas_code_verifier"      # encrypted
K_OAUTH_STARTED_AT = "company_atlas_oauth_started_at"

_STATE_TTL = timedelta(minutes=15)
_TOKEN_SKEW = timedelta(seconds=60)


class CompanyAtlasError(Exception):
    """Connection/pull failure with a page-safe message (never
    carries a secret)."""


class NotConnected(CompanyAtlasError):
    """No token stored yet — the owner has not connected."""


# ------------------------------------------------------------------
# Stored credentials (encrypted at rest)
# ------------------------------------------------------------------

def _set_secret(db: Session, key: str, value: str) -> None:
    app_settings.set_setting(db, key, encrypt_str(value) if value else "")


def _get_secret(db: Session, key: str) -> str:
    raw = app_settings.get_setting(db, key)
    return decrypt_str(raw) if raw else ""


def is_connected(db: Session) -> bool:
    return bool(_get_secret(db, K_ACCESS_TOKEN)
                or _get_secret(db, K_REFRESH_TOKEN))


def connected_at(db: Session) -> str:
    return app_settings.get_setting(db, K_CONNECTED_AT)


def disconnect(db: Session) -> None:
    """Drop the tokens (the client registration is kept so a
    reconnect reuses it)."""
    for key in (K_ACCESS_TOKEN, K_REFRESH_TOKEN, K_TOKEN_EXPIRES_AT,
                K_CONNECTED_AT, K_OAUTH_STATE, K_CODE_VERIFIER,
                K_OAUTH_STARTED_AT):
        app_settings.delete_setting(db, key)


def redirect_uri_for(base_url: str = "") -> str:
    """Callback URI derived from the request base when given
    (https forced for public hosts behind the proxy), else the
    production default."""
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return DEFAULT_REDIRECT_URI
    if base.startswith("http://"):
        host = base[len("http://"):].split("/", 1)[0].split(":")[0]
        if host not in ("localhost", "127.0.0.1", "testserver"):
            base = "https://" + base[len("http://"):]
    return base + CALLBACK_PATH


# ------------------------------------------------------------------
# OAuth: dynamic registration, PKCE authorize, code exchange, refresh
# ------------------------------------------------------------------

def ensure_client(db: Session, redirect_uri: str,
                  post=None) -> str:
    """Registered client_id for this redirect URI, registering
    dynamically on first use (or when the redirect URI changed).
    A client_secret, when the server issues one, is stored
    encrypted."""
    post = post or httpx.post
    client_id = app_settings.get_setting(db, K_CLIENT_ID)
    if client_id and app_settings.get_setting(
            db, K_REDIRECT_URI) == redirect_uri:
        return client_id
    payload = {
        "client_name": "GNKER CRM",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": SCOPES,
        "token_endpoint_auth_method": "client_secret_post",
    }
    resp = post(REGISTER_URL, json=payload, timeout=30)
    if resp.status_code >= 400:
        # Some servers only accept public clients (auth "none").
        payload["token_endpoint_auth_method"] = "none"
        resp = post(REGISTER_URL, json=payload, timeout=30)
    if resp.status_code >= 400:
        raise CompanyAtlasError(
            f"Company Atlas 客户端注册失败（HTTP {resp.status_code}）")
    data = resp.json()
    client_id = (data.get("client_id") or "").strip()
    if not client_id:
        raise CompanyAtlasError("Company Atlas 注册未返回 client_id")
    app_settings.set_setting(db, K_CLIENT_ID, client_id)
    _set_secret(db, K_CLIENT_SECRET, data.get("client_secret") or "")
    app_settings.set_setting(db, K_REDIRECT_URI, redirect_uri)
    return client_id


def build_authorization_url(db: Session, base_url: str = "",
                            post=None,
                            now: datetime | None = None) -> str:
    """Start the connect flow: register if needed, mint state +
    PKCE verifier (both stored encrypted, short-lived), return
    the authorize URL to redirect the admin to."""
    now = now or datetime.utcnow()
    redirect_uri = redirect_uri_for(base_url)
    client_id = ensure_client(db, redirect_uri, post=post)
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    _set_secret(db, K_OAUTH_STATE, state)
    _set_secret(db, K_CODE_VERIFIER, verifier)
    app_settings.set_setting(db, K_OAUTH_STARTED_AT, now.isoformat())
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": SCOPES,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return AUTHORIZE_URL + "?" + urlencode(params)


def _store_tokens(db: Session, data: dict,
                  now: datetime | None = None) -> None:
    now = now or datetime.utcnow()
    access = (data.get("access_token") or "").strip()
    if not access:
        raise CompanyAtlasError("Company Atlas 未返回 access token")
    _set_secret(db, K_ACCESS_TOKEN, access)
    refresh = (data.get("refresh_token") or "").strip()
    if refresh:
        _set_secret(db, K_REFRESH_TOKEN, refresh)
    try:
        expires_in = int(data.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600
    app_settings.set_setting(
        db, K_TOKEN_EXPIRES_AT,
        (now + timedelta(seconds=expires_in)).isoformat())
    if not connected_at(db):
        app_settings.set_setting(db, K_CONNECTED_AT, now.isoformat())


def _token_request(db: Session, form: dict, post=None) -> dict:
    post = post or httpx.post
    form = dict(form)
    form["client_id"] = app_settings.get_setting(db, K_CLIENT_ID)
    secret = _get_secret(db, K_CLIENT_SECRET)
    if secret:
        form["client_secret"] = secret
    resp = post(TOKEN_URL, data=form, timeout=30)
    if resp.status_code >= 400:
        raise CompanyAtlasError(
            f"Company Atlas token 请求失败（HTTP {resp.status_code}）")
    return resp.json()


def handle_callback(db: Session, code: str, state: str,
                    base_url: str = "", post=None,
                    now: datetime | None = None) -> None:
    """Verify state, exchange the code (PKCE verifier), store the
    tokens encrypted. Raises CompanyAtlasError on any mismatch;
    the one-time state/verifier are always cleared."""
    now = now or datetime.utcnow()
    expected_state = _get_secret(db, K_OAUTH_STATE)
    verifier = _get_secret(db, K_CODE_VERIFIER)
    started_raw = app_settings.get_setting(db, K_OAUTH_STARTED_AT)
    for key in (K_OAUTH_STATE, K_CODE_VERIFIER, K_OAUTH_STARTED_AT):
        app_settings.delete_setting(db, key)
    if not code:
        raise CompanyAtlasError("Company Atlas 回调缺少授权码")
    if (not expected_state or not state
            or not secrets.compare_digest(expected_state, state)):
        raise CompanyAtlasError("Company Atlas 回调 state 校验失败，请重试连接")
    try:
        started = datetime.fromisoformat(started_raw)
    except (TypeError, ValueError):
        started = None
    if started is None or now - started > _STATE_TTL:
        raise CompanyAtlasError("Company Atlas 连接已超时，请重新点连接")
    data = _token_request(db, {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri_for(base_url),
        "code_verifier": verifier,
    }, post=post)
    _store_tokens(db, data, now=now)


def access_token(db: Session, post=None,
                 now: datetime | None = None,
                 force_refresh: bool = False) -> str:
    """A usable access token, refreshed automatically when expired
    (or forced). Raises NotConnected when nothing is stored."""
    now = now or datetime.utcnow()
    access = _get_secret(db, K_ACCESS_TOKEN)
    refresh = _get_secret(db, K_REFRESH_TOKEN)
    if not access and not refresh:
        raise NotConnected("Company Atlas 未连接")
    expires_raw = app_settings.get_setting(db, K_TOKEN_EXPIRES_AT)
    try:
        expires = datetime.fromisoformat(expires_raw)
    except (TypeError, ValueError):
        expires = None
    if access and not force_refresh and (
            expires is None or expires - _TOKEN_SKEW > now):
        return access
    if not refresh:
        if access:
            return access
        raise NotConnected("Company Atlas 未连接（无 refresh token）")
    data = _token_request(db, {
        "grant_type": "refresh_token",
        "refresh_token": refresh,
    }, post=post)
    _store_tokens(db, data, now=now)
    return _get_secret(db, K_ACCESS_TOKEN)


# ------------------------------------------------------------------
# MCP over Streamable HTTP (JSON-RPC)
# ------------------------------------------------------------------

class _McpClient:
    def __init__(self, token: str, post=None):
        self._token = token
        self._post = post or httpx.post
        self._session_id = ""
        self._next_id = 0

    def _headers(self) -> dict:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    def _send(self, payload: dict) -> dict | None:
        resp = self._post(MCP_URL, json=payload,
                          headers=self._headers(), timeout=120)
        session_id = (getattr(resp, "headers", None) or {}).get(
            "Mcp-Session-Id") or (getattr(resp, "headers", None)
                                  or {}).get("mcp-session-id")
        if session_id:
            self._session_id = session_id
        if resp.status_code >= 400:
            raise CompanyAtlasError(
                f"Company Atlas MCP 请求失败（HTTP {resp.status_code}）")
        if "id" not in payload:
            return None  # notification, no response body expected
        return _parse_rpc_body(resp)

    def call(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        body = self._send({
            "jsonrpc": "2.0", "id": self._next_id,
            "method": method, "params": params or {},
        })
        if not isinstance(body, dict):
            raise CompanyAtlasError("Company Atlas MCP 响应无法解析")
        if body.get("error"):
            err = body["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise CompanyAtlasError(f"Company Atlas MCP 错误：{msg}")
        return body.get("result") or {}

    def notify(self, method: str) -> None:
        self._send({"jsonrpc": "2.0", "method": method})

    def handshake(self) -> list[dict]:
        """initialize -> notifications/initialized -> tools/list.
        Returns the tool definitions (runtime schema source)."""
        self.call("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "GNKER CRM", "version": "1.0"},
        })
        self.notify("notifications/initialized")
        result = self.call("tools/list")
        tools = result.get("tools") if isinstance(result, dict) else None
        return tools if isinstance(tools, list) else []


def _parse_rpc_body(resp) -> dict | None:
    """JSON body, or SSE stream (data: lines) carrying JSON-RPC."""
    try:
        data = resp.json()
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    text = getattr(resp, "text", "") or ""
    last = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            try:
                parsed = json.loads(line[len("data:"):].strip())
            except ValueError:
                continue
            if isinstance(parsed, dict) and (
                    "result" in parsed or "error" in parsed):
                last = parsed
    return last


def _find_tool(tools: list[dict]) -> dict:
    for tool in tools:
        if isinstance(tool, dict) and tool.get("name") == TOOL_NAME:
            return tool
    for tool in tools:
        name = (tool.get("name") or "") if isinstance(tool, dict) else ""
        if "trade_volume" in name.lower():
            return tool
    raise CompanyAtlasError(
        f"Company Atlas 未提供工具 {TOOL_NAME}（tools/list 无匹配）")


# ------------------------------------------------------------------
# Argument mapping from the runtime schema
# ------------------------------------------------------------------

_HS_KEYS = ("hs_code", "hsCode", "hs_prefix", "hsPrefix", "hs",
            "commodity_code", "tariff_code", "hscode")
_BUYER_KEYS = ("buyer_country", "buyerCountry", "importer_country",
               "destination_country", "country_code", "countryCode",
               "country", "market")
# Real schema (verified 2026-12-27): both fields together.
_TRADE_DIRECTION_KEYS = ("tradeDirection", "trade_direction")
_TRADE_LINE_TYPE_KEYS = ("tradeLineType", "trade_line_type")
# Fallback only, when neither real field is in the schema.
_LINE_KEYS = ("line_type", "lineType", "direction", "trade_type",
              "tradeType", "flow")
_YEAR_FROM_KEYS = ("year_from", "yearFrom", "from_year", "start_year",
                   "startYear", "year_start")
_YEAR_TO_KEYS = ("year_to", "yearTo", "to_year", "end_year",
                 "endYear", "year_end")
_LIMIT_KEYS = ("limit", "max_results", "maxResults", "top",
               "page_size", "pageSize", "count", "result_limit")


def _pick(props: dict, names: tuple) -> str | None:
    for name in names:
        if name in props:
            return name
    lowered = {k.lower(): k for k in props}
    for name in names:
        if name.lower() in lowered:
            return lowered[name.lower()]
    return None


def _coerce(value, schema: dict):
    """Wrap in a list for array-typed properties; pick an enum
    member when the schema enumerates values."""
    if not isinstance(schema, dict):
        return value
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        for candidate in (value, str(value)):
            if candidate in enum:
                return candidate
    if schema.get("type") == "array":
        return [value]
    return value


def build_tool_arguments(schema: dict, hs: str, market: tuple,
                         now: datetime | None = None) -> dict:
    """Map one (HS line, market) query onto the tool's runtime
    input schema. Only properties present in the schema are sent;
    the two HS lines are always separate calls."""
    now = now or datetime.utcnow()
    code, _cn, english = market
    props = {}
    if isinstance(schema, dict):
        props = schema.get("properties") or {}
    args: dict = {}

    key = _pick(props, _HS_KEYS)
    if key:
        args[key] = _coerce(hs, props[key])

    key = _pick(props, _BUYER_KEYS)
    if key:
        enum = (props[key] or {}).get("enum") or []
        value = code
        if enum and code not in enum and english in enum:
            value = english
        args[key] = _coerce(value, props[key])

    # Real schema: tradeDirection="import" AND tradeLineType=2
    # together — sending only one of them is the bug this fixes.
    direction_key = _pick(props, _TRADE_DIRECTION_KEYS)
    if direction_key:
        args[direction_key] = "import"
    line_type_key = _pick(props, _TRADE_LINE_TYPE_KEYS)
    if line_type_key:
        args[line_type_key] = 2  # import line type (verified)
    if not direction_key and not line_type_key:
        key = _pick(props, _LINE_KEYS)
        if key:
            spec = props[key] or {}
            enum = spec.get("enum") or []
            value = 2  # import = 2 (verified)
            for candidate in (2, "2", "import", "IMPORT", "Import"):
                if candidate in enum:
                    value = candidate
                    break
            else:
                if spec.get("type") == "string" and key.lower() not in (
                        "line_type", "linetype"):
                    value = "import"
            args[key] = value

    year_from, year_to = now.year - 2, now.year
    key = _pick(props, _YEAR_FROM_KEYS)
    if key:
        args[key] = _coerce(year_from, props[key])
    key = _pick(props, _YEAR_TO_KEYS)
    if key:
        args[key] = _coerce(year_to, props[key])
    if "years" in props:
        args["years"] = [year_from, year_from + 1, year_to]
    elif "year" in props and not any(
            k in props for k in _YEAR_FROM_KEYS + _YEAR_TO_KEYS):
        args["year"] = _coerce(year_to, props["year"])

    key = _pick(props, _LIMIT_KEYS)
    if key:
        limit = MAX_PER_MARKET_LINE
        maximum = (props[key] or {}).get("maximum")
        if isinstance(maximum, (int, float)) and maximum > 0:
            limit = min(limit, int(maximum))
        args[key] = limit
    return args


# ------------------------------------------------------------------
# Response parsing -> confirm_customs_import rows
# ------------------------------------------------------------------

_NAME_KEYS = ("company_name", "companyName", "buyer_name", "buyerName",
              "importer_name", "importerName", "trader_name", "name",
              "importer", "buyer", "company")
_WEBSITE_KEYS = ("website", "website_url", "websiteUrl", "url",
                 "domain", "homepage")
_COUNTRY_KEYS = ("country_name", "countryName", "buyer_country",
                 "country")
_CITY_KEYS = ("city", "location_city", "buyer_city")
_VOLUME_KEYS = ("trade_volume", "total_volume", "volume",
                "trade_value", "total_value", "import_value", "value",
                "amount", "shipments", "shipment_count", "count",
                "quantity", "weight", "rank")
_YEAR_KEYS = ("year", "years", "period")


def _first_str(row: dict, keys: tuple) -> str:
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _company_dicts(node, out: list, depth: int = 0) -> None:
    """Recursively collect dicts that carry a company name."""
    if depth > 8:
        return
    if isinstance(node, list):
        for item in node:
            _company_dicts(item, out, depth + 1)
    elif isinstance(node, dict):
        if _first_str(node, _NAME_KEYS):
            out.append(node)
        for value in node.values():
            if isinstance(value, (list, dict)):
                _company_dicts(value, out, depth + 1)


def _result_payloads(result: dict) -> list:
    payloads = []
    if isinstance(result, dict):
        if result.get("structuredContent") is not None:
            payloads.append(result["structuredContent"])
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                text = item.get("text") or ""
                try:
                    payloads.append(json.loads(text))
                except ValueError:
                    continue
        if not payloads:
            payloads.append(result)
    return payloads


def parse_tool_result(result: dict, hs_label: str, market: tuple,
                      now: datetime | None = None) -> list[dict]:
    """One tools/call result -> candidate rows for that market/line,
    ranked order preserved, capped, deduped. Notes carry only
    values the response actually returned (plus the query itself)."""
    now = now or datetime.utcnow()
    code, cn, _english = market
    if isinstance(result, dict) and result.get("isError"):
        raise CompanyAtlasError("Company Atlas 工具调用返回错误")
    dicts: list[dict] = []
    for payload in _result_payloads(result):
        _company_dicts(payload, dicts)
    rows: list[dict] = []
    seen: set[str] = set()
    for item in dicts:
        name = _first_str(item, _NAME_KEYS)
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        country = _first_str(item, _COUNTRY_KEYS)
        if not country or country.upper() == code:
            country = cn
        notes = [f"{hs_label}；Company Atlas {cn}（{code}）进口排名",
                 f"查询年份 {now.year - 2}–{now.year}"]
        years = [str(item[k]) for k in _YEAR_KEYS
                 if item.get(k) not in (None, "", [])]
        if years:
            notes.append("数据年份 " + "、".join(years))
        volume = [f"{k}={item[k]}" for k in _VOLUME_KEYS
                  if item.get(k) not in (None, "")]
        if volume:
            notes.append("量值 " + "；".join(volume))
        rows.append({
            "company_name": name.title() if name.isupper() else name,
            "website": _first_str(item, _WEBSITE_KEYS),
            "country": country,
            "city": _first_str(item, _CITY_KEYS),
            "notes": "；".join(notes),
        })
        if len(rows) >= MAX_PER_MARKET_LINE:
            break
    return rows


# ------------------------------------------------------------------
# The monthly pull
# ------------------------------------------------------------------

def fetch_rows(db: Session, post=None,
               now: datetime | None = None) -> tuple[list[dict], int, str]:
    """Run the 24-credit plan. Returns (rows, credits_used,
    summary). Raises NotConnected when no token is stored (the
    caller skips silently); a single market/line failure is noted
    in the summary and the rest still land, but if every call
    fails the pull raises so the card stays due."""
    now = now or datetime.utcnow()
    token = access_token(db, post=post, now=now)
    client = _McpClient(token, post=post)
    tool = _find_tool(client.handshake())
    schema = tool.get("inputSchema") or tool.get("input_schema") or {}
    tool_name = tool.get("name") or TOOL_NAME

    rows: list[dict] = []
    credits = 0
    failures: list[str] = []
    for market in MARKETS:
        for hs, label in HS_LINES:
            args = build_tool_arguments(schema, hs, market, now=now)
            credits += 1  # 1 credit per tool call, success or not
            try:
                result = client.call("tools/call", {
                    "name": tool_name, "arguments": args})
                rows.extend(parse_tool_result(
                    result, label, market, now=now))
            except CompanyAtlasError:
                failures.append(f"{market[0]}/{hs}")
    if len(failures) == PLAN_CREDITS:
        raise CompanyAtlasError(
            "Company Atlas 全部市场调用失败，未标记已拉")
    summary = (
        f"Company Atlas 月拉：{len(MARKETS)} 市场×2 线"
        f"（演示器 847160 / 一体机 847141 分开），"
        f"credits {credits}/{MONTHLY_CREDITS}（计划 {PLAN_CREDITS}），"
        f"返回 {len(rows)} 家")
    if failures:
        summary += f"；失败 {len(failures)} 个市场/线：{','.join(failures)}"
    return rows, credits, summary
