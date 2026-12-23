"""Google Trends client + metrics + SVG chart for the Trends panel.

Port of the WordPress Trends Panel plugin (trends-panel/): Google
Trends has no official API, so this uses the same unofficial
endpoints as the open-source pytrends project:
``/trends/api/explore``, then
``/trends/api/widgetdata/{multiline, relatedsearches, comparedgeo}``.

Method, verified live 2026-12-03 (see the probe in the PR
description):
- A plain ``explore`` call with no cookie is answered HTTP 429.
  Fetch the Trends homepage first for a ``NID`` cookie (cached ~6h),
  send a browser-like User-Agent + Referer, and pace requests
  1–2s apart; on a 429, refresh the cookie and retry once.
- Responses carry a ``)]}',`` XSSI prefix — strip the first line
  before parsing the JSON.
- Only ``trends.google.com`` is ever contacted. No API key, no paid
  backend, no tracking, no external CDN.

Pure functions (average_index / growth_metrics / estimate_volume /
format_change / parse_keywords / resolve_anchor / build_csv /
svg_multi_line_chart) do no I/O, so they are unit-testable offline;
only :class:`TrendsClient` touches the network.
"""

import csv
import html
import io
import json
import logging
import threading
import time
import urllib.parse

import httpx

logger = logging.getLogger(__name__)

BASE = "https://trends.google.com"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
# NID cookie and query-result caches live ~6h, same as the WP plugin.
COOKIE_TTL_SECONDS = 6 * 3600
RESULT_TTL_SECONDS = 6 * 3600
REQUEST_TIMEOUT_SECONDS = 25.0
MAX_KEYWORDS = 5

# Chart colours, one per comparison term (max 5).
SERIES_COLORS = ["#0F766E", "#2563EB", "#DC2626", "#D97706", "#7C3AED"]

GEO_OPTIONS = {
    "": "全球",
    "US": "美国",
    "GB": "英国",
    "DE": "德国",
    "FR": "法国",
    "JP": "日本",
    "CA": "加拿大",
    "AU": "澳大利亚",
    "CN": "中国",
    "HK": "香港",
    "TW": "台湾",
    "IN": "印度",
    "BR": "巴西",
}

TIME_OPTIONS = {
    "today 12-m": "过去 12 个月",
    "today 5-y": "过去 5 年",
    "today 3-m": "过去 90 天",
    "today 1-m": "过去 30 天",
    "now 7-d": "过去 7 天",
}

CATEGORY_OPTIONS = {
    0: "全部分类",
    33: "宠物和动物",
    38: "购物",
    14: "电脑和电子产品",
    13: "商业和工业",
    20: "健康",
    39: "运动",
    18: "食品和饮料",
    23: "家居和园艺",
    42: "旅游",
    19: "游戏",
    5: "汽车",
}


class TrendsError(Exception):
    """A user-facing Trends failure; the message is already in Chinese."""


def parse_trends_json(body):
    """Strip the ``)]}',`` XSSI prefix and parse the JSON body."""
    if isinstance(body, bytes):
        text = body.decode("utf-8", "replace")
    else:
        text = body
    if text.startswith(")]}"):
        newline = text.find("\n")
        text = text[newline + 1:] if newline != -1 else text[5:]
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def parse_keywords(raw):
    """Split a free-text keyword field (one per line or comma-separated),
    clean it, de-duplicate, keep at most 5. Returns a list of strings."""
    keywords = []
    for piece in (raw or "").replace("，", ",").replace("、", ",").split(","):
        for line in piece.splitlines():
            kw = line.strip()
            if kw and kw not in keywords:
                keywords.append(kw)
    return keywords[:MAX_KEYWORDS]


def average_index(timeline, index):
    """Mean 0–100 index of one keyword over the timeline (data points
    only); 0 when there is no data point."""
    total = 0
    count = 0
    for point in timeline or []:
        values = point.get("values") or []
        has_data = point.get("has_data") or []
        if index >= len(values):
            continue
        if index < len(has_data) and not has_data[index]:
            continue
        total += int(values[index])
        count += 1
    return total / count if count else 0.0


def growth_metrics(timeline, index, resolution):
    """Peak (+ date), average index, recent 4-point change and YoY change
    for one keyword. Changes are percentages rounded to 1 decimal;
    uncomputable ones are None (rendered as '—')."""
    vals = []
    for point in timeline or []:
        values = point.get("values") or []
        has_data = point.get("has_data") or []
        if index >= len(values):
            continue
        if index < len(has_data) and not has_data[index]:
            continue
        vals.append(
            {"label": str(point.get("label") or ""), "value": int(values[index])}
        )
    result = {
        "peak": None,
        "peak_date": "",
        "avg": None,
        "recent_change": None,
        "yoy": None,
    }
    count = len(vals)
    if count == 0:
        return result
    peak = max(vals, key=lambda v: v["value"])
    result["peak"] = peak["value"]
    result["peak_date"] = peak["label"]
    result["avg"] = round(sum(v["value"] for v in vals) / count, 1)
    # Recent change: mean of the last 4 points vs the 4 before them.
    if count >= 8:
        recent_avg = sum(v["value"] for v in vals[-4:]) / 4
        prev_avg = sum(v["value"] for v in vals[-8:-4]) / 4
        if prev_avg > 0:
            result["recent_change"] = round(
                (recent_avg - prev_avg) / prev_avg * 100, 1
            )
    # YoY: step back by the resolution's period (WEEK 52, MONTH 12,
    # DAY 365).
    steps = {"WEEK": 52, "MONTH": 12, "DAY": 365}.get(resolution or "", 0)
    if steps > 0 and count > steps:
        now = vals[count - 1]["value"]
        ago = vals[count - 1 - steps]["value"]
        if ago > 0:
            result["yoy"] = round((now - ago) / ago * 100, 1)
    return result


def estimate_volume(anchor_volume, term_avg, anchor_avg):
    """Anchor method: all terms in one request share the same 0–100
    scale, so a term's average index is proportional to its real
    search volume. Estimated volume = anchor volume × (term avg ÷
    anchor avg). None when the anchor average index is 0."""
    if anchor_avg <= 0 or term_avg < 0:
        return None
    return int(round(anchor_volume * term_avg / anchor_avg))


def format_change(value):
    """Percentage change with an explicit sign; None renders as '—'."""
    if value is None:
        return "—"
    sign = "+" if value > 0 else ""
    return f"{sign}{value}%"


def resolve_anchor(keywords, anchor_keyword, anchor_volume):
    """Apply the anchor rule (same as the WP plugin): the anchor term
    occupies 1 of the 5 comparison slots. Returns
    (query_keywords, anchor_index, error). ``anchor_index`` is None
    when no anchor is configured; ``error`` is a Chinese message or
    None."""
    anchor_keyword = (anchor_keyword or "").strip()
    anchor_set = bool(anchor_keyword and anchor_volume and anchor_volume > 0)
    if not anchor_set:
        return list(keywords), None, None
    if anchor_keyword in keywords:
        return list(keywords), keywords.index(anchor_keyword), None
    if len(keywords) >= MAX_KEYWORDS:
        return (
            list(keywords),
            None,
            f"锚点关键词“{anchor_keyword}”占 1 个对比位，"
            "请把关键词减到 4 个以内，或把锚点词本身加入关键词。",
        )
    query_keywords = list(keywords) + [anchor_keyword]
    return query_keywords, len(query_keywords) - 1, None


def build_csv(data):
    """Time series + related Top/Rising + regions as one CSV text."""
    from app.services.security_guards import sanitize_spreadsheet_row

    out = io.StringIO(newline="")
    _writer = csv.writer(out)

    class _SafeWriter:
        # Formula-injection guard on every row (keywords / related
        # queries are user- and Google-controlled strings).
        def writerow(self, row):
            _writer.writerow(sanitize_spreadsheet_row(row))

    writer = _SafeWriter()
    keywords = data.get("keywords") or []
    writer.writerow(["日期"] + keywords)
    for point in data.get("timeline") or []:
        values = point.get("values") or []
        row = [point.get("label", "")]
        for i in range(len(keywords)):
            row.append(values[i] if i < len(values) else "")
        writer.writerow(row)
    writer.writerow([])
    writer.writerow(["相关搜索 · 热门", "指数"])
    for item in data.get("related_top") or []:
        writer.writerow([item.get("query", ""), item.get("value", 0)])
    writer.writerow([])
    writer.writerow(["相关搜索 · 上升", "指数", "变化"])
    for item in data.get("related_rising") or []:
        writer.writerow(
            [item.get("query", ""), item.get("value", 0), item.get("formatted", "")]
        )
    writer.writerow([])
    writer.writerow(["地区分布", "地区代码", "指数"])
    for region in data.get("regions") or []:
        writer.writerow(
            [region.get("name", ""), region.get("code", ""), region.get("value", 0)]
        )
    return out.getvalue()


def svg_multi_line_chart(timeline, keywords, width=780, height=300):
    """Server-rendered SVG line chart: one polyline per keyword on the
    fixed 0–100 Trends scale. No JavaScript, no external dependency.
    Returns an empty string when there is nothing to draw."""
    if not timeline or not keywords:
        return ""
    count = len(timeline)
    pad_left, pad_right, pad_top, pad_bottom = 36, 10, 12, 28
    inner_w = width - pad_left - pad_right
    inner_h = height - pad_top - pad_bottom

    def x(i):
        return pad_left + (inner_w * i / (count - 1) if count > 1 else inner_w / 2)

    def y(value):
        clamped = max(0, min(100, int(value)))
        return pad_top + inner_h - (inner_h * clamped / 100)

    parts = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="auto" '
        'role="img" aria-label="兴趣变化曲线">'
    ]
    for level in (0, 25, 50, 75, 100):
        gy = y(level)
        parts.append(
            f'<line x1="{pad_left}" y1="{gy:.1f}" x2="{width - pad_right}" '
            f'y2="{gy:.1f}" stroke="#EEF1F4" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{pad_left - 6}" y="{gy + 4:.1f}" font-size="11" '
            f'fill="#9AA3AD" text-anchor="end">{level}</text>'
        )
    step = max(1, count // 8)
    for i, point in enumerate(timeline):
        if i % step == 0 or i == count - 1:
            label = html.escape(str(point.get("axis") or point.get("label") or ""))
            parts.append(
                f'<text x="{x(i):.1f}" y="{height - 8}" font-size="11" '
                f'fill="#9AA3AD" text-anchor="middle">{label}</text>'
            )
    for series_index, keyword in enumerate(keywords):
        color = SERIES_COLORS[series_index % len(SERIES_COLORS)]
        points = []
        for i, point in enumerate(timeline):
            values = point.get("values") or []
            if series_index >= len(values):
                continue
            points.append((x(i), y(values[series_index])))
        if not points:
            continue
        line = " ".join(f"{px:.1f},{py:.1f}" for px, py in points)
        parts.append(
            f'<polyline points="{line}" fill="none" stroke="{color}" '
            'stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>'
        )
        # Dots with native tooltips; skipped on very long series so
        # the SVG stays small.
        if count <= 80:
            label = html.escape(str(keyword))
            for i, (px, py) in enumerate(points):
                values = timeline[i].get("values") or []
                value = values[series_index] if series_index < len(values) else 0
                axis = html.escape(
                    str(timeline[i].get("axis") or timeline[i].get("label") or "")
                )
                parts.append(
                    f'<circle cx="{px:.1f}" cy="{py:.1f}" r="3.5" fill="#fff" '
                    f'stroke="{color}" stroke-width="2">'
                    f"<title>{label} · {axis}：{value}</title></circle>"
                )
    parts.append("</svg>")
    return "".join(parts)


class TrendsClient:
    """Stateful Trends client: NID cookie + 6h result cache.

    One module-level instance (``trends_client``) is shared by the
    router so the cookie and the result cache survive across requests
    in the same worker process.
    """

    def __init__(self):
        self._cookie = ""
        self._cookie_fetched_at = 0.0
        self._cache = {}
        self._lock = threading.Lock()

    # ---- cookie ----

    def ensure_cookie(self, force=False):
        """Return the NID cookie string, fetching the Trends homepage
        first when there is none cached (or when ``force`` is set)."""
        now = time.monotonic()
        with self._lock:
            if (
                not force
                and self._cookie
                and now - self._cookie_fetched_at < COOKIE_TTL_SECONDS
            ):
                return self._cookie
        cookie = ""
        try:
            with httpx.Client(
                timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=True
            ) as client:
                resp = client.get(
                    f"{BASE}/trends/?geo=US&hl=en-US",
                    headers={
                        "User-Agent": USER_AGENT,
                        "Accept-Language": "en-US,en;q=0.9",
                    },
                )
            parts = []
            for name, value in resp.cookies.items():
                parts.append(f"{name}={value}")
            cookie = "; ".join(parts)
        except Exception as exc:  # noqa: BLE001 — cookie fetch is best-effort
            logger.warning("Trends cookie fetch failed: %s", exc)
        with self._lock:
            self._cookie = cookie
            self._cookie_fetched_at = now
        return cookie

    # ---- low-level GET ----

    def _headers(self):
        headers = {
            "User-Agent": USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://trends.google.com/trends/explore",
        }
        cookie = self.ensure_cookie()
        if cookie:
            headers["Cookie"] = cookie
        return headers

    def _get_json(self, url):
        """GET + parse the XSSI-prefixed JSON. On HTTP 429, refresh the
        cookie and retry once. Any other failure raises TrendsError
        with a Chinese message."""
        try:
            with httpx.Client(
                timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=True
            ) as client:
                resp = client.get(url, headers=self._headers())
        except Exception:
            raise TrendsError("无法连接到 Google Trends，请检查服务器网络后重试。")
        if resp.status_code == 429:
            self.ensure_cookie(force=True)
            try:
                with httpx.Client(
                    timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=True
                ) as client:
                    resp = client.get(url, headers=self._headers())
            except Exception:
                raise TrendsError("无法连接到 Google Trends，请检查服务器网络后重试。")
        if resp.status_code != 200:
            raise TrendsError(self._friendly_http_message(resp.status_code))
        data = parse_trends_json(resp.content)
        if data is None:
            raise TrendsError("Google Trends 返回的数据无法解析，请稍后再试。")
        return data

    @staticmethod
    def _friendly_http_message(code):
        if code == 429:
            return "Google Trends 暂时拒绝了请求（HTTP 429，请求过于频繁），请等几分钟再试。"
        if code == 403:
            return "Google Trends 拒绝了访问（HTTP 403），可能是服务器 IP 被限制，请稍后再试。"
        if code == 0:
            return "无法连接到 Google Trends，请检查服务器网络。"
        return f"Google Trends 返回异常状态（HTTP {code}），请稍后再试。"

    # ---- API calls ----

    def explore(self, keywords, geo, time_range, category):
        req = {
            "comparisonItem": [
                {"keyword": kw, "geo": geo, "time": time_range} for kw in keywords
            ],
            "category": int(category),
            "property": "",
        }
        url = (
            f"{BASE}/trends/api/explore?hl=zh-CN&tz=480&req="
            + urllib.parse.quote(json.dumps(req), safe="")
        )
        return self._get_json(url)

    def _widgetdata(self, path, widget):
        url = (
            f"{BASE}/trends/api/widgetdata/{path}?req="
            + urllib.parse.quote(json.dumps(widget["request"]), safe="")
            + f"&token={urllib.parse.quote(widget['token'], safe='')}&tz=480"
        )
        return self._get_json(url)

    def fetch_all(self, keywords, geo, time_range, category):
        """Fetch timeline + related queries + regions for up to 5
        keywords. Raises TrendsError on failure."""
        explore = self.explore(keywords, geo, time_range, category)
        widgets = {}
        for widget in explore.get("widgets") or []:
            if widget.get("id"):
                widgets[widget["id"]] = widget
        result = {
            "keywords": list(keywords),
            "timeline": [],
            "resolution": "",
            "related_top": [],
            "related_rising": [],
            "regions": [],
        }
        if "TIMESERIES" not in widgets:
            raise TrendsError(
                "Google Trends 没有返回兴趣曲线数据，该词可能搜索量过低或暂无数据。"
            )
        time.sleep(2)  # Pace requests: rapid calls are answered 429.
        multi = self._widgetdata("multiline", widgets["TIMESERIES"])
        for point in (multi.get("default") or {}).get("timelineData") or []:
            result["timeline"].append(
                {
                    "time": str(point.get("time") or ""),
                    "label": str(point.get("formattedTime") or ""),
                    "axis": str(point.get("formattedAxisTime") or ""),
                    "values": [int(v) for v in (point.get("value") or [])],
                    "has_data": [bool(v) for v in (point.get("hasData") or [])],
                    "partial": bool(point.get("isPartial")),
                }
            )
        result["resolution"] = str(
            (widgets["TIMESERIES"].get("request") or {}).get("resolution") or ""
        )
        # Related queries: best-effort — a failure here must not fail
        # the whole page.
        if "RELATED_QUERIES" in widgets:
            time.sleep(1)
            try:
                rel = self._widgetdata("relatedsearches", widgets["RELATED_QUERIES"])
                ranked = (rel.get("default") or {}).get("rankedList") or []
                if len(ranked) > 0:
                    for item in ranked[0].get("rankedKeyword") or []:
                        result["related_top"].append(
                            {
                                "query": str(item.get("query") or ""),
                                "value": int(item.get("value") or 0),
                            }
                        )
                if len(ranked) > 1:
                    for item in ranked[1].get("rankedKeyword") or []:
                        result["related_rising"].append(
                            {
                                "query": str(item.get("query") or ""),
                                "value": int(item.get("value") or 0),
                                "formatted": str(item.get("formattedValue") or ""),
                            }
                        )
            except TrendsError as exc:
                logger.warning("Trends related queries failed: %s", exc)
        # Regions: best-effort, same as related queries.
        if "GEO_MAP" in widgets:
            time.sleep(1)
            try:
                geo_data = self._widgetdata("comparedgeo", widgets["GEO_MAP"])
                regions = []
                for entry in (geo_data.get("default") or {}).get("geoMapData") or []:
                    values = entry.get("value") or []
                    has_data = entry.get("hasData") or []
                    value = int(values[0]) if values else 0
                    if (not has_data or not has_data[0]) or value <= 0:
                        continue
                    regions.append(
                        {
                            "code": str(entry.get("geoCode") or ""),
                            "name": str(entry.get("geoName") or ""),
                            "value": value,
                        }
                    )
                regions.sort(key=lambda r: r["value"], reverse=True)
                result["regions"] = regions[:15]
            except TrendsError as exc:
                logger.warning("Trends regions failed: %s", exc)
        return result

    def test_connection(self):
        """One explore call with a fixed keyword. Returns
        {"ok", "status", "message"} and never raises."""
        self.ensure_cookie(force=True)
        try:
            self.explore(["Google"], "", "today 12-m", 0)
            return {
                "ok": True,
                "status": 200,
                "message": "连接正常（HTTP 200），已拿到 Google Trends 数据。",
            }
        except TrendsError as exc:
            return {"ok": False, "status": 0, "message": f"连接失败：{exc}"}
        except Exception as exc:  # noqa: BLE001 — test must never crash
            return {"ok": False, "status": 0, "message": f"连接失败：{exc}"}

    # ---- cache ----

    def fetch_cached(self, keywords, geo, time_range, category, force=False):
        """fetch_all with a 6h in-process cache keyed by the query.
        Returns (data, cached_bool)."""
        key = (tuple(keywords), geo, time_range, int(category))
        now = time.monotonic()
        if not force:
            with self._lock:
                entry = self._cache.get(key)
            if entry and now - entry[0] < RESULT_TTL_SECONDS:
                return entry[1], True
        data = self.fetch_all(keywords, geo, time_range, category)
        with self._lock:
            self._cache[key] = (now, data)
        return data, False

    def clear_cache(self):
        with self._lock:
            self._cache.clear()


trends_client = TrendsClient()
