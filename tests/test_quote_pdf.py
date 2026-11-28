"""Quote PDF tests — English fixed copy and $ amounts
(app/services/quote_pdf.py).

The PDF goes to overseas customers: titles/labels must be English and
USD amounts must carry a $ prefix. Text is extracted by decompressing
the Flate streams (this environment has no CJK font, so the PDF uses
Helvetica and the English text is literal in the streams).
"""

import base64
import re
import zlib

from app.services.quote_pdf import _fmt_money, build_quote_pdf


def _pdf_text(data: bytes) -> str:
    """Extract text from a ReportLab PDF: its content streams are
    ASCII85 + Flate encoded (Filter [ /ASCII85Decode /FlateDecode ]),
    with the Adobe ~> terminator but no <~ prefix.

    The returned text also joins the literal strings ReportLab draws
    ((...) Tj) in order, so a label wrapped across two lines ("Payment
    Terms") still reads as one phrase.
    """
    chunks = []
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", data, re.S):
        raw = m.group(1).strip()
        if raw.endswith(b"~>"):
            raw = raw[:-2]
        try:
            raw = base64.a85decode(raw)
        except Exception:
            pass
        try:
            chunks.append(zlib.decompress(raw))
        except zlib.error:
            chunks.append(raw)
    raw_text = b"\n".join(chunks).decode("latin-1", errors="ignore")
    drawn = " ".join(re.findall(r"\(([^()]*)\)", raw_text))
    return raw_text + "\n" + drawn


def _company(client, name="Acme Trading Co."):
    resp = client.post(
        "/api/companies",
        json={"name": name, "country": "United States", "type": "Distributor"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _quote_with_lines(client):
    company = _company(client)
    opp = client.post(
        "/api/opportunities",
        json={"company_id": company["id"], "title": "Demo order", "amount": 12500, "currency": "USD"},
    )
    assert opp.status_code == 201, opp.text
    product = client.post(
        "/api/products",
        json={"name": "Demo Widget", "sku": "DEMO-WIDGET", "default_price": 25.00},
    )
    assert product.status_code == 201, product.text
    quote = client.post(
        "/api/quotes",
        json={
            "opportunity_id": opp.json()["id"],
            "quote_number": "Q-EN-001",
            "currency": "USD",
            "incoterms": "FOB",
            "moq": 100,
            "payment_terms": "T/T",
            "lines": [
                {"product_id": product.json()["id"], "quantity": 400, "unit_price": 25.00},
                {"description": "Custom packaging", "quantity": 400, "unit_price": 1.50},
            ],
        },
    )
    assert quote.status_code == 201, quote.text
    return quote.json()


def test_fmt_money_usd_gets_dollar_prefix():
    assert _fmt_money(10600, "USD") == "$10,600.00"
    assert _fmt_money(25.5, "USD") == "$25.50"
    assert _fmt_money(None, "USD") == "—"


def test_fmt_money_other_currency_keeps_code():
    assert _fmt_money(100, "EUR") == "EUR 100.00"


def test_pdf_is_english_with_dollar_amounts(client):
    quote = _quote_with_lines(client)
    assert quote["total"] == 10600.00
    resp = client.get(f"/quotes/{quote['id']}/pdf")
    assert resp.status_code == 200, resp.text
    assert resp.content.startswith(b"%PDF")
    text = _pdf_text(resp.content)
    for expected in (
        "QUOTATION",
        "Quote No.",
        "Quote Date",
        "Bill To",
        "Valid Until",
        "Incoterms",
        "MOQ",
        "Payment Terms",
        "Items",
        "Description",
        "Qty",
        "Unit Price",
        "Amount",
        "Total",
        "$10,600.00",  # total: 400*25 + 400*1.5
        "$25.00",
    ):
        assert expected in text, f"{expected!r} missing from PDF text"
    for chinese in ("报价单", "报价编号", "报价日期", "报价明细", "单价", "报价金额", "合计", "付款方式"):
        assert chinese not in text, f"Chinese copy {chinese!r} still in PDF"


def test_pdf_with_chinese_product_name_still_builds(client):
    """A Chinese product name or note must not break the PDF — the CJK
    font is the fallback for that content, not the fixed copy."""
    company = _company(client)
    opp = client.post(
        "/api/opportunities",
        json={"company_id": company["id"], "title": "Order", "amount": 100, "currency": "USD"},
    )
    assert opp.status_code == 201, opp.text
    quote = client.post(
        "/api/quotes",
        json={
            "opportunity_id": opp.json()["id"],
            "quote_number": "Q-EN-002",
            "currency": "USD",
            "notes": "备注：含中文",
            "lines": [{"description": "黑色遥控器", "quantity": 2, "unit_price": 10.00}],
        },
    )
    assert quote.status_code == 201, quote.text
    resp = client.get(f"/quotes/{quote.json()['id']}/pdf")
    assert resp.status_code == 200
    assert resp.content.startswith(b"%PDF")
    assert "QUOTATION" in _pdf_text(resp.content)


# ---- 2. Formal letterhead (2026-11-29 redesign) ----

def _real_settings():
    """Company identity as configured on the server (never the
    sales@example.com placeholder)."""
    from types import SimpleNamespace

    return SimpleNamespace(
        company_name="GNKER",
        company_email="sales@gnker.com",
        company_phone="+86 188 2376 3418",
        company_website="https://www.gnker.com",
        company_address="RM18D, 27/F, Ho King Commercial Centre, 2-16 Fa Yuen Street, Mong Kok, Kowloon, Hong Kong",
        company_shenzhen_address="深圳市龙华区福城街道大三社区鑫源工业园A座",
    )


def test_pdf_letterhead_has_real_company_info_and_logo(client):
    from app.database import SessionLocal
    from app.models import Quote
    from app.services.quote_pdf import build_quote_pdf

    quote = _quote_with_lines(client)
    db = SessionLocal()
    try:
        orm_quote = db.get(Quote, quote["id"])
        pdf = build_quote_pdf(
            orm_quote,
            "Acme Trading Co.",
            "Jane Buyer",
            _real_settings(),
            company_country="United States",
            company_website="https://acme.example",
        )
    finally:
        db.close()
    assert pdf.startswith(b"%PDF")
    text = _pdf_text(pdf)
    for expected in (
        "QUOTATION",
        "Bill To",
        "Acme Trading Co.",
        "Jane Buyer",
        "United States",
        "GNKER",
        "sales@gnker.com",
        "+86 188 2376 3418",
        "https://www.gnker.com",
        "Ho King Commercial Centre",
        "Mong Kok",
        "Shenzhen Office:",
        "Authorized Signature",
        "Page 1 of 1",
        "$10,600.00",
        "Items",
    ):
        assert expected in text, f"{expected!r} missing from PDF text"
    assert "sales@example.com" not in text
    assert b"/Subtype /Image" in pdf  # the GNKER logo is embedded
    # The Shenzhen office line is Chinese: this environment has no CJK
    # font, so Helvetica cannot render it here — its rendering is
    # verified on the server (which installs wqy-microhei) via pdftotext.


def test_pdf_without_opportunity_renders(client):
    quote = client.post(
        "/api/quotes", json={"quote_number": "Q-NO-OPP-PDF", "amount": 500}
    )
    assert quote.status_code == 201, quote.text
    resp = client.get(f"/quotes/{quote.json()['id']}/pdf")
    assert resp.status_code == 200
    assert resp.content.startswith(b"%PDF")
    text = _pdf_text(resp.content)
    assert "QUOTATION" in text
    assert "Bill To" in text
    # Customer / Contact show an em-dash (WinAnsi 0x97 in the stream).
    assert "\x97" in text
