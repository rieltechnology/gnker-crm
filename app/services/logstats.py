"""Visitor stats from the Nginx access log for gnker.com (port of the
WagNest admin panel's app/logstats.py).

The log is a dedicated file for www.gnker.com with real visitor IPs
(Cloudflare CF-Connecting-IP is applied in Nginx via
snippets/cloudflare-real-ip.conf) in standard combined format plus a
trailing `` country=XX`` field (Cloudflare country code).

Parsing is incremental: the byte offset (and inode, to spot rotation)
is kept in the visitor_log_state table, so re-parses only read new
lines. There is no background worker — the page syncs on open (same
pattern as the WagNest panel) plus a manual refresh button.

Two deliberate differences from the reference:
- The country group accepts an empty value (``country=`` with nothing
  after it, which happens when a request reaches the origin without
  going through Cloudflare). The reference regex requires two
  uppercase letters and would silently drop the whole line.
- Aggregates are merged with plain ORM reads/writes instead of
  SQLite's ``INSERT ... ON CONFLICT``: the same code runs on the
  production Postgres and on the SQLite test database, with no raw
  SQL and no dialect-specific upsert.
"""

import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    VisitorLogCountry,
    VisitorLogDaily,
    VisitorLogDailyIp,
    VisitorLogPage,
    VisitorLogReferrer,
    VisitorLogState,
)

SH = timezone(timedelta(hours=8))

# Combined log format + optional trailing " country=XX". The country
# value itself is optional (empty when the request did not come through
# Cloudflare) — see the module docstring.
LINE_RE = re.compile(
    r'^(\S+) \S+ \S+ \[([^\]]+)\] "(\S+) (\S+) [^"]*" (\d{3}) \S+ '
    r'"([^"]*)" "([^"]*)"(?: country=([A-Z]{2})?)?\s*$'
)

# Obvious bots / automated clients by User-Agent substring (lowercase).
# Kept in one place; extend here, not at call sites.
BOT_UA_SUBSTRINGS = (
    "googlebot", "bingbot", "baiduspider", "petalbot", "bytespider",
    "claudebot", "gptbot", "yandexbot", "sogou", "exabot", "facebot",
    "ia_archiver", "ahrefsbot", "semrushbot", "dotbot", "mj12bot",
    "applebot", "duckduckbot", "ccbot", "omgilibot", "slurp", "msnbot",
    "teoma", "amazonbot", "meta-externalagent", "twitterbot", "linkedinbot",
    "curl", "wget", "python-httpx", "python-requests", "go-http-client",
    "httpclient", "java/", "libwww", "scrapy", "phantomjs", "headlesschrome",
    "wordpress/",  # wp-cron / update checks (also excluded by path)
)

# Static-asset extensions: not page views.
STATIC_EXTS = {
    ".css", ".js", ".mjs", ".map", ".png", ".jpg", ".jpeg", ".gif", ".svg",
    ".ico", ".webp", ".avif", ".bmp", ".tif", ".tiff", ".woff", ".woff2",
    ".ttf", ".otf", ".eot", ".mp4", ".webm", ".mp3", ".wav", ".ogg",
    ".pdf", ".zip", ".gz", ".xml", ".txt", ".json",
}
EXCLUDE_PREFIXES = ("/wp-json", "/wp-admin", "/wp-includes", "/wp-content")
EXCLUDE_PATHS = {"/wp-cron.php", "/xmlrpc.php", "/wp-login.php", "/favicon.ico"}
INTERNAL_HOSTS = {"gnker.com", "www.gnker.com"}

COUNTRY_NAMES = {
    "US": "美国", "CN": "中国", "GB": "英国", "DE": "德国", "FR": "法国",
    "JP": "日本", "KR": "韩国", "AU": "澳大利亚", "CA": "加拿大",
    "NL": "荷兰", "PL": "波兰", "RU": "俄罗斯", "IN": "印度",
    "BR": "巴西", "IT": "意大利", "ES": "西班牙", "SE": "瑞典",
    "CH": "瑞士", "AT": "奥地利", "BE": "比利时", "NO": "挪威",
    "DK": "丹麦", "FI": "芬兰", "IE": "爱尔兰", "PT": "葡萄牙",
    "NZ": "新西兰", "SG": "新加坡", "MY": "马来西亚", "TH": "泰国",
    "VN": "越南", "ID": "印度尼西亚", "PH": "菲律宾", "MX": "墨西哥",
    "AR": "阿根廷", "CL": "智利", "ZA": "南非", "AE": "阿联酋",
    "IL": "以色列", "TR": "土耳其", "UA": "乌克兰", "CZ": "捷克",
    "HU": "匈牙利", "GR": "希腊", "RO": "罗马尼亚", "HK": "香港",
    "TW": "台湾", "MO": "澳门",
}

_CHUNK = 1024 * 1024


def log_path() -> str:
    """Read at call time (not import time) so tests can point it at a
    fixture file by monkeypatching settings."""
    return settings.visitor_log_path


def _get_state(db: Session, key: str, default: str = "") -> str:
    row = db.get(VisitorLogState, key)
    return row.value if row is not None else default


def _set_state(db: Session, key: str, value: str) -> None:
    row = db.get(VisitorLogState, key)
    if row is None:
        row = VisitorLogState(key=key, value=value)
        db.add(row)
    else:
        row.value = value


def _is_page_view(method, status, path, ua):
    if method != "GET" or status != "200":
        return False
    if path in EXCLUDE_PATHS:
        return False
    if path.startswith(EXCLUDE_PREFIXES):
        return False
    _, dot, ext = path.rpartition(".")
    if dot and ("." + ext.lower()) in STATIC_EXTS:
        return False
    ua_l = (ua or "").lower()
    return not any(b in ua_l for b in BOT_UA_SUBSTRINGS)


def _referrer_domain(referer):
    if not referer or referer == "-":
        return "直接访问"
    try:
        host = (urlparse(referer).hostname or "").lower()
    except Exception:
        return "直接访问"
    if not host:
        return "直接访问"
    if host in INTERNAL_HOSTS:
        return "站内跳转"
    return host[4:] if host.startswith("www.") else host


def _parse_line(line):
    """Return (day, ip, path, referrer_domain, country) for a page view, else None."""
    m = LINE_RE.match(line)
    if not m:
        return None
    ip, dt_s, method, raw_path, status, referer, ua, country = m.groups()
    path = raw_path.split("?", 1)[0].split("#", 1)[0] or "/"
    if not _is_page_view(method, status, path, ua):
        return None
    try:
        dt = datetime.strptime(dt_s, "%d/%b/%Y:%H:%M:%S %z")
    except ValueError:
        return None
    day = dt.astimezone(SH).date().isoformat()
    return day, ip, path, _referrer_domain(referer), country or "未知"


def _merge_counts(db: Session, model, pk_cols: tuple[str, ...], deltas: dict) -> None:
    """Add {pk_tuple: pv} deltas into `model` rows (create or increment).

    Loads the existing rows for the affected days in one query, so this
    stays one round-trip per table instead of one query per row, and
    works unchanged on Postgres and SQLite (no dialect upsert)."""
    if not deltas:
        return
    # Normalize keys to tuples: a bare string key would zip against its
    # first character when building the row kwargs (a real bug caught
    # by the log-sync test — day "2026-11-30" became "2").
    deltas = {k if isinstance(k, tuple) else (k,): v for k, v in deltas.items()}
    days = sorted({key[0] for key in deltas})
    rows = db.query(model).filter(model.day.in_(days)).all()
    by_key = {tuple(getattr(r, c) for c in pk_cols): r for r in rows}
    for key, pv in deltas.items():
        row = by_key.get(key)
        if row is None:
            row = model(**dict(zip(pk_cols, key)), pv=pv)
            db.add(row)
        else:
            row.pv = (row.pv or 0) + pv


def _merge_ips(db: Session, ips: set) -> None:
    """Insert missing (day, ip) pairs. Presence is the fact — no pv."""
    if not ips:
        return
    days = sorted({day for day, _ in ips})
    rows = db.query(VisitorLogDailyIp).filter(VisitorLogDailyIp.day.in_(days)).all()
    existing = {(r.day, r.ip) for r in rows}
    for day, ip in sorted(ips - existing):
        db.add(VisitorLogDailyIp(day=day, ip=ip))


def sync_log(db: Session) -> dict:
    """Parse new log lines into the aggregates. Returns dict with counts.
    Raises FileNotFoundError if the log file does not exist (yet)."""
    path = log_path()
    if not os.path.exists(path):
        raise FileNotFoundError(f"日志文件不存在：{path}")
    st = os.stat(path)
    inode, size = str(st.st_ino), st.st_size
    try:
        offset = int(_get_state(db, "offset", "0"))
    except ValueError:
        offset = 0
    if _get_state(db, "inode", "") != inode or offset > size:
        offset = 0  # rotated or truncated: start from the beginning
    new_lines = 0
    new_pv = 0
    daily, ips, pages, refs, countries = {}, set(), {}, {}, {}
    with open(path, "rb") as f:
        f.seek(offset)
        buf = b""
        while True:
            chunk = f.read(_CHUNK)
            if not chunk:
                break
            buf += chunk
            *lines, buf = buf.split(b"\n")
            for raw in lines:
                new_lines += 1
                row = _parse_line(raw.decode("utf-8", "replace"))
                if row is None:
                    continue
                day, ip, path, ref, country = row
                new_pv += 1
                # All aggregate dicts use TUPLE keys (matching the
                # composite PKs in _merge_counts): a bare string key
                # would zip against its first character.
                daily[(day,)] = daily.get((day,), 0) + 1
                ips.add((day, ip))
                pages[(day, path)] = pages.get((day, path), 0) + 1
                refs[(day, ref)] = refs.get((day, ref), 0) + 1
                countries[(day, country)] = countries.get((day, country), 0) + 1
        # A trailing partial line (no newline yet) stays unread: rewind the
        # offset to its start so the next parse picks it up complete.
        new_offset = f.tell() - len(buf)
    _merge_counts(db, VisitorLogDaily, ("day",), daily)
    _merge_ips(db, ips)
    _merge_counts(db, VisitorLogPage, ("day", "path"), pages)
    _merge_counts(db, VisitorLogReferrer, ("day", "domain"), refs)
    _merge_counts(db, VisitorLogCountry, ("day", "country"), countries)
    _set_state(db, "offset", str(new_offset))
    _set_state(db, "inode", inode)
    _set_state(db, "size", str(size))
    _set_state(db, "last_parse_at", datetime.now(SH).isoformat())
    total_lines = int(_get_state(db, "total_lines", "0") or 0) + new_lines
    _set_state(db, "total_lines", str(total_lines))
    db.commit()
    return {"lines": new_lines, "pv": new_pv, "offset": new_offset}


def get_last_parse(db: Session) -> dict:
    return {
        "at": _get_state(db, "last_parse_at", ""),
        "total_lines": _get_state(db, "total_lines", "0"),
        "offset": _get_state(db, "offset", "0"),
    }


def get_range_stats(db: Session, days: int) -> dict:
    """Aggregates for the last `days` days (ending today, Asia/Shanghai)."""
    end = datetime.now(SH).date()
    start = end - timedelta(days=days - 1)
    s, e = start.isoformat(), end.isoformat()
    day_list = [(start + timedelta(days=i)).isoformat() for i in range(days)]
    pv_by_day = {
        r.day: r.pv
        for r in db.query(VisitorLogDaily)
        .filter(VisitorLogDaily.day.between(s, e))
        .all()
    }
    total_pv = sum(pv_by_day.values())
    total_uv = (
        db.query(VisitorLogDailyIp.ip)
        .filter(VisitorLogDailyIp.day.between(s, e))
        .distinct()
        .count()
    )
    # Top lists are per (day, x) rows: sum across days in Python so the
    # same code runs on Postgres and SQLite (no GROUP BY dialect drift).
    top_pages = _top_n(db, VisitorLogPage, "path", s, e, 10)
    top_refs = _top_n(db, VisitorLogReferrer, "domain", s, e, 10)
    top_countries = _top_n(db, VisitorLogCountry, "country", s, e, 15)
    series = []
    for d in day_list:
        dt = datetime.fromisoformat(d)
        series.append((f"{dt.month}/{dt.day}", pv_by_day.get(d, 0)))
    return {
        "days": days, "start": s, "end": e, "pv": total_pv, "uv": total_uv,
        "avg_pv": round(total_pv / days, 1) if days else 0,
        "series": series, "top_pages": top_pages, "top_refs": top_refs,
        "top_countries": top_countries,
        "total_country_pv": sum(x["pv"] for x in top_countries) or 1,
    }


def _top_n(db: Session, model, key_col: str, start: str, end: str, limit: int) -> list[dict]:
    """Sum pv per key across the day range, top N. Done in Python (not
    GROUP BY) to stay dialect-neutral between Postgres and SQLite."""
    totals: dict[str, int] = {}
    for row in db.query(model).filter(model.day.between(start, end)).all():
        key = getattr(row, key_col)
        totals[key] = totals.get(key, 0) + (row.pv or 0)
    ranked = sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))
    return [{key_col: k, "pv": v} for k, v in ranked[:limit]]
