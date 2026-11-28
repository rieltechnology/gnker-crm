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
        "Customer",
        "Contact",
        "Valid Until",
        "Incoterms",
        "MOQ",
        "Payment Terms",
        "Quote Details",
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
