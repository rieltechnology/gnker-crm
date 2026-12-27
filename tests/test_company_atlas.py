"""Company Atlas official MCP source (verified 2026-12-27):
OAuth 2.1 dynamic registration + PKCE, encrypted tokens, monthly
24/50-credit pull into PENDING candidates. Network is faked."""

import base64
import hashlib
import json
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import AcquisitionCandidate, CandidateStatus
from app.services import app_settings, company_atlas as ca
from app.services import customs_auto_pull as cap
from app.services import customs_sources as cs

_SESSIONS = []
NOW = datetime(2026, 12, 27)


@pytest.fixture(autouse=True)
def _close():
    yield
    while _SESSIONS:
        _SESSIONS.pop().close()


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    _SESSIONS.append(s)
    return s


class _Resp:
    def __init__(self, json_data=None, status_code=200, text=""):
        self._json = json_data
        self.status_code = status_code
        self.text = text or (json.dumps(json_data)
                             if json_data is not None else "")
        self.headers = {}

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json


SCHEMA_A = {"type": "object", "properties": {
    "hs_code": {"type": "string"},
    "buyer_country": {"type": "string"},
    "line_type": {"type": "integer"},
    "year_from": {"type": "integer"},
    "year_to": {"type": "integer"},
    "limit": {"type": "integer"},
}}

# Real tools/list schema direction fields, verified 2026-12-27
# after the owner connected: tradeDirection + tradeLineType are
# separate properties and must be sent together. The decoy
# single-field variants prove the fallback never overrides them.
SCHEMA_REAL = {"type": "object", "properties": {
    "hs_code": {"type": "string"},
    "buyer_country": {"type": "string"},
    "tradeDirection": {"type": "string"},
    "tradeLineType": {"type": "integer"},
    "direction": {"type": "string"},
    "line_type": {"type": "integer"},
    "year_from": {"type": "integer"},
    "year_to": {"type": "integer"},
    "limit": {"type": "integer"},
}}


class _FakeAtlas:
    """Fake register/token/MCP endpoints; records every call."""

    def __init__(self, schema=None):
        self.calls = []
        self.schema = schema or SCHEMA_A

    def post(self, url, json=None, data=None, headers=None, **kw):
        self.calls.append({"url": url, "json": json, "data": data,
                           "headers": headers or {}})
        if url == ca.REGISTER_URL:
            return _Resp({"client_id": "client-123",
                          "client_secret": "secret-xyz"})
        if url == ca.TOKEN_URL:
            if data["grant_type"] == "refresh_token":
                return _Resp({"access_token": "access-2",
                              "refresh_token": "refresh-2",
                              "expires_in": 3600})
            return _Resp({"access_token": "access-1",
                          "refresh_token": "refresh-1",
                          "expires_in": 3600})
        assert url == ca.MCP_URL
        method = json["method"]
        if method == "notifications/initialized":
            return _Resp(None, status_code=202)
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26",
                      "serverInfo": {"name": "atlas"}}
        elif method == "tools/list":
            result = {"tools": [{
                "name": ca.TOOL_NAME, "inputSchema": self.schema}]}
        elif method == "tools/call":
            args = json["params"]["arguments"]
            hs = args.get("hs_code") or args.get("hsCode")
            country = (args.get("buyer_country")
                       or args.get("country"))
            result = {"structuredContent": {"companies": [
                {"company_name": f"{country} Buyer {hs} Ltd",
                 "website": f"https://{country.lower()}-{hs}.example",
                 "city": "Capital", "trade_volume": 12345,
                 "year": 2026},
                {"company_name": "Shared Dup Ltd"},
            ]}}
        else:  # pragma: no cover
            raise AssertionError(method)
        return _Resp({"jsonrpc": "2.0", "id": json["id"],
                      "result": result})

    def tool_calls(self):
        return [c for c in self.calls
                if c["url"] == ca.MCP_URL
                and (c["json"] or {}).get("method") == "tools/call"]


def _connect(db, fake):
    url = ca.build_authorization_url(db, post=fake.post, now=NOW)
    state = parse_qs(urlparse(url).query)["state"][0]
    ca.handle_callback(db, "auth-code", state, post=fake.post, now=NOW)
    return url


def test_plan_within_quota():
    assert len(ca.MARKETS) == 12
    assert ca.PLAN_CREDITS == 24
    assert ca.PLAN_CREDITS <= ca.MONTHLY_CREDITS == 50
    assert [m[0] for m in ca.MARKETS] == [
        "ID", "VN", "IN", "PH", "PK", "BD",
        "KZ", "UA", "NG", "KE", "TZ", "CL"]


def test_registration_and_authorize_url_pkce():
    db, fake = _db(), _FakeAtlas()
    url = ca.build_authorization_url(db, post=fake.post, now=NOW)
    reg = fake.calls[0]
    assert reg["url"] == ca.REGISTER_URL
    assert reg["json"]["redirect_uris"] == [ca.DEFAULT_REDIRECT_URI]
    assert reg["json"]["grant_types"] == [
        "authorization_code", "refresh_token"]
    q = parse_qs(urlparse(url).query)
    assert url.startswith(ca.AUTHORIZE_URL)
    assert q["response_type"] == ["code"]
    assert q["client_id"] == ["client-123"]
    assert q["redirect_uri"] == [ca.DEFAULT_REDIRECT_URI]
    assert q["scope"] == [ca.SCOPES]
    assert q["code_challenge_method"] == ["S256"]
    verifier = ca._get_secret(db, ca.K_CODE_VERIFIER)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    assert q["code_challenge"] == [challenge]
    assert q["state"][0] == ca._get_secret(db, ca.K_OAUTH_STATE)
    # client_secret stored encrypted, never plaintext
    raw = app_settings.get_setting(db, ca.K_CLIENT_SECRET)
    assert raw and "secret-xyz" not in raw
    # second connect reuses the registration
    ca.build_authorization_url(db, post=fake.post, now=NOW)
    assert [c["url"] for c in fake.calls].count(ca.REGISTER_URL) == 1


def test_callback_state_check_and_encrypted_tokens():
    db, fake = _db(), _FakeAtlas()
    url = ca.build_authorization_url(db, post=fake.post, now=NOW)
    with pytest.raises(ca.CompanyAtlasError):
        ca.handle_callback(db, "code", "wrong-state",
                           post=fake.post, now=NOW)
    assert not ca.is_connected(db)
    # state was consumed; start again and complete properly
    _connect(db, fake)
    assert ca.is_connected(db)
    for key, plain in ((ca.K_ACCESS_TOKEN, "access-1"),
                       (ca.K_REFRESH_TOKEN, "refresh-1")):
        raw = app_settings.get_setting(db, key)
        assert raw and plain not in raw
        assert ca._get_secret(db, key) == plain
    assert app_settings.get_setting(db, ca.K_OAUTH_STATE) == ""
    token_call = [c for c in fake.calls if c["url"] == ca.TOKEN_URL][-1]
    assert token_call["data"]["grant_type"] == "authorization_code"
    assert token_call["data"]["code_verifier"]
    assert token_call["data"]["client_secret"] == "secret-xyz"


def test_refresh_auto_renews():
    db, fake = _db(), _FakeAtlas()
    _connect(db, fake)
    assert ca.access_token(db, post=fake.post, now=NOW) == "access-1"
    later = NOW + timedelta(hours=2)
    assert ca.access_token(db, post=fake.post, now=later) == "access-2"
    assert ca._get_secret(db, ca.K_REFRESH_TOKEN) == "refresh-2"
    refresh_call = [c for c in fake.calls
                    if c["url"] == ca.TOKEN_URL][-1]
    assert refresh_call["data"]["grant_type"] == "refresh_token"
    assert refresh_call["data"]["refresh_token"] == "refresh-1"


def test_argument_mapping_schema_variants():
    market = ca.MARKETS[0]
    args = ca.build_tool_arguments(SCHEMA_A, "847160", market, now=NOW)
    assert args == {"hs_code": "847160", "buyer_country": "ID",
                    "line_type": 2, "year_from": 2024,
                    "year_to": 2026, "limit": 50}
    schema_b = {"type": "object", "properties": {
        "hsCode": {"type": "string"},
        "country": {"type": "string", "enum": ["Indonesia", "Vietnam"]},
        "direction": {"type": "string", "enum": ["import", "export"]},
        "years": {"type": "array"},
        "max_results": {"type": "integer", "maximum": 20},
        "unrelated": {"type": "string"},
    }}
    args = ca.build_tool_arguments(schema_b, "847141", market, now=NOW)
    assert args == {"hsCode": "847141", "country": "Indonesia",
                    "direction": "import", "years": [2024, 2025, 2026],
                    "max_results": 20}


def test_argument_mapping_real_schema_both_direction_fields():
    """Regression: the real schema needs tradeDirection="import"
    AND tradeLineType=2 in the same call (old mapping picked a
    single guessed field, so neither real property was sent)."""
    market = ca.MARKETS[0]
    args = ca.build_tool_arguments(
        SCHEMA_REAL, "847160", market, now=NOW)
    assert args == {"hs_code": "847160", "buyer_country": "ID",
                    "tradeDirection": "import", "tradeLineType": 2,
                    "year_from": 2024, "year_to": 2026, "limit": 50}
    assert isinstance(args["tradeLineType"], int)


def test_fetch_rows_real_schema_every_call_both_fields():
    db, fake = _db(), _FakeAtlas(schema=SCHEMA_REAL)
    _connect(db, fake)
    _rows, credits, _summary = ca.fetch_rows(
        db, post=fake.post, now=NOW)
    assert credits == 24
    calls = fake.tool_calls()
    assert len(calls) == 24
    for call in calls:
        args = call["json"]["params"]["arguments"]
        assert args["tradeDirection"] == "import"
        assert args["tradeLineType"] == 2
        assert "direction" not in args
        assert "line_type" not in args


def test_parse_variants_cap_and_notes():
    market = ca.MARKETS[1]  # VN
    text_result = {"content": [{"type": "text", "text": json.dumps(
        {"data": {"results": [
            {"buyer_name": "HANOI AV CO", "country": "VN",
             "total_value": 999, "website_url": "https://hanoi.example"},
            {"buyer_name": "Hanoi AV Co"},  # dup name, dropped
        ]}})}]}
    rows = ca.parse_tool_result(
        text_result, "演示器线 HS 8471.60", market, now=NOW)
    assert len(rows) == 1
    row = rows[0]
    assert row["company_name"] == "Hanoi Av Co"
    assert row["country"] == "越南"
    assert row["website"] == "https://hanoi.example"
    assert "8471.60" in row["notes"] and "越南（VN）" in row["notes"]
    assert "total_value=999" in row["notes"]
    big = {"structuredContent": [
        {"name": f"Co {i}"} for i in range(80)]}
    rows = ca.parse_tool_result(big, "一体机线 HS 8471.41", market,
                                now=NOW)
    assert len(rows) == ca.MAX_PER_MARKET_LINE == 50


def test_fetch_rows_24_calls_lines_separate():
    db, fake = _db(), _FakeAtlas()
    _connect(db, fake)
    rows, credits, summary = ca.fetch_rows(db, post=fake.post, now=NOW)
    assert credits == 24
    calls = fake.tool_calls()
    assert len(calls) == 24
    methods = [(c["json"] or {}).get("method") for c in fake.calls
               if c["url"] == ca.MCP_URL]
    assert methods[:3] == ["initialize", "notifications/initialized",
                           "tools/list"]
    hs_values = [c["json"]["params"]["arguments"]["hs_code"]
                 for c in calls]
    assert hs_values.count("847160") == 12
    assert hs_values.count("847141") == 12
    countries = {c["json"]["params"]["arguments"]["buyer_country"]
                 for c in calls}
    assert countries == {m[0] for m in ca.MARKETS}
    assert all(c["json"]["params"]["arguments"]["line_type"] == 2
               for c in calls)
    assert all(c["headers"]["Authorization"] == "Bearer access-1"
               for c in calls)
    assert "credits 24/50" in summary
    assert any("8471.60" in r["notes"] for r in rows)
    assert any("8471.41" in r["notes"] for r in rows)
    assert all("trade_volume=12345" in r["notes"]
               for r in rows if "Buyer" in r["company_name"])


def test_no_token_skips_without_marking():
    db = _db()
    stats = cap.run_auto_pull(
        db, now=NOW, fetchers={"customs-company-atlas": None})
    assert stats == {"customs-company-atlas":
                     {"skipped": "not_connected"}}
    card = next(c for c in cs.registry(db, now=NOW)
                if c["key"] == "customs-company-atlas")
    assert card["due"] is True and card["last_pulled_at"] is None
    with pytest.raises(ca.NotConnected):
        ca.fetch_rows(db, post=_FakeAtlas().post, now=NOW)


def test_run_auto_pull_pending_dedup_and_summary():
    db, fake = _db(), _FakeAtlas()
    _connect(db, fake)
    fetcher = lambda: ca.fetch_rows(db, post=fake.post, now=NOW)  # noqa: E731
    stats = cap.run_auto_pull(
        db, now=NOW, fetchers={"customs-company-atlas": fetcher})
    got = stats["customs-company-atlas"]
    assert got["credits"] == 24
    # 24 unique buyers + 1 shared dup created once
    assert got["created"] == 25
    cands = db.query(AcquisitionCandidate).all()
    assert len(cands) == 25
    assert all(c.status == CandidateStatus.PENDING for c in cands)
    assert all(c.source == "customs-company-atlas" for c in cands)
    card = next(c for c in cs.registry(db, now=NOW)
                if c["key"] == "customs-company-atlas")
    assert card["due"] is False
    assert card["last_output_count"] == 25
    assert "credits 24/50" in card["last_summary"]
    # forced second pull: everything deduped, nothing new
    again = cap.pull_company_atlas(db, now=NOW, fetcher=fetcher)
    assert again["created"] == 0


def test_source_card_auto():
    db = _db()
    card = next(c for c in cs.registry(db)
                if c["key"] == "customs-company-atlas")
    assert card["auto"] is True
    assert "未核实" not in card["name"]
    assert "/settings/company-atlas" in card["notes"]
    assert "24/50 credits" in card["notes"]


# ---- routes (admin client from conftest) ----

def test_settings_page_and_connect_flow(client, monkeypatch):
    fake = _FakeAtlas()
    monkeypatch.setattr(ca.httpx, "post", fake.post)
    resp = client.get("/settings/company-atlas")
    assert resp.status_code == 200
    assert "未连接" in resp.text and "24/50" in resp.text
    assert "印度尼西亚" in resp.text
    resp = client.post("/settings/company-atlas/connect",
                       follow_redirects=False)
    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.startswith(ca.AUTHORIZE_URL)
    state = parse_qs(urlparse(location).query)["state"][0]
    resp = client.get("/settings/company-atlas/callback",
                      params={"code": "auth-code", "state": state},
                      follow_redirects=False)
    assert resp.status_code == 303
    assert "connected=1" in resp.headers["location"]
    resp = client.get("/settings/company-atlas?connected=1")
    assert "已连接" in resp.text
    assert "access-1" not in resp.text
    assert "refresh-1" not in resp.text
    assert "secret-xyz" not in resp.text
    # customs page card carries the connect entry + auto badge
    resp = client.get("/acquisition/customs-sources")
    assert "The Company Atlas" in resp.text
    assert "/settings/company-atlas" in resp.text
    assert "连接 / 设置" in resp.text
    # disconnect clears the connection
    client.post("/settings/company-atlas/disconnect")
    resp = client.get("/settings/company-atlas")
    assert "未连接" in resp.text


def test_manual_pull_route_states(client, monkeypatch):
    resp = client.post("/settings/company-atlas/pull",
                       follow_redirects=False)
    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]
    monkeypatch.setattr(
        cap, "pull_company_atlas",
        lambda db: {"credits": 24, "created": 7})
    resp = client.post("/settings/company-atlas/pull",
                       follow_redirects=False)
    assert "pulled=7" in resp.headers["location"]


def test_settings_page_admin_only(client):
    from app.database import SessionLocal
    from app.models import User, UserRole
    from app.services.passwords import hash_password
    from app.services.sessions import COOKIE_NAME, make_session_cookie

    db = SessionLocal()
    user = User(email="sales@example.com",
                password_hash=hash_password("pw"),
                display_name="Sales", role=UserRole.SALES,
                is_active=True)
    db.add(user)
    db.commit()
    db.refresh(user)
    uid = user.id
    db.close()
    client.cookies.set(COOKIE_NAME, make_session_cookie(uid))
    assert client.get("/settings/company-atlas").status_code == 403
    assert client.post(
        "/settings/company-atlas/pull").status_code == 403
