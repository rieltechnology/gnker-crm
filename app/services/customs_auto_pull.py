"""Automatic pull for OFFICIAL open customs data only (2026-12-25).

Two sources qualify — both are government open data with a public
download/API, no account, no scraping of commercial sites:

- UK HMRC UK Trade Info OData API (api.uktradeinfo.com, key-free,
  60 req/min documented): /Import rows expand Trader name/address.
  Monthly. Presenter HS 847160 and AIO HS 847141 queried separately,
  last 12 months, traders ranked by active months, capped per run.
- Canada Canadian Importers Database via the Open Government CKAN
  API (open.canada.ca, Open Government Licence): latest dataset with
  a parseable "Major Importers by HS6" CSV/XLSX resource (the 2024
  file is XLSB binary and is skipped in favour of the newest
  parseable year). Quarterly check; data itself is annual/lagged.

Argentina ARCA monthly ZIPs decompress to 0.6-1.5 GB with no reuse
licence stated — too heavy for this server, stays manual. Uruguay
DNA open FTP direct path unverified — stays manual.

Rows land via confirm_customs_import: PENDING candidates, deduped
against candidates/companies/leads, source stamped. Nothing becomes
a lead and no mail is sent. Registry state is marked pulled with
the created count so the card shows output and next due date.
"""

import csv
import io
import time
import zipfile
from datetime import datetime

import httpx
from sqlalchemy.orm import Session

from app.services import customs_sources

HS_LINES = [("847160", "演示器线 HS 8471.60"), ("847141", "一体机线 HS 8471.41")]
HMRC_BASE = "https://api.uktradeinfo.com"
CA_CKAN = "https://open.canada.ca/data/api/3/action/package_search"
USER_AGENT = "GNKER-CRM customs open-data pull (contact: sales@gnker.com)"
MAX_PER_HS = 200          # candidate cap per HS line per run
REQUEST_PAUSE = 1.1       # seconds between requests (HMRC: 60/min)


def _get(get, url, **kw):
    kw.setdefault("timeout", 60)
    kw.setdefault("headers", {"User-Agent": USER_AGENT})
    kw.setdefault("follow_redirects", True)
    resp = get(url, **kw)
    resp.raise_for_status()
    return resp


def _month_floor(now: datetime, months_back: int = 12) -> int:
    y, m = now.year, now.month - months_back
    while m <= 0:
        y, m = y - 1, m + 12
    return y * 100 + m


def fetch_hmrc_rows(get=httpx.get, now: datetime | None = None,
                    sleep=time.sleep) -> list[dict]:
    """UK importers of 847160 / 847141, last 12 months, ranked by
    active months, capped. One OData query per HS line (+paging)."""
    now = now or datetime.utcnow()
    floor = _month_floor(now)
    rows: list[dict] = []
    for hs, label in HS_LINES:
        traders: dict[int, dict] = {}
        skip = 0
        while True:
            resp = _get(get, f"{HMRC_BASE}/Import", params={
                "$filter": f"MonthId ge {floor} and Commodity/Hs6Code eq '{hs}'",
                "$expand": "Trader,Commodity($select=Cn8Code)",
                "$top": 40000, "$skip": skip,
            })
            batch = resp.json().get("value", [])
            for item in batch:
                t = item.get("Trader") or {}
                name = (t.get("CompanyName") or "").strip()
                if not name:
                    continue
                tid = item.get("TraderId") or name
                rec = traders.setdefault(tid, {
                    "name": name, "months": set(), "cn8": set(),
                    "address": ", ".join(
                        p for p in [t.get(k, "") for k in
                                    ("Address1", "Address2", "Address3",
                                     "Address4", "Address5", "PostCode")]
                        if p and p.strip()),
                    "postcode": (t.get("PostCode") or "").strip(),
                })
                rec["months"].add(item.get("MonthId"))
                cn8 = (item.get("Commodity") or {}).get("Cn8Code")
                if cn8:
                    rec["cn8"].add(cn8)
            if len(batch) < 40000:
                break
            skip += 40000
            sleep(REQUEST_PAUSE)
        ranked = sorted(traders.values(),
                        key=lambda r: (-len(r["months"]), r["name"]))
        for rec in ranked[:MAX_PER_HS]:
            months = sorted(m for m in rec["months"] if m)
            rows.append({
                "company_name": rec["name"].title() if rec["name"].isupper()
                else rec["name"],
                "website": "", "country": "英国", "city": rec["postcode"],
                "notes": f"{label}；HMRC 近12月活跃 {len(months)} 个月"
                         f"（最近 {months[-1] if months else ''}）；"
                         f"CN8 {','.join(sorted(rec['cn8']))}；"
                         f"地址 {rec['address']}",
            })
        sleep(REQUEST_PAUSE)
    return rows


def _parse_ca_table(content: bytes) -> list[list] | None:
    """CSV text or real XLSX; XLSB/other binaries return None."""
    if content[:2] == b"PK":
        try:
            names = zipfile.ZipFile(io.BytesIO(content)).namelist()
        except zipfile.BadZipFile:
            return None
        if "xl/workbook.xml" not in names:
            return None  # XLSB (2024 file) — not parseable, skip year
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True)
        return [list(r) for r in wb.active.iter_rows(values_only=True)]
    text = content.decode("utf-8-sig", errors="replace")
    if "HS6" not in text[:500]:
        return None
    return list(csv.reader(io.StringIO(text)))


def fetch_canada_rows(get=httpx.get, sleep=time.sleep) -> list[dict]:
    """Latest parseable CID 'Major Importers by HS6' resource via
    CKAN; filter 847160 / 847141 separately."""
    resp = _get(get, CA_CKAN, params={
        "fq": 'title:"Canadian Importers Database"', "rows": 20})
    datasets = resp.json()["result"]["results"]
    # Newest data year first (title carries the year).
    def year(d):
        digits = "".join(c for c in d["title"] if c.isdigit())
        return int(digits[-4:]) if len(digits) >= 4 else 0
    for ds in sorted(datasets, key=year, reverse=True):
        for res in ds.get("resources", []):
            if res.get("name") != "Major Importers by HS6":
                continue
            if (res.get("format") or "").upper() not in ("CSV", "XLSX"):
                continue
            sleep(REQUEST_PAUSE)
            table = _parse_ca_table(_get(get, res["url"]).content)
            if not table:
                continue
            rows = []
            for cells in table[1:]:
                if not cells or len(cells) < 3:
                    continue
                hs = str(cells[0]).strip().zfill(6)
                label = dict(HS_LINES).get(hs)
                name = str(cells[1] or "").strip()
                if not label or not name:
                    continue
                rows.append({
                    "company_name": name.title() if name.isupper() else name,
                    "website": "", "country": "加拿大",
                    "city": str(cells[2] or "").strip(),
                    "notes": f"{label}；CID {year(ds)} 年主要进口商；"
                             f"{str(cells[3] or '').strip()} "
                             f"{str(cells[5] or '').strip() if len(cells) > 5 else ''}",
                })
            if rows:
                capped, seen = [], {}
                for r in rows:
                    hs = r["notes"].split("HS ")[1][:7]
                    seen[hs] = seen.get(hs, 0) + 1
                    if seen[hs] <= MAX_PER_HS:
                        capped.append(r)
                return capped
    return []


AUTO_SOURCES = {
    "customs-hmrc-uk": fetch_hmrc_rows,
    "customs-cid-ca": fetch_canada_rows,
}


def run_auto_pull(db: Session, now: datetime | None = None,
                  fetchers: dict | None = None) -> dict:
    """Pull every auto source whose registry card is due. A failed
    source stays due (worker retries later, rate-limited there);
    a successful pull marks the card with the created count."""
    from app.services import acquisition

    now = now or datetime.utcnow()
    fetchers = fetchers or AUTO_SOURCES
    cards = {c["key"]: c for c in customs_sources.registry(db, now=now)}
    stats: dict[str, dict] = {}
    for key, fetch in fetchers.items():
        if not cards.get(key, {}).get("due"):
            continue
        rows = fetch()
        result = acquisition.confirm_customs_import(db, rows, source=key)
        customs_sources.mark_pulled(db, key, result["created"], now=now)
        stats[key] = {"fetched": len(rows), **result}
    return stats
