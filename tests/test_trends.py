"""Trends panel tests: pure helpers (offline) + page routes with a
stubbed Trends client (no network — the live API is exercised only
by the standalone probe, not by the test suite)."""

import pytest

from app.services import trends as trends_svc
from app.services.trends import (
    average_index,
    build_csv,
    estimate_volume,
    format_change,
    growth_metrics,
    parse_keywords,
    resolve_anchor,
    svg_multi_line_chart,
)


def _timeline(values_list, labels=None):
    """values_list: list of per-point value lists."""
    timeline = []
    for i, values in enumerate(values_list):
        label = labels[i] if labels else f"2025-{i + 1:02d}"
        timeline.append(
            {
                "time": str(1700000000 + i * 604800),
                "label": label,
                "axis": label,
                "values": list(values),
                "has_data": [True] * len(values),
                "partial": False,
            }
        )
    return timeline


def _sample_data():
    return {
        "keywords": ["dog bed", "orthopedic dog bed"],
        "timeline": _timeline([[10 + i, 20 + 2 * i] for i in range(12)]),
        "resolution": "WEEK",
        "related_top": [{"query": "orthopedic dog bed", "value": 100}],
        "related_rising": [
            {"query": "reddy dog bed", "value": 100, "formatted": "Breakout"}
        ],
        "regions": [{"code": "AU", "name": "澳大利亚", "value": 100}],
    }


class _FakeClient:
    """Stub for trends_svc.trends_client: returns canned data."""

    def __init__(self, data):
        self.data = data
        self.calls = []

    def fetch_cached(self, keywords, geo, time, category, force=False):
        self.calls.append((keywords, geo, time, category, force))
        # The real API echoes the comparison items in request order,
        # so the stub does the same (columns follow the request order).
        data = dict(self.data)
        data["keywords"] = list(keywords)
        return data, False

    def test_connection(self):
        return {
            "ok": True,
            "status": 200,
            "message": "连接正常（HTTP 200），已拿到 Google Trends 数据。",
        }


# ---- pure helpers ----


def test_parse_keywords_splits_lines_and_commas_and_dedupes():
    assert parse_keywords("dog bed\northopedic dog bed, dog bed") == [
        "dog bed",
        "orthopedic dog bed",
    ]
    assert parse_keywords("  , , ") == []
    assert parse_keywords("a，b、c") == ["a", "b", "c"]


def test_parse_keywords_caps_at_five():
    assert parse_keywords("a,b,c,d,e,f,g") == ["a", "b", "c", "d", "e"]


def test_average_index_skips_no_data_points():
    timeline = _timeline([[10, 20], [30, 40]])
    timeline[1]["has_data"] = [False, True]
    assert average_index(timeline, 0) == 10.0
    assert average_index(timeline, 1) == 30.0
    assert average_index([], 0) == 0.0


def test_growth_metrics_peak_avg_recent_and_yoy():
    # 60 weekly points: values 10..69 — every metric computable.
    timeline = _timeline([[10 + i] for i in range(60)])
    metrics = growth_metrics(timeline, 0, "WEEK")
    assert metrics["peak"] == 69
    assert metrics["peak_date"] == "2025-60"
    assert metrics["avg"] == 39.5
    assert metrics["recent_change"] == pytest.approx(6.3)
    assert metrics["yoy"] == pytest.approx(305.9)


def test_growth_metrics_uncomputable_changes_are_none():
    # 7 points: no recent change (needs >= 8) and no YoY (needs > 52).
    timeline = _timeline([[10 + i] for i in range(7)])
    metrics = growth_metrics(timeline, 0, "WEEK")
    assert metrics["peak"] == 16
    assert metrics["recent_change"] is None
    assert metrics["yoy"] is None
    assert growth_metrics([], 0, "WEEK")["peak"] is None


def test_estimate_volume_and_zero_anchor():
    assert estimate_volume(10000, 50.0, 25.0) == 20000
    assert estimate_volume(10000, 50.0, 0) is None


def test_format_change():
    assert format_change(None) == "—"
    assert format_change(7.1) == "+7.1%"
    assert format_change(-3.0) == "-3.0%"
    assert format_change(0) == "0%"


def test_resolve_anchor_no_anchor():
    keywords, anchor_index, error = resolve_anchor(["a", "b"], "", 0)
    assert (keywords, anchor_index, error) == (["a", "b"], None, None)


def test_resolve_anchor_in_keywords_and_appended():
    _, anchor_index, _ = resolve_anchor(["a", "dog bed"], "dog bed", 10000)
    assert anchor_index == 1
    keywords, anchor_index, _ = resolve_anchor(["a"], "dog bed", 10000)
    assert keywords == ["a", "dog bed"] and anchor_index == 1


def test_resolve_anchor_five_keywords_is_an_error():
    _, _, error = resolve_anchor(["a", "b", "c", "d", "e"], "dog bed", 10000)
    assert error and "占 1 个对比位" in error


def test_build_csv_sections():
    text = build_csv(_sample_data())
    assert text.splitlines()[0] == "日期,dog bed,orthopedic dog bed"
    assert "相关搜索 · 热门" in text
    assert "orthopedic dog bed,100" in text
    assert "相关搜索 · 上升" in text
    assert "reddy dog bed,100,Breakout" in text
    assert "地区分布" in text
    assert "澳大利亚,AU,100" in text


def test_svg_chart_has_one_polyline_per_keyword():
    svg = svg_multi_line_chart(_sample_data()["timeline"], ["dog bed", "x"])
    assert svg.startswith("<svg")
    assert svg.count("<polyline") == 2
    assert svg_multi_line_chart([], ["dog bed"]) == ""


# ---- routes (stubbed client, no network) ----


def test_trends_page_renders_without_keywords(client):
    resp = client.get("/trends")
    assert resp.status_code == 200
    assert "趋势面板" in resp.text
    assert 'name="keywords"' in resp.text
    assert "导出 CSV" not in resp.text


def test_trends_page_renders_with_stubbed_data(client, monkeypatch):
    monkeypatch.setattr(trends_svc, "trends_client", _FakeClient(_sample_data()))
    resp = client.get("/trends?keywords=dog+bed&geo=&time=today+12-m&category=0")
    assert resp.status_code == 200
    assert "dog bed" in resp.text
    assert "orthopedic dog bed" in resp.text
    assert "<svg" in resp.text
    assert "相关搜索 · 热门" in resp.text
    assert "地区分布" in resp.text
    assert "导出 CSV" in resp.text
    assert "澳大利亚" in resp.text


def test_trends_page_invalid_selector_values_fall_back(client, monkeypatch):
    fake = _FakeClient(_sample_data())
    monkeypatch.setattr(trends_svc, "trends_client", fake)
    resp = client.get("/trends?keywords=dog+bed&geo=XX&time=bogus&category=999")
    assert resp.status_code == 200
    assert fake.calls[0][1:] == ("", "today 12-m", 0, False)


def test_trends_page_anchor_full_returns_error(client, monkeypatch):
    monkeypatch.setattr(trends_svc, "trends_client", _FakeClient(_sample_data()))
    from app.config import settings

    monkeypatch.setattr(settings, "trends_anchor_keyword", "dog bed")
    monkeypatch.setattr(settings, "trends_anchor_monthly_searches", 10000)
    resp = client.get("/trends?keywords=a,b,c,d,e")
    assert resp.status_code == 200
    assert "占 1 个对比位" in resp.text


def test_trends_export_csv(client, monkeypatch):
    monkeypatch.setattr(trends_svc, "trends_client", _FakeClient(_sample_data()))
    resp = client.get("/trends/export?keywords=dog+bed,orthopedic+dog+bed")
    assert resp.status_code == 200
    assert "text/csv" in resp.headers["content-type"]
    assert resp.text.splitlines()[0] == "日期,dog bed,orthopedic dog bed"


def test_trends_export_without_keywords_is_502(client):
    resp = client.get("/trends/export")
    assert resp.status_code == 502


def test_trends_test_endpoint(client, monkeypatch):
    monkeypatch.setattr(trends_svc, "trends_client", _FakeClient(_sample_data()))
    resp = client.get("/trends/test")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert resp.json()["status"] == 200


def test_trends_page_requires_login():
    from fastapi.testclient import TestClient

    from app.main import app

    anon = TestClient(app, raise_server_exceptions=False)
    resp = anon.get("/trends", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/login")


def test_sidebar_contains_trends_link(client):
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    assert 'href="/trends"' in resp.text


def test_fetch_cached_time_param_does_not_shadow_time_module(monkeypatch):
    """Regression (2026-12-07): fetch_cached's `time` argument shadowed
    the time module, so time.monotonic() raised AttributeError and every
    keyword query 500'd. The parameter is now `time_range`."""
    client = trends_svc.TrendsClient()
    calls = []

    def fake_fetch_all(keywords, geo, time, category):
        calls.append((list(keywords), geo, time, category))
        return {"keywords": list(keywords)}

    monkeypatch.setattr(client, "fetch_all", fake_fetch_all)
    data, cached = client.fetch_cached(["presentation clicker"], "", "today 12-m", 0)
    assert data == {"keywords": ["presentation clicker"]}
    assert cached is False
    assert calls == [(["presentation clicker"], "", "today 12-m", 0)]
    # Second call hits the 6h cache without calling fetch_all again.
    data2, cached2 = client.fetch_cached(["presentation clicker"], "", "today 12-m", 0)
    assert data2 == {"keywords": ["presentation clicker"]}
    assert cached2 is True
    assert len(calls) == 1


def test_fetch_all_time_param_does_not_shadow_time_module(monkeypatch):
    """Regression (2026-12-07): fetch_all's `time` argument also shadowed
    the time module, so time.sleep() raised AttributeError once the
    fetch_cached fix let the query reach it. Stub explore/_widgetdata;
    no network. The single sleep(2) before the multiline call runs."""
    client = trends_svc.TrendsClient()
    monkeypatch.setattr(
        client,
        "explore",
        lambda keywords, geo, time, category: {
            "widgets": [
                {"id": "TIMESERIES", "request": {"resolution": "WEEK"}, "token": "t"},
            ]
        },
    )
    monkeypatch.setattr(
        client,
        "_widgetdata",
        lambda path, widget: {
            "default": {
                "timelineData": [
                    {
                        "time": "1700000000",
                        "formattedTime": "2025-01",
                        "formattedAxisTime": "2025-01",
                        "value": [42],
                        "hasData": [True],
                        "isPartial": False,
                    },
                ]
            }
        },
    )
    data = client.fetch_all(["presentation clicker"], "", "today 12-m", 0)
    assert data["keywords"] == ["presentation clicker"]
    assert data["timeline"][0]["values"] == [42]
    assert data["resolution"] == "WEEK"
