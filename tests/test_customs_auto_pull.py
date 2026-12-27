"""Official open-data customs auto-pull: HMRC OData + Canada CKAN.
Network is faked; live endpoints were probed 2026-12-25."""

from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import AcquisitionCandidate, CandidateStatus
from app.services import customs_auto_pull as cap
from app.services import customs_sources as cs

_SESSIONS = []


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
    def __init__(self, json_data=None, content=b""):
        self._json, self.content = json_data, content

    def json(self):
        return self._json

    def raise_for_status(self):
        pass


def _hmrc_get(url, params=None, **kw):
    hs = "847160" if "847160" in params["$filter"] else "847141"
    def item(tid, name, month):
        return {"TraderId": tid, "MonthId": month,
                "Trader": {"CompanyName": name, "Address1": "1 ROAD",
                           "PostCode": "AB1 2CD"},
                "Commodity": {"Cn8Code": hs + "60"}}
    if hs == "847160":
        value = [item(1, "ACME LTD", 202611), item(1, "ACME LTD", 202612),
                 item(2, "BETA LTD", 202612)]
    else:
        value = [item(3, "GAMMA LTD", 202612)]
    return _Resp({"value": value})


def test_hmrc_rows_ranked_and_separate():
    rows = cap.fetch_hmrc_rows(get=_hmrc_get, now=datetime(2026, 12, 25),
                               sleep=lambda s: None)
    assert [r["company_name"] for r in rows] == ["Acme Ltd", "Beta Ltd",
                                                 "Gamma Ltd"]
    assert "活跃 2 个月" in rows[0]["notes"]
    assert "8471.60" in rows[0]["notes"] and "8471.41" in rows[2]["notes"]
    assert all(r["country"] == "英国" for r in rows)


_CA_CSV = ("HS6-SH6,COMPANY-ENTREPRISE,CITY-VILLE,PROVINCE_ENG,"
           "PROVINCE_FRA,POSTAL_CODE-CODE_POSTAL,DATA_YEAR\n"
           "847160,DELTA CANADA INC.,Toronto,Ontario,Ontario,M1M 1M1,2023\n"
           "847141,EPSILON INC.,Calgary,Alberta,Alberta,T1T 1T1,2023\n"
           "999999,OTHER INC.,Nowhere,X,X,X,2023\n")


def _ca_get(url, params=None, **kw):
    if "package_search" in url:
        return _Resp({"result": {"results": [
            {"title": "Canadian Importers Database (2024)", "resources": [
                {"name": "Major Importers by HS6", "format": "XLSX",
                 "url": "https://example.ca/2024.xls"}]},
            {"title": "Canadian Importers Database (2023)", "resources": [
                {"name": "Major Importers by HS6", "format": "CSV",
                 "url": "https://example.ca/2023.csv"}]},
        ]}})
    if url.endswith("2024.xls"):  # XLSB binary -> skipped
        return _Resp(content=b"PK\x03\x04junk")
    return _Resp(content=_CA_CSV.encode("utf-8-sig"))


def test_canada_rows_skip_xlsb_year():
    rows = cap.fetch_canada_rows(get=_ca_get, sleep=lambda s: None)
    assert [r["company_name"] for r in rows] == ["Delta Canada Inc.",
                                                 "Epsilon Inc."]
    assert all(r["country"] == "加拿大" for r in rows)


def test_run_auto_pull_imports_pending_and_marks_registry():
    db = _db()
    now = datetime(2026, 12, 25)
    fetchers = {
        "customs-hmrc-uk": lambda: cap.fetch_hmrc_rows(
            get=_hmrc_get, now=now, sleep=lambda s: None),
        "customs-cid-ca": lambda: cap.fetch_canada_rows(
            get=_ca_get, sleep=lambda s: None),
    }
    stats = cap.run_auto_pull(db, now=now, fetchers=fetchers)
    assert stats["customs-hmrc-uk"]["created"] == 3
    assert stats["customs-cid-ca"]["created"] == 2
    cands = db.query(AcquisitionCandidate).all()
    assert len(cands) == 5
    assert all(c.status == CandidateStatus.PENDING and c.score == 0
               for c in cands)
    assert {c.source for c in cands} == {"customs-hmrc-uk", "customs-cid-ca"}
    cards = {c["key"]: c for c in cs.registry(db, now=now)}
    assert cards["customs-hmrc-uk"]["due"] is False
    assert cards["customs-hmrc-uk"]["last_output_count"] == 3
    assert cards["customs-cid-ca"]["due"] is False
    # Second run same day: nothing due, no duplicates.
    assert cap.run_auto_pull(db, now=now, fetchers=fetchers) == {}
    assert db.query(AcquisitionCandidate).count() == 5


def _dbf_bytes(records):
    import struct as _st
    fields = [("LIBR_TRIBU", 11), ("DNOMBRE", 40), ("PAIS_ORIGE", 3),
              ("PART_NANDI", 10)]
    rlen = 1 + sum(ln for _, ln in fields)
    hlen = 32 + 32 * len(fields) + 1
    out = bytearray(32)
    out[0] = 0x03
    out[4:12] = _st.pack("<IHH", len(records), hlen, rlen)
    for fname, ln in fields:
        d = bytearray(32)
        d[:len(fname)] = fname.encode()
        d[11] = ord("C")
        d[16] = ln
        out += d
    out += b"\x0d"
    for rec in records:
        row = b" "
        for (fname, ln), val in zip(fields, rec):
            row += val.encode("latin-1")[:ln].ljust(ln, b" ")
        out += row
    return bytes(out)


def test_peru_dbf_stream_filter():
    import io as _io
    data = _dbf_bytes([
        ("20100000001", "ACME PERU S.A.C.", "156", "8471602000"),
        ("20100000001", "ACME PERU S.A.C.", "156", "8471602000"),
        ("20200000002", "BETA PERU S.A.", "156", "8471410000"),
        ("20300000003", "OTHER S.A.", "156", "9999990000"),
        ("20400000004", "No Disponible - Ley 29733", "156", "8471602000"),
    ])
    rows = cap._parse_peru_dbf(_io.BytesIO(data))
    assert [r["company_name"] for r in rows] == ["Acme Peru S.A.C.",
                                                 "Beta Peru S.A."]
    assert "本包 2 票" in rows[0]["notes"]
    assert all(r["country"] == "秘鲁" for r in rows)


def test_comext_summary_decode():
    # dims freq,reporter,partner,product,flow,indicators,time
    payload = {
        "id": ["freq", "reporter", "partner", "product", "flow",
               "indicators", "time"],
        "size": [1, 2, 1, 1, 1, 1, 2],
        "dimension": {"reporter": {"category": {
            "index": {"DE": 0, "FR": 1},
            "label": {"DE": "Germany", "FR": "France"}}}},
        "value": {"0": 1000000, "1": 500000, "2": 3000000, "3": 0},
    }
    count, summary = cap.fetch_comext_summary(
        get=lambda url, params=None, **kw: _Resp(payload),
        now=datetime(2026, 12, 25), sleep=lambda s: None)
    assert count == 2
    assert "France €3.0M" in summary and "Germany €1.5M" in summary
    assert "8471.60" in summary and "8471.41" in summary


def test_manual_notes_explain():
    manual = [s for s in cs.SOURCES if not s.get("auto")]
    assert all(("人工" in s["notes"] or "需账号" in s["notes"])
               for s in manual)


def test_argentina_lst_stream_dedupe():
    import io as _io
    def line(dest, item, name, ncm, cod):
        cols = ["001", dest, item, "202611", name, "1", "U", "2",
                "100", "999", "DOL", "310", "310", ncm, cod, "5"]
        return ("'".join(cols) + "\n").encode("latin-1")
    data = b"".join([
        line("D1", "1", "ACME SA", "8471.60.52", "010"),
        line("D1", "1", "ACME SA", "8471.60.52", "424"),  # dup item
        line("D2", "1", "BETA SA", "8471.41.00", "010"),
        line("D3", "1", "OTHER SA", "9999.99.99", "010"),
    ])
    rows = cap._parse_ar_lst(_io.BytesIO(data))
    assert [r["company_name"] for r in rows] == ["Acme Sa", "Beta Sa"]
    assert all("本包 1 票" in r["notes"] for r in rows)


def test_uruguay_xml_stream():
    import io as _io
    xml = b"""<?xml version="1.0" encoding="ISO-8859-1"?>
<ROOT><ROWSET_DUASDIA>
<ROW_DUASDIA><DDTIPO_REGI>I</DDTIPO_REGI><DDPAIS_ORIGE>156</DDPAIS_ORIGE>
<DDPART_NANDI>8471609000</DDPART_NANDI><DDLIBR_TRIBU>218505610014</DDLIBR_TRIBU>
<DDDNOMBRE>MA IMPORTACIONES SAS</DDDNOMBRE></ROW_DUASDIA>
<ROW_DUASDIA><DDTIPO_REGI>T</DDTIPO_REGI><DDPART_NANDI>8471609000</DDPART_NANDI>
<DDDNOMBRE>TRANSIT SA</DDDNOMBRE></ROW_DUASDIA>
</ROWSET_DUASDIA></ROOT>"""
    rows = cap._parse_uy_xml(_io.BytesIO(xml))
    assert [r["company_name"] for r in rows] == ["Ma Importaciones Sas"]
    assert "RUT 218505610014" in rows[0]["notes"]


def test_dian_slice_discovery_and_xlsx(tmp_path):
    html = ('<a href="/dian/cifras/Documents/x/importaciones-octubre-31-2026.zip">a</a>'
            '<a href="/dian/cifras/Documents/x/importaciones-noviembre-30-2026.zip">b</a>'
            '<a href="/dian/cifras/Documents/x/exportaciones-diciembre-31-2026.zip">c</a>')
    assert cap._dian_latest_slice_url(html).endswith(
        "importaciones-noviembre-30-2026.zip")
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["NUMERO_DE_FORMULARIO", "NIT_IMPORTADOR",
               "RAZON_SOCIAL_IMPORTADOR"] + [""] * 37 +
              ["SUBPARTIDA_ARANCELARIA", "", "", "CODIGO_PAIS_ORIGEN"])
    # AO is column 41, AV is 48: pad precisely
    def row(form, nit, name, hs, origin):
        cells = [""] * 48
        cells[0], cells[1], cells[2] = form, nit, name
        cells[40], cells[47] = hs, origin
        return cells
    ws.append(row("F1", 830085336, "DIGITAL MTX S.A.S", "8471602000", "CN"))
    ws.append(row("F1", 830085336, "DIGITAL MTX S.A.S", "8471602000", "CN"))
    ws.append(row("F2", 12345, "PERSONA NATURAL", "8471410000", "CN"))
    path = str(tmp_path / "slice.xlsx")
    wb.save(path)
    rows = cap._parse_dian_xlsx(path)
    assert [r["company_name"] for r in rows] == ["Digital Mtx S.A.S"]
    assert "NIT 830085336" in rows[0]["notes"]


def test_auto_source_keys_nine():
    assert cs.AUTO_SOURCE_KEYS == {
        "customs-hmrc-uk", "customs-cid-ca", "customs-ted-eu",
        "customs-sunat-pe", "customs-comext-eu", "customs-arca-ar",
        "customs-dna-uy", "customs-dian-co", "customs-company-atlas"}
    manual = [s for s in cs.SOURCES if not s.get("auto")]
    assert len(manual) == 5
