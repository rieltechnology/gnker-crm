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

- Peru SUNAT/Aduanet weekly ZIP (official transparency-law bulk
  file, kept only 2 months): DBF streamed, PART_NANDI prefix
  847160/847141, DNOMBRE importer name. Weekly.
- EU Comext Eurostat DS-045409 official API (no account): HS6
  847160/847141 imports from CN by EU reporter, last 12 months,
  ranking stored as card summary (aggregate, no buyer names).

Company Atlas (official MCP + OAuth 2.1 Google, 50 credits/mo,
verified 2026-12-27) auto-pulls monthly once the owner connects
in /settings/company-atlas — see app.services.company_atlas;
with no token stored it is skipped, never marked pulled.

Manual with reason (2026-12-25 survey): ImportYeti/ImportDoor/
Zauba/Export Genius terms ban scraping (official API needs
credits/paid approval); Ecuador open CSV has no importer names.

Rows land via confirm_customs_import: PENDING candidates, deduped
against candidates/companies/leads, source stamped. Nothing becomes
a lead and no mail is sent. Registry state is marked pulled with
the created count so the card shows output and next due date.
"""

import csv
import io
import re
import struct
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



PERU_PAGE = "http://www.aduanet.gob.pe/aduanas/informae/presentacion_bases_web.htm"
PERU_BASE = "http://www.aduanet.gob.pe/aduanas/informae/"
COMEXT_API = ("https://ec.europa.eu/eurostat/api/comext/dissemination"
              "/statistics/1.0/data/DS-045409")
EU_REPORTERS = ["AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI",
                "FR", "DE", "EL", "HU", "IE", "IT", "LV", "LT", "LU",
                "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE"]


def _parse_peru_dbf(stream) -> list[dict]:
    """Stream a SUNAT MA DBF: fixed-width records, keep importers
    whose PART_NANDI starts 847160/847141. Memory = one record."""
    hdr = stream.read(32)
    if len(hdr) < 32:
        return []
    nrec, hlen, rlen = struct.unpack("<IHH", hdr[4:12])
    rest = stream.read(hlen - 32)
    fields, off = [], 1
    for i in range(0, len(rest) - 31, 32):
        d = rest[i:i + 32]
        if d[0] == 0x0D:
            break
        fname = d[:11].split(b"\x00")[0].decode("latin-1")
        fields.append((fname, off, d[16]))
        off += d[16]
    pos = {f: (o, ln) for f, o, ln in fields}
    if "PART_NANDI" not in pos or "DNOMBRE" not in pos:
        return []

    def cell(rec, fname):
        o, ln = pos[fname]
        return rec[o:o + ln].decode("latin-1", "replace").strip()

    labels = dict(HS_LINES)
    seen: dict[tuple, dict] = {}
    for _ in range(nrec):
        rec = stream.read(rlen)
        if len(rec) < rlen:
            break
        if rec[0:1] == b"*":  # deleted
            continue
        hs = cell(rec, "PART_NANDI")[:6]
        if hs not in labels:
            continue
        name = cell(rec, "DNOMBRE")
        if not name or name.lower().startswith("no disponible"):
            continue
        key = (hs, name.upper())
        row = seen.setdefault(key, {
            "company_name": name.title() if name.isupper() else name,
            "website": "", "country": "秘鲁", "city": "",
            "notes": f"{labels[hs]}；SUNAT 周包进口申报；"
                     f"RUC {cell(rec, 'LIBR_TRIBU') if 'LIBR_TRIBU' in pos else ''}；"
                     f"原产 {cell(rec, 'PAIS_ORIGE') if 'PAIS_ORIGE' in pos else ''}",
            "_hits": 0})
        row["_hits"] += 1
    rows = sorted(seen.values(), key=lambda r: -r["_hits"])[:MAX_PER_HS * 2]
    for r in rows:
        r["notes"] += f"；本包 {r.pop('_hits')} 票"
    return rows


def fetch_peru_rows(get=httpx.get, sleep=time.sleep) -> list[dict]:
    """Latest MA weekly ZIP from the official Aduanet page."""
    page = _get(get, PERU_PAGE, timeout=60).text
    zips = re.findall(r"ma\d+\.zip", page, flags=re.I)
    if not zips:
        return []
    # Page lists newest last in each block; take max by embedded date.
    latest = sorted(set(z.lower() for z in zips))[-1]
    sleep(REQUEST_PAUSE)
    content = _get(get, PERU_BASE + latest, timeout=300).content
    zf = zipfile.ZipFile(io.BytesIO(content))
    rows = []
    for name in zf.namelist():
        if name.lower().endswith(".dbf"):
            with zf.open(name) as fh:
                rows.extend(_parse_peru_dbf(fh))
    return rows


def fetch_comext_summary(get=httpx.get, now: datetime | None = None,
                         sleep=time.sleep) -> tuple[int, str]:
    """EU imports from CN, HS6 separate, last 12 available months
    (3-month lag), ranked by reporter. Aggregate only."""
    now = now or datetime.utcnow()
    months, y, m = [], now.year, now.month - 3
    for _ in range(12):
        while m <= 0:
            y, m = y - 1, m + 12
        months.append(f"{y}-{m:02d}")
        m -= 1
    lines, total_reporters = [], 0
    for hs, label in HS_LINES:
        params = [("format", "JSON"), ("lang", "EN"), ("freq", "M"),
                  ("product", hs), ("flow", "1"), ("partner", "CN"),
                  ("indicators", "VALUE_IN_EUROS")]
        params += [("reporter", r) for r in EU_REPORTERS]
        params += [("time", t) for t in months]
        data = _get(get, COMEXT_API, params=params, timeout=120).json()
        dims, sizes = data.get("id", []), data.get("size", [])
        rep_idx = data["dimension"]["reporter"]["category"]["index"]
        rep_label = data["dimension"]["reporter"]["category"].get("label", {})
        # Row-major strides, last dimension fastest.
        strides = []
        acc = 1
        for size in reversed(sizes):
            strides.append(acc)
            acc *= max(size, 1)
        strides.reverse()
        rep_pos = dims.index("reporter")
        totals: dict[str, float] = {}
        for flat, val in (data.get("value") or {}).items():
            idx = int(flat)
            rep_i = (idx // strides[rep_pos]) % sizes[rep_pos]
            code = next((c for c, i in rep_idx.items() if i == rep_i), "")
            if code:
                totals[code] = totals.get(code, 0) + float(val)
        ranked = sorted(totals.items(), key=lambda kv: -kv[1])
        total_reporters = max(total_reporters, len(ranked))
        top = "；".join(
            f"{rep_label.get(c, c).split(' (')[0]} €{v / 1e6:.1f}M"
            for c, v in ranked[:8])
        lines.append(f"{label} 自华进口近12月（{months[-1]}~{months[0]}）：{top or '无数据'}")
        sleep(REQUEST_PAUSE)
    return total_reporters, "。".join(lines) + "。（Eurostat Comext DS-045409）"

AUTO_SOURCES = {
    "customs-hmrc-uk": fetch_hmrc_rows,
    "customs-cid-ca": fetch_canada_rows,
    "customs-sunat-pe": fetch_peru_rows,
}


def pull_company_atlas(db: Session, now: datetime | None = None,
                       fetcher=None) -> dict:
    """One Company Atlas pull: rows -> PENDING candidates via
    confirm_customs_import, card marked with a summary carrying
    the credits used. Raises company_atlas.NotConnected when the
    owner has not connected yet (callers decide skip vs show)."""
    from app.services import acquisition, company_atlas

    now = now or datetime.utcnow()
    if fetcher is not None:
        fetched = fetcher()
        if isinstance(fetched, tuple):
            rows, credits, summary = fetched
        else:
            rows, credits, summary = fetched, 0, ""
    else:
        rows, credits, summary = company_atlas.fetch_rows(db, now=now)
    result = acquisition.confirm_customs_import(
        db, rows, source=company_atlas.SOURCE_KEY)
    if not summary:
        summary = (f"Company Atlas 月拉：credits {credits}/"
                   f"{company_atlas.MONTHLY_CREDITS}"
                   f"（计划 {company_atlas.PLAN_CREDITS}），"
                   f"返回 {len(rows)} 家")
    summary += f"，新增待审 {result['created']} 家"
    customs_sources.mark_pulled(
        db, company_atlas.SOURCE_KEY, result["created"], now=now,
        summary=summary)
    return {"fetched": len(rows), "credits": credits,
            "summary": summary, **result}


def run_auto_pull(db: Session, now: datetime | None = None,
                  fetchers: dict | None = None) -> dict:
    """Pull every auto source whose registry card is due. A failed
    source stays due (worker retries later, rate-limited there);
    a successful pull marks the card with the created count."""
    from app.services import company_atlas

    now = now or datetime.utcnow()
    fetchers = fetchers or AUTO_SOURCES
    cards = {c["key"]: c for c in customs_sources.registry(db, now=now)}
    stats: dict[str, dict] = {}
    for key, fetch in fetchers.items():
        if key in ("customs-comext-eu", company_atlas.SOURCE_KEY):
            continue  # handled below (summary / OAuth token)
        if not cards.get(key, {}).get("due"):
            continue
        rows = fetch()
        result = _confirm_rows(db, rows, key)
        customs_sources.mark_pulled(db, key, result["created"], now=now)
        stats[key] = {"fetched": len(rows), **result}
    # Comext is aggregate-only: summary on the card, no candidates.
    key = "customs-comext-eu"
    if cards.get(key, {}).get("due") and (
            fetchers is AUTO_SOURCES or key in fetchers):
        count, summary = (fetchers.get(key) or fetch_comext_summary)()
        customs_sources.mark_pulled(db, key, count, now=now,
                                    summary=summary)
        stats[key] = {"fetched": count, "summary": summary}
    # Company Atlas needs the owner's one-time OAuth connection:
    # with no token stored it is skipped quietly — no error, and
    # the card is NOT marked pulled, so it stays due.
    key = company_atlas.SOURCE_KEY
    if cards.get(key, {}).get("due") and (
            fetchers is AUTO_SOURCES or key in fetchers):
        try:
            stats[key] = pull_company_atlas(
                db, now=now, fetcher=fetchers.get(key))
        except company_atlas.NotConnected:
            stats[key] = {"skipped": "not_connected"}
    return stats


def _confirm_rows(db: Session, rows: list[dict], key: str) -> dict:
    from app.services import acquisition

    return acquisition.confirm_customs_import(db, rows, source=key)


# --- Argentina ARCA / Uruguay DNA / Colombia DIAN (2026-12-25) ---
# All official public bulk files, probed live: AR monthly ZIP
# (impo_YYYYMM.lst, 16 cols, name 30-char truncated, no CUIT);
# UY monthly FTP ZIP (dmingYYYYMM.xml, name+RUT+NCM); CO DIAN
# portal slices (.zip actually 7z containing one xlsx, name+NIT).
# Ecuador SENAE portal sits behind a bot-check and its CSV has no
# importer names: not automated, no bypass.

import ftplib
import os
import tempfile
import xml.etree.ElementTree as ET
from datetime import timedelta

AR_URL = ("https://www.arca.gob.ar/operadoresComercioExterior/"
          "informacionAgregada/download.aspx?filename={ym}.zip")
UY_FTP_HOST = "ftp.aduanas.gub.uy"
DIAN_PAGE = ("https://www.dian.gov.co/dian/cifras/Paginas/"
             "Registro-de-las-Declaraciones-de-Impo-Expo.aspx")


def _prev_month(now: datetime) -> str:
    first = now.replace(day=1)
    prev = first - timedelta(days=1)
    return f"{prev.year}{prev.month:02d}"


def _aggregate(seen: dict, country: str) -> list[dict]:
    rows = sorted(seen.values(), key=lambda r: -r["_hits"])
    out = []
    per_hs: dict[str, int] = {}
    for r in rows:
        hs = r.pop("_hs")
        per_hs[hs] = per_hs.get(hs, 0) + 1
        if per_hs[hs] > MAX_PER_HS:
            continue
        r["notes"] += f"；本包 {r.pop('_hits')} 票"
        out.append(r)
    return out


def _parse_ar_lst(stream) -> list[dict]:
    """Stream impo_YYYYMM.lst: '-separated, dedupe item rows."""
    labels = dict(HS_LINES)
    seen: dict[tuple, dict] = {}
    items: set[tuple] = set()
    for raw in stream:
        line = raw.decode("latin-1", "replace")
        if "8471." not in line:
            continue
        cols = [c.strip() for c in line.split("'")]
        if len(cols) < 14:
            continue
        ncm = cols[13].replace(".", "")
        hs = ncm[:6]
        if hs not in labels:
            continue
        item = (cols[1], cols[2], cols[13])
        if item in items:
            continue
        items.add(item)
        name = cols[4]
        if not name:
            continue
        key = (hs, name.upper())
        row = seen.setdefault(key, {
            "company_name": name.title() if name.isupper() else name,
            "website": "", "country": "阿根廷", "city": "",
            "notes": f"{labels[hs]}；ARCA 月包进口申报（名30字截断）；"
                     f"NCM {cols[13]}；原产代码 {cols[11]}",
            "_hits": 0, "_hs": hs})
        row["_hits"] += 1
    return _aggregate(seen, "阿根廷")


def fetch_argentina_rows(get=httpx.get, now: datetime | None = None,
                         sleep=time.sleep) -> list[dict]:
    now = now or datetime.utcnow()
    content = _get(get, AR_URL.format(ym=_prev_month(now)),
                   timeout=900).content
    if content[:2] != b"PK" or len(content) < 1_000_000:
        return []  # unpublished placeholder response
    zf = zipfile.ZipFile(io.BytesIO(content))
    rows = []
    for name in zf.namelist():
        if name.lower().startswith("impo_") and name.lower().endswith(".lst"):
            with zf.open(name) as fh:
                rows.extend(_parse_ar_lst(fh))
    return rows


def _parse_uy_xml(stream) -> list[dict]:
    labels = dict(HS_LINES)
    seen: dict[tuple, dict] = {}
    for _ev, el in ET.iterparse(stream, events=("end",)):
        if el.tag != "ROW_DUASDIA":
            continue
        d = {c.tag: (c.text or "").strip() for c in el}
        el.clear()
        hs = (d.get("DDPART_NANDI") or "")[:6]
        if hs not in labels or d.get("DDTIPO_REGI") != "I":
            continue
        name = d.get("DDDNOMBRE", "")
        if not name:
            continue
        key = (hs, name.upper())
        row = seen.setdefault(key, {
            "company_name": name.title() if name.isupper() else name,
            "website": "", "country": "乌拉圭", "city": "",
            "notes": f"{labels[hs]}；DNA 月包进口申报；"
                     f"RUT {d.get('DDLIBR_TRIBU', '')}；"
                     f"原产代码 {d.get('DDPAIS_ORIGE', '')}",
            "_hits": 0, "_hs": hs})
        row["_hits"] += 1
    return _aggregate(seen, "乌拉圭")


def fetch_uruguay_rows(now: datetime | None = None,
                       ftp_factory=ftplib.FTP) -> list[dict]:
    """Monthly dmYYYYMM.zip from official anonymous FTP (server
    egress verified 2026-12-25; local VM FTP is permission-denied)."""
    now = now or datetime.utcnow()
    ym = _prev_month(now)
    ftp = ftp_factory(timeout=60)
    ftp.connect(UY_FTP_HOST, 21)
    ftp.login()
    try:
        ftp.cwd(f"DUA Diarios XML/{ym[:4]}")
        buf = io.BytesIO()
        ftp.retrbinary(f"RETR dm{ym}.zip", buf.write)
    finally:
        try:
            ftp.quit()
        except Exception:
            pass
    zf = zipfile.ZipFile(io.BytesIO(buf.getvalue()))
    rows = []
    for name in zf.namelist():
        if name.lower().startswith("dming") and name.lower().endswith(".xml"):
            with zf.open(name) as fh:
                rows.extend(_parse_uy_xml(fh))
    return rows


def _dian_latest_slice_url(page_html: str) -> str:
    """Newest importaciones-...-YYYY.zip href on the DIAN page."""
    hrefs = re.findall(r'href="([^"]+\.zip)"', page_html, flags=re.I)
    months = {"enero": 1, "febrero": 2, "marzo": 3, "abril": 4,
              "mayo": 5, "junio": 6, "julio": 7, "agosto": 8,
              "septiembre": 9, "setiembre": 9, "octubre": 10,
              "noviembre": 11, "diciembre": 12}
    best, best_key = "", (0, 0, 0)
    for href in hrefs:
        low = href.lower()
        if "importacion" not in low:
            continue
        m = re.search(r"([a-z]+)-(\d{1,2})-(\d{4})\.zip$", low)
        if not m or m.group(1) not in months:
            continue
        key = (int(m.group(3)), months[m.group(1)], int(m.group(2)))
        if key > best_key:
            best, best_key = href, key
    if best and not best.startswith("http"):
        best = "https://www.dian.gov.co" + (
            best if best.startswith("/") else "/" + best)
    return best


def _parse_dian_xlsx(path: str) -> list[dict]:
    """Stream xlsx: sharedStrings HS-index pass, sheet pass keeping
    target rows, sharedStrings resolve pass. Personal columns
    (address/phone/email/signer) are never read."""
    labels = dict(HS_LINES)
    zf = zipfile.ZipFile(path)
    names = zf.namelist()
    sheet = next(n for n in names
                 if n.startswith("xl/worksheets/sheet"))
    hs_idx: dict[int, str] = {}
    if "xl/sharedStrings.xml" in names:
        idx = -1
        with zf.open("xl/sharedStrings.xml") as fh:
            for _ev, el in ET.iterparse(fh, events=("end",)):
                if el.tag.endswith("}si"):
                    idx += 1
                    text = "".join(t.text or "" for t in el.iter()
                                   if t.tag.endswith("}t"))
                    if text[:6] in labels and text.isdigit():
                        hs_idx[idx] = text[:6]
                    el.clear()
    kept: list[dict] = []
    seen_forms: set[tuple] = set()
    want_cols = {"A", "B", "C", "AO", "AV", "BH"}
    with zf.open(sheet) as fh:
        for _ev, el in ET.iterparse(fh, events=("end",)):
            if not el.tag.endswith("}row"):
                continue
            cells = {}
            for c in el:
                ref = re.match(r"([A-Z]+)\d+", c.get("r", ""))
                if not ref or ref.group(1) not in want_cols:
                    continue
                v = next((x.text for x in c
                          if x.tag.endswith("}v")), None)
                if v is None and c.get("t") == "inlineStr":
                    v = "".join(t.text or "" for t in c.iter()
                                if t.tag.endswith("}t")) or None
                if v is not None:
                    cells[ref.group(1)] = (c.get("t"), v)
            el.clear()
            ao = cells.get("AO")
            if not ao:
                continue
            hs = hs_idx.get(int(ao[1])) if ao[0] == "s" else (
                ao[1][:6] if ao[1][:6] in labels else None)
            if not hs:
                continue
            form = cells.get("A", (None, ""))[1]
            if (hs, form) in seen_forms:
                continue
            seen_forms.add((hs, form))
            kept.append({"hs": hs, "cells": cells})
    # Resolve shared strings referenced by kept rows.
    need = {int(r["cells"][col][1]) for r in kept
            for col in ("C", "AV")
            if r["cells"].get(col, (None,))[0] == "s"}
    resolved: dict[int, str] = {}
    if need and "xl/sharedStrings.xml" in names:
        idx = -1
        with zf.open("xl/sharedStrings.xml") as fh:
            for _ev, el in ET.iterparse(fh, events=("end",)):
                if el.tag.endswith("}si"):
                    idx += 1
                    if idx in need:
                        resolved[idx] = "".join(
                            t.text or "" for t in el.iter()
                            if t.tag.endswith("}t"))
                    el.clear()
    seen: dict[tuple, dict] = {}
    for r in kept:
        cells = r["cells"]
        def val(col):
            t, v = cells.get(col, (None, ""))
            return resolved.get(int(v), "") if t == "s" else v
        name = val("C").strip()
        nit = cells.get("B", (None, ""))[1].split(".")[0]
        if not name or len(nit) < 9:  # skip natural persons
            continue
        key = (r["hs"], nit or name.upper())
        row = seen.setdefault(key, {
            "company_name": name.title() if name.isupper() else name,
            "website": "", "country": "哥伦比亚", "city": "",
            "notes": f"{labels[r['hs']]}；DIAN 申报切片；NIT {nit}；"
                     f"原产 {val('AV')}",
            "_hits": 0, "_hs": r["hs"]})
        row["_hits"] += 1
    return _aggregate(seen, "哥伦比亚")


def fetch_colombia_rows(get=httpx.get, sleep=time.sleep) -> list[dict]:
    """Latest DIAN import slice: .zip is really 7z with one xlsx.
    Streamed to a disk temp file (peak ~620 MB), never RAM-loaded."""
    page = _get(get, DIAN_PAGE, timeout=120).text
    url = _dian_latest_slice_url(page)
    if not url:
        return []
    sleep(REQUEST_PAUSE)
    content = _get(get, url, timeout=1800).content
    tmpdir = tempfile.mkdtemp(prefix="dian-")
    try:
        archive = os.path.join(tmpdir, "slice.bin")
        with open(archive, "wb") as fh:
            fh.write(content)
        del content
        if open(archive, "rb").read(6) == b"7z\xbc\xaf\x27\x1c":
            import py7zr
            with py7zr.SevenZipFile(archive) as z:
                z.extractall(tmpdir)
        else:
            with zipfile.ZipFile(archive) as z:
                z.extractall(tmpdir)
        xlsx = next(os.path.join(tmpdir, f) for f in os.listdir(tmpdir)
                    if f.lower().endswith(".xlsx"))
        return _parse_dian_xlsx(xlsx)
    finally:
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)


AUTO_SOURCES.update({
    "customs-arca-ar": fetch_argentina_rows,
    "customs-dna-uy": fetch_uruguay_rows,
    "customs-dian-co": fetch_colombia_rows,
})
