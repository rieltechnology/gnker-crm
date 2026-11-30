"""Visitor stats: GA4 / Search Console API clients, credential + cache
sync, nginx log parsing/sync, and the /visitors page (admin only).

No live Google API is ever called: httpx.post/get are monkeypatched
with canned responses, and the log tests use fixture files.
"""

import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from app.config import settings
from app.models import VisitorAccount, VisitorCache
from app.services import ga4 as ga4_api
from app.services import ga4_sync, gsc_sync, logstats
from app.services import gsc as gsc_api

SH = timezone(timedelta(hours=8))


# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------

def _db():
    """A throwaway session on the test database (same pattern as
    test_search_keys.py: every session is tracked and closed by the
    autouse fixture below)."""
    from app.database import SessionLocal

    session = SessionLocal()
    _OPEN_SESSIONS.append(session)
    return session


_OPEN_SESSIONS: list = []


@pytest.fixture(autouse=True)
def close_test_sessions():
    yield
    for session in _OPEN_SESSIONS:
        try:
            session.close()
        except Exception:
            pass
    _OPEN_SESSIONS.clear()


@pytest.fixture(autouse=True)
def _no_log_file(monkeypatch, tmp_path):
    """The visitors page syncs the log on open; point it at a
    nonexistent fixture path by default so page tests are
    deterministic (the "log not connected" state)."""
    monkeypatch.setattr(settings, "visitor_log_path", str(tmp_path / "gnker-access.log"))
    yield


class _FakeResp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text or json.dumps(self._payload)

    def json(self):
        return self._payload


def _member_client():
    """TestClient logged in as a non-admin member."""
    from fastapi.testclient import TestClient

    from app.database import SessionLocal
    from app.main import app
    from app.models import User, UserRole
    from app.services.passwords import hash_password
    from app.services.sessions import COOKIE_NAME, make_session_cookie

    db = SessionLocal()
    member = User(
        email="member@example.com",
        password_hash=hash_password("member-password"),
        display_name="Member",
        role=UserRole.MEMBER,
        is_active=True,
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    db.close()
    c = TestClient(app, raise_server_exceptions=False)
    c.cookies.set(COOKIE_NAME, make_session_cookie(member.id))
    return c


def _log_line(ip="203.0.113.10", path="/", status="200", method="GET",
              referer="https://www.google.com/", ua=None, country="US",
              when=None):
    dt = when or datetime.now(SH)
    ua = ua or (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    )
    ts = dt.strftime("%d/%b/%Y:%H:%M:%S +0800")
    tail = f" country={country}" if country is not None else ""
    return (
        f'{ip} - - [{ts}] "{method} {path} HTTP/1.1" {status} 1234 '
        f'"{referer}" "{ua}"{tail}'
    )


# ---------------------------------------------------------------------
# GA4 API client
# ---------------------------------------------------------------------

def test_ga4_build_auth_url(monkeypatch):
    monkeypatch.setattr(settings, "google_client_id", "cid-123")
    monkeypatch.setattr(settings, "ga4_redirect_uri", "https://crm.example.com/auth/google/ga4/callback")
    url = ga4_api.build_auth_url("state-abc")
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert "analytics.readonly" in url
    assert "client_id=cid-123" in url
    assert "state=state-abc" in url
    assert "access_type=offline" in url


def _ga4_report_payload(dims, mets, rows, totals=None):
    payload = {
        "dimensionHeaders": [{"name": d} for d in dims],
        "metricHeaders": [{"name": m} for m in mets],
        "rows": [
            {
                "dimensionValues": [{"value": v} for v in r[0]],
                "metricValues": [{"value": str(v)} for v in r[1]],
            }
            for r in rows
        ],
    }
    if totals is not None:
        payload["totals"] = [{"metricValues": [{"value": str(v)} for v in totals]}]
    return payload


def _fake_ga4_post(capture):
    def fake(url, headers=None, json=None, timeout=None):
        capture.append(json or {})
        dims = [d["name"] for d in (json or {}).get("dimensions", [])]
        if dims == ["date"]:
            # The real runReport response carries no "totals" block unless
            # metricAggregations is requested — the request below does not
            # ask for it, so the fake must not send one either. The totals
            # the page shows are the sums of these daily rows.
            return _FakeResp(200, _ga4_report_payload(
                ["date"], ["sessions", "totalUsers", "screenPageViews"],
                [(("20261129",), (10, 8, 25)), (("20261130",), (12, 9, 30))],
            ))
        if dims == ["sessionSource", "sessionMedium"]:
            return _FakeResp(200, _ga4_report_payload(
                ["sessionSource", "sessionMedium"], ["sessions"],
                [(("google", "organic"), (15,)), (("(direct)", "(none)"), (7,))],
            ))
        if dims == ["country"]:
            return _FakeResp(200, _ga4_report_payload(
                ["country"], ["sessions"],
                [(("United States",), (12,)), (("China",), (5,))],
            ))
        if dims == ["landingPage"]:
            return _FakeResp(200, _ga4_report_payload(
                ["landingPage"], ["sessions"],
                [(("/",), (18,)), (("/products/k400",), (4,))],
            ))
        return _FakeResp(400, {}, "unknown dimensions")
    return fake


def test_ga4_fetch_all_parses_rows(monkeypatch):
    capture = []
    monkeypatch.setattr(httpx, "post", _fake_ga4_post(capture))
    data = ga4_api.fetch_all("tok", "123456789", 7)
    assert len(capture) == 4
    assert data["days"] == 7
    assert data["totals"] == {"sessions": 22, "totalUsers": 17, "screenPageViews": 55}
    assert data["daily"][0] == {
        "date": "2026-11-29", "sessions": 10, "totalUsers": 8, "screenPageViews": 25,
    }
    assert data["sources"][0] == {"source": "google", "medium": "organic", "sessions": 15}
    assert data["countries"][1] == {"country": "China", "sessions": 5}
    assert data["landing"][0] == {"page": "/", "sessions": 18}


def test_ga4_report_error_raises(monkeypatch):
    def boom(url, headers=None, json=None, timeout=None):
        return _FakeResp(403, {}, "permission denied")
    monkeypatch.setattr(httpx, "post", boom)
    with pytest.raises(ga4_api.GA4ApiError) as exc:
        ga4_api.fetch_all("tok", "123", 7)
    assert exc.value.status == 403


def test_ga4_exchange_code_error_raises(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **k: _FakeResp(400, {}, "bad code"))
    with pytest.raises(ga4_api.GA4ApiError):
        ga4_api.exchange_code("bad-code")


# ---------------------------------------------------------------------
# Search Console API client
# ---------------------------------------------------------------------

def test_gsc_build_auth_url(monkeypatch):
    monkeypatch.setattr(settings, "google_client_id", "cid-123")
    monkeypatch.setattr(settings, "gsc_redirect_uri", "https://crm.example.com/auth/google/gsc/callback")
    url = gsc_api.build_auth_url("state-xyz")
    assert "webmasters.readonly" in url
    assert "client_id=cid-123" in url
    assert "state=state-xyz" in url


def _fake_gsc_post(capture):
    def fake(url, headers=None, json=None, timeout=None):
        capture.append(json or {})
        dims = (json or {}).get("dimensions", [])
        assert "searchconsole.googleapis.com" in url
        assert "%2F" in url or "www.gnker.com" in url  # site URL is encoded
        if dims == ["query"]:
            return _FakeResp(200, {"rows": [
                {"keys": ["remote for slides"], "clicks": 5, "impressions": 120,
                 "ctr": 0.0417, "position": 6.6},
                {"keys": ["presentation clicker"], "clicks": 2, "impressions": 80,
                 "ctr": 0.025, "position": 9.1},
            ]})
        if dims == ["page"]:
            return _FakeResp(200, {"rows": [
                {"keys": ["https://www.gnker.com/"], "clicks": 6, "impressions": 150,
                 "ctr": 0.04, "position": 7.0},
            ]})
        if dims == ["country"]:
            return _FakeResp(200, {"rows": [
                {"keys": ["USA"], "clicks": 4, "impressions": 100,
                 "ctr": 0.04, "position": 6.0},
            ]})
        if dims == ["device"]:
            return _FakeResp(200, {"rows": [
                {"keys": ["DESKTOP"], "clicks": 5, "impressions": 130,
                 "ctr": 0.038, "position": 7.2},
            ]})
        if dims == []:
            # No-dimension site totals. Deliberately different from the
            # query-rows sums (7 clicks / 200 impressions): the totals
            # must come from this row, not from summing the query table.
            return _FakeResp(200, {"rows": [
                {"keys": [], "clicks": 9, "impressions": 260,
                 "ctr": 0.0346, "position": 7.3},
            ]})
        return _FakeResp(400, {}, "unknown dimensions")
    return fake


def test_gsc_fetch_all_parses_rows(monkeypatch):
    capture = []
    monkeypatch.setattr(httpx, "post", _fake_gsc_post(capture))
    data = gsc_api.fetch_all("tok", "https://www.gnker.com/")
    assert len(capture) == 5
    assert data["days"] == 28
    # Totals come from the no-dimension totals row, NOT from summing the
    # query table (which would give 7 clicks / 200 impressions).
    assert data["totals"]["clicks"] == 9
    assert data["totals"]["impressions"] == 260
    assert data["totals"]["ctr"] == pytest.approx(0.0346)
    assert data["totals"]["avg_position"] == pytest.approx(7.3)
    assert data["queries"][0]["query"] == "remote for slides"
    assert data["queries"][0]["position"] == pytest.approx(6.6)
    assert data["pages"][0]["page"] == "https://www.gnker.com/"
    assert data["countries"][0]["country_name"] == "美国"
    assert data["devices"][0]["device"] == "桌面"


def test_gsc_fetch_all_follows_range(monkeypatch):
    capture = []
    monkeypatch.setattr(httpx, "post", _fake_gsc_post(capture))
    data = gsc_api.fetch_all("tok", "https://www.gnker.com/", days=7)
    assert len(capture) == 5
    assert data["days"] == 7
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=6)
    for payload in capture:
        assert payload["startDate"] == start.isoformat()
        assert payload["endDate"] == end.isoformat()
    # Totals still come from the no-dimension totals row.
    assert data["totals"]["clicks"] == 9
    assert data["totals"]["impressions"] == 260


def test_gsc_report_error_raises(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **k: _FakeResp(403, {}, "denied"))
    with pytest.raises(gsc_api.GSCApiError) as exc:
        gsc_api.fetch_all("tok", "https://www.gnker.com/")
    assert exc.value.status == 403


# ---------------------------------------------------------------------
# Log parsing
# ---------------------------------------------------------------------

def test_log_parse_line_page_view():
    row = logstats._parse_line(_log_line())
    assert row is not None
    day, ip, path, ref, country = row
    assert day == datetime.now(SH).date().isoformat()
    assert ip == "203.0.113.10"
    assert path == "/"
    assert ref == "google.com"
    assert country == "US"


def test_log_parse_line_strips_query_and_fragment():
    row = logstats._parse_line(_log_line(path="/products/k400?x=1#top"))
    assert row[2] == "/products/k400"


def test_log_parse_line_excludes_static_and_admin_and_bots():
    assert logstats._parse_line(_log_line(path="/wp-content/uploads/a.png")) is None
    assert logstats._parse_line(_log_line(path="/wp-admin/index.php")) is None
    assert logstats._parse_line(_log_line(path="/wp-json/wp/v2/pages")) is None
    assert logstats._parse_line(_log_line(path="/wp-cron.php")) is None
    assert logstats._parse_line(
        _log_line(ua="Mozilla/5.0 (compatible; Googlebot/2.1)")) is None
    assert logstats._parse_line(_log_line(ua="curl/8.5.0")) is None
    assert logstats._parse_line(_log_line(method="POST")) is None
    assert logstats._parse_line(_log_line(status="404")) is None
    assert logstats._parse_line(_log_line(status="301")) is None


def test_log_parse_line_empty_country_is_unknown_not_dropped():
    # Direct-to-origin hits have no CF-IPCountry header, so the log line
    # ends with "country=" and an empty value. The line must still count.
    row = logstats._parse_line(_log_line(country=""))
    assert row is not None
    assert row[4] == "未知"
    # No country field at all (older format) also counts as unknown.
    line = _log_line(country=None)
    assert line.rstrip().endswith('"')
    row = logstats._parse_line(line)
    assert row is not None
    assert row[4] == "未知"


def test_log_parse_line_garbage_returns_none():
    assert logstats._parse_line("not a log line") is None
    assert logstats._parse_line("") is None


def test_log_referrer_domain_mapping():
    assert logstats._referrer_domain("-") == "直接访问"
    assert logstats._referrer_domain("https://www.gnker.com/blog/") == "站内跳转"
    assert logstats._referrer_domain("https://www.google.com/search?q=x") == "google.com"


# ---------------------------------------------------------------------
# Log sync + range stats
# ---------------------------------------------------------------------

def _write_log(path, lines):
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_log_sync_aggregates_and_is_incremental(monkeypatch, tmp_path):
    log_file = tmp_path / "gnker-access.log"
    monkeypatch.setattr(settings, "visitor_log_path", str(log_file))
    db = _db()
    now = datetime.now(SH)
    _write_log(log_file, [
        _log_line(ip="203.0.113.10", path="/", when=now),
        _log_line(ip="203.0.113.11", path="/products/k400", referer="-", when=now),
        _log_line(ip="203.0.113.10", path="/products/k400", referer="-", when=now),
        _log_line(path="/wp-content/x.png", when=now),  # static: skipped
        _log_line(ua="Googlebot", when=now),  # bot: skipped
    ])
    res = logstats.sync_log(db)
    assert res["lines"] == 5
    assert res["pv"] == 3
    stats = logstats.get_range_stats(db, 7)
    assert stats["pv"] == 3
    assert stats["uv"] == 2
    assert stats["top_pages"][0] == {"path": "/products/k400", "pv": 2}
    assert stats["top_refs"][0] == {"domain": "直接访问", "pv": 2}
    assert stats["top_countries"][0] == {"country": "US", "pv": 3}
    # Second sync reads nothing new.
    res2 = logstats.sync_log(db)
    assert res2["lines"] == 0
    assert res2["pv"] == 0
    assert logstats.get_range_stats(db, 7)["pv"] == 3
    # Appending one line is picked up incrementally.
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(_log_line(ip="198.51.100.7", path="/", referer="-", country="CN", when=now) + "\n")
    res3 = logstats.sync_log(db)
    assert res3["pv"] == 1
    stats = logstats.get_range_stats(db, 7)
    assert stats["pv"] == 4
    assert stats["uv"] == 3
    assert {"country": "CN", "pv": 1} in stats["top_countries"]


def test_log_sync_rotation_restarts_from_zero(monkeypatch, tmp_path):
    log_file = tmp_path / "gnker-access.log"
    monkeypatch.setattr(settings, "visitor_log_path", str(log_file))
    db = _db()
    now = datetime.now(SH)
    _write_log(log_file, [_log_line(path="/", when=now)])
    assert logstats.sync_log(db)["pv"] == 1
    # Simulate rotation: new file (new inode) with one line.
    log_file.unlink()
    _write_log(log_file, [_log_line(path="/about", when=now)])
    assert logstats.sync_log(db)["pv"] == 1
    stats = logstats.get_range_stats(db, 7)
    assert stats["pv"] == 2
    assert {"path": "/about", "pv": 1} in stats["top_pages"]


def test_log_sync_missing_file_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "visitor_log_path", str(tmp_path / "nope.log"))
    with pytest.raises(FileNotFoundError):
        logstats.sync_log(_db())


def test_log_range_stats_empty():
    stats = logstats.get_range_stats(_db(), 7)
    assert stats["pv"] == 0
    assert stats["uv"] == 0
    assert stats["avg_pv"] == 0
    assert stats["top_pages"] == []
    assert stats["top_refs"] == []
    assert stats["top_countries"] == []
    assert len(stats["series"]) == 7


def test_log_range_stats_sums_across_days(monkeypatch, tmp_path):
    log_file = tmp_path / "gnker-access.log"
    monkeypatch.setattr(settings, "visitor_log_path", str(log_file))
    db = _db()
    today = datetime.now(SH)
    yesterday = today - timedelta(days=1)
    _write_log(log_file, [
        _log_line(path="/", when=today),
        _log_line(path="/", when=today),
        _log_line(path="/", when=yesterday),
    ])
    assert logstats.sync_log(db)["pv"] == 3
    stats = logstats.get_range_stats(db, 7)
    assert stats["top_pages"] == [{"path": "/", "pv": 3}]
    assert stats["avg_pv"] == pytest.approx(3 / 7, abs=0.05)


# ---------------------------------------------------------------------
# GA4 / GSC credential + cache sync
# ---------------------------------------------------------------------

def test_ga4_sync_credentials_roundtrip():
    db = _db()
    assert not ga4_sync.is_connected(db)
    assert ga4_sync.get_credentials(db) == {}
    ga4_sync.save_credentials(db, "rieltechnology@gmail.com", "refresh-xyz", "123456789")
    assert ga4_sync.is_connected(db)
    creds = ga4_sync.get_credentials(db)
    assert creds["email"] == "rieltechnology@gmail.com"
    assert creds["refresh_token"] == "refresh-xyz"
    assert creds["property_id"] == "123456789"
    # Stored encrypted, never plaintext.
    row = db.get(VisitorAccount, "ga4")
    assert row.refresh_token_encrypted != "refresh-xyz"
    ga4_sync.clear_credentials(db)
    assert not ga4_sync.is_connected(db)
    assert db.get(VisitorAccount, "ga4") is None


def test_gsc_sync_credentials_roundtrip():
    db = _db()
    assert not gsc_sync.is_connected(db)
    gsc_sync.save_credentials(db, "rieltechnology@gmail.com", "refresh-abc", "https://www.gnker.com/")
    assert gsc_sync.is_connected(db)
    assert gsc_sync.get_credentials(db)["site_url"] == "https://www.gnker.com/"
    gsc_sync.clear_credentials(db)
    assert not gsc_sync.is_connected(db)


def test_ga4_sync_uses_fresh_cache_without_api_call(monkeypatch):
    db = _db()
    ga4_sync.save_credentials(db, "a@example.com", "rt", "123")
    cached = {"days": 7, "totals": {"sessions": 42, "totalUsers": 30, "screenPageViews": 90},
              "daily": [], "sources": [], "countries": [], "landing": []}
    db.add(VisitorCache(key="ga4_report_7d", data_json=json.dumps(cached),
                        fetched_at=datetime.utcnow()))
    db.commit()
    monkeypatch.setattr(ga4_api, "fetch_all", lambda *a: (_ for _ in ()).throw(AssertionError("must not fetch")))
    assert ga4_sync.get_report(db, 7)["totals"]["sessions"] == 42
    assert ga4_sync.get_cached_report(db, 7)["totals"]["sessions"] == 42


def test_ga4_sync_raises_without_property_id(monkeypatch):
    db = _db()
    ga4_sync.save_credentials(db, "a@example.com", "rt", "")
    monkeypatch.setattr(settings, "ga4_property_id", "")
    monkeypatch.setattr(ga4_api, "refresh_access_token", lambda rt: {"access_token": "tok"})
    with pytest.raises(ga4_api.GA4ApiError):
        ga4_sync.get_report(db, 7, force=True)


def test_ga4_sync_fetch_and_cache(monkeypatch):
    db = _db()
    ga4_sync.save_credentials(db, "a@example.com", "rt", "123")
    monkeypatch.setattr(settings, "ga4_property_id", "123")
    monkeypatch.setattr(ga4_api, "refresh_access_token", lambda rt: {"access_token": "tok"})
    monkeypatch.setattr(httpx, "post", _fake_ga4_post([]))
    data = ga4_sync.get_report(db, 7, force=True)
    assert data["totals"]["sessions"] == 22
    assert "fetched_at" in data
    row = db.get(VisitorCache, "ga4_report_7d")
    assert row is not None
    assert json.loads(row.data_json)["totals"]["sessions"] == 22


def test_gsc_sync_fetch_and_cache(monkeypatch):
    db = _db()
    gsc_sync.save_credentials(db, "a@example.com", "rt", "https://www.gnker.com/")
    monkeypatch.setattr(gsc_api, "refresh_access_token", lambda rt: {"access_token": "tok"})
    monkeypatch.setattr(httpx, "post", _fake_gsc_post([]))
    data = gsc_sync.get_report(db, force=True)
    assert data["totals"]["clicks"] == 9
    row = db.get(VisitorCache, "gsc_report_28d")
    assert row is not None
    assert json.loads(row.data_json)["totals"]["clicks"] == 9


def test_gsc_sync_fetch_and_cache_per_range(monkeypatch):
    db = _db()
    gsc_sync.save_credentials(db, "a@example.com", "rt", "https://www.gnker.com/")
    monkeypatch.setattr(gsc_api, "refresh_access_token", lambda rt: {"access_token": "tok"})
    monkeypatch.setattr(httpx, "post", _fake_gsc_post([]))
    data = gsc_sync.get_report(db, 7, force=True)
    assert data["days"] == 7
    assert data["totals"]["clicks"] == 9
    row = db.get(VisitorCache, "gsc_report_7d")
    assert row is not None
    assert json.loads(row.data_json)["totals"]["clicks"] == 9
    # The default-range row is untouched by a 7-day fetch.
    assert db.get(VisitorCache, "gsc_report_28d") is None


# ---------------------------------------------------------------------
# /visitors page
# ---------------------------------------------------------------------

def test_visitors_page_unconnected_states(client):
    resp = client.get("/visitors")
    assert resp.status_code == 200
    assert "还没连接 GA4" in resp.text
    assert "还没连接 Search Console" in resp.text
    assert "日志还没接通" in resp.text
    assert "访客统计" in resp.text
    # Range tabs and the GA4 connect button are present.
    assert "range_=7d" in resp.text
    assert "/visitors/ga4/connect" in resp.text
    assert "/visitors/gsc/connect" in resp.text


def test_visitors_page_non_admin_forbidden():
    resp = _member_client().get("/visitors")
    assert resp.status_code == 403


def test_visitors_page_with_seeded_data(client, monkeypatch, tmp_path):
    log_file = tmp_path / "gnker-access.log"
    monkeypatch.setattr(settings, "visitor_log_path", str(log_file))
    now = datetime.now(SH)
    _write_log(log_file, [
        _log_line(ip="203.0.113.10", path="/", when=now),
        _log_line(ip="203.0.113.11", path="/products/k400", referer="-", when=now),
    ])
    db = _db()
    # Seed fresh GA4 + GSC caches so the page renders reports without
    # any live API call.
    ga4_report = {"days": 7,
                  "totals": {"sessions": 22, "totalUsers": 17, "screenPageViews": 55},
                  "daily": [{"date": "2026-11-30", "sessions": 12, "totalUsers": 9,
                             "screenPageViews": 30}],
                  "sources": [{"source": "google", "medium": "organic", "sessions": 15}],
                  "countries": [{"country": "United States", "sessions": 12}],
                  "landing": [{"page": "/", "sessions": 18}],
                  "fetched_at": datetime.utcnow().isoformat()}
    gsc_report = {"days": 7, "start_date": "2026-11-24", "end_date": "2026-11-30",
                  "totals": {"clicks": 7, "impressions": 200, "ctr": 0.035,
                             "avg_position": 7.6},
                  "queries": [{"query": "remote for slides", "clicks": 5,
                               "impressions": 120, "ctr": 0.0417, "position": 6.6}],
                  "pages": [{"page": "https://www.gnker.com/", "clicks": 6,
                             "impressions": 150, "ctr": 0.04, "position": 7.0}],
                  "countries": [{"country": "USA", "country_name": "美国", "clicks": 4,
                                 "impressions": 100}],
                  "devices": [{"device": "桌面", "clicks": 5, "impressions": 130}]}
    ga4_sync.save_credentials(db, "rieltechnology@gmail.com", "rt", "123")
    gsc_sync.save_credentials(db, "rieltechnology@gmail.com", "rt", "https://www.gnker.com/")
    db.add(VisitorCache(key="ga4_report_7d", data_json=json.dumps(ga4_report),
                        fetched_at=datetime.utcnow()))
    db.add(VisitorCache(key="gsc_report_7d", data_json=json.dumps(gsc_report),
                        fetched_at=datetime.utcnow()))
    db.commit()
    resp = client.get("/visitors")
    assert resp.status_code == 200
    assert "rieltechnology@gmail.com" in resp.text
    assert "remote for slides" in resp.text
    assert "/products/k400" in resp.text
    # GA4 KPI values render.
    assert ">55<" in resp.text or "55" in resp.text
    assert "ga4Chart" in resp.text
    assert "logChart" in resp.text


def test_visitors_connect_without_oauth_config(client, monkeypatch):
    monkeypatch.setattr(settings, "google_client_id", "")
    monkeypatch.setattr(settings, "google_client_secret", "")
    for path in ("/visitors/ga4/connect", "/visitors/gsc/connect"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/visitors?error=")


def test_visitors_callbacks_reject_bad_state(client):
    for path in ("/auth/google/ga4/callback", "/auth/google/gsc/callback"):
        resp = client.get(f"{path}?code=code-123&state=bogus", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/visitors"


def test_visitors_ga4_callback_happy_path(client, monkeypatch):
    from app.routers.visitors import _oauth_state
    from app.services.sessions import COOKIE_NAME

    state = _oauth_state()
    client.cookies.set("ga4_oauth_state", state)
    monkeypatch.setattr(settings, "google_client_id", "cid")
    monkeypatch.setattr(settings, "google_client_secret", "csecret")
    monkeypatch.setattr(settings, "ga4_property_id", "123456789")
    monkeypatch.setattr(
        ga4_api, "exchange_code",
        lambda code: {"access_token": "tok", "refresh_token": "refresh-xyz",
                      "expires_at": 9999999999},
    )
    monkeypatch.setattr(ga4_api, "get_token_email", lambda tok: "rieltechnology@gmail.com")
    resp = client.get(
        f"/auth/google/ga4/callback?code=code-123&state={state}",
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/visitors?ok=")
    db = _db()
    assert ga4_sync.is_connected(db)
    assert ga4_sync.get_credentials(db)["email"] == "rieltechnology@gmail.com"
    # The page now shows the connected state, not the "not connected" one.
    assert "还没连接 GA4" not in client.get("/visitors").text


def test_visitors_ga4_callback_rejects_wrong_account(client, monkeypatch):
    from app.routers.visitors import _oauth_state

    state = _oauth_state()
    client.cookies.set("ga4_oauth_state", state)
    monkeypatch.setattr(settings, "google_client_id", "cid")
    monkeypatch.setattr(settings, "google_client_secret", "csecret")
    monkeypatch.setattr(
        ga4_api, "exchange_code",
        lambda code: {"access_token": "tok", "refresh_token": "refresh-xyz",
                      "expires_at": 9999999999},
    )
    monkeypatch.setattr(ga4_api, "get_token_email", lambda tok: "someone-else@example.com")
    resp = client.get(
        f"/auth/google/ga4/callback?code=code-123&state={state}",
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/visitors?error=")
    assert not ga4_sync.is_connected(_db())


def test_visitors_ga4_callback_no_refresh_token(client, monkeypatch):
    from app.routers.visitors import _oauth_state

    state = _oauth_state()
    client.cookies.set("ga4_oauth_state", state)
    monkeypatch.setattr(
        ga4_api, "exchange_code",
        lambda code: {"access_token": "tok", "refresh_token": "",
                      "expires_at": 9999999999},
    )
    resp = client.get(
        f"/auth/google/ga4/callback?code=code-123&state={state}",
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/visitors?error=")
    assert not ga4_sync.is_connected(_db())


def test_visitors_disconnect_and_sync_when_unconnected(client):
    resp = client.post("/visitors/ga4/disconnect", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/visitors"
    resp = client.post("/visitors/gsc/disconnect", follow_redirects=False)
    assert resp.status_code == 303
    resp = client.post("/visitors/sync", data={"range_": "7d"}, follow_redirects=False)
    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]
    resp = client.post("/visitors/ga4/refresh", data={"range_": "7d"}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/visitors"
