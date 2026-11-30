"""Quote PDF tests — dual templates A/B, English fixed copy, $ amounts
(app/services/quote_pdf.py).

The PDF goes to overseas customers: titles/labels must be English and
USD amounts must carry a $ prefix. Text is extracted by decompressing
the Flate streams (this environment has no CJK font, so the PDF uses
Helvetica and the English text is literal in the streams).

Global rules under test: dates are ``DD MMM YYYY``; empty optional
fields hide the whole row (no em-dash, no $0.00); the cost summary
hides zero/empty adjustments; template A alone renders Bank Details
(only when configured, with clearly-fake values in tests); template B
never renders bank info; the e-seal is burned into a composite raster
block (Issued By line + seal + quote-number watermark) in both
templates, so the clean seal original is never embedded in the PDF.
"""

import base64
import re
import zlib
from datetime import datetime

from app.services.quote_pdf import _fmt_money, build_quote_pdf

# A 1x1 red PNG, for line-item image tests (a real image file, never a
# fabricated product photo).
_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _decompressed_streams(data: bytes) -> list[bytes]:
    """Decompressed PDF streams, excluding image XObjects.

    ReportLab embeds the logo/seal PNGs as Flate streams; their bytes
    are not drawn text, but a binary blob can contain a ``(...)`` run
    that looks like a text-showing operator to the extractor below
    (the photo-based seal landed 2026-11-29 made this real: its noisy
    stream contains a 0x97 byte, which faked an em-dash match).
    Image streams declare ``/Subtype /Image`` in the dictionary just
    before the ``stream`` keyword — skip those.
    """
    chunks = []
    for m in re.finditer(rb"stream\r?\n(.*?)endstream", data, re.S):
        if b"/Subtype /Image" in data[max(0, m.start() - 600):m.start()]:
            continue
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
    return chunks


def _pdf_text(data: bytes) -> str:
    """Extract text from a ReportLab PDF: its content streams are
    ASCII85 + Flate encoded (Filter [ /ASCII85Decode /FlateDecode ]),
    with the Adobe ~> terminator but no <~ prefix.

    The returned text also joins the literal strings ReportLab draws
    ((...) Tj) in order, so a label wrapped across two lines ("Payment
    Terms") still reads as one phrase. Literal parentheses inside a
    drawn string are backslash-escaped in the stream, so the match
    allows escaped characters and unescapes them afterwards.
    """
    chunks = _decompressed_streams(data)
    raw_text = b"\n".join(chunks).decode("latin-1", errors="ignore")
    return raw_text + "\n" + _pdf_drawn(data, raw_text)


def _pdf_drawn(data: bytes, raw_text: str | None = None) -> str:
    """Only the literal strings ReportLab draws ((...) Tj), joined in
    order. Use this for precise checks (exact phrases, occurrence
    counts, absence of a placeholder byte): unlike _pdf_text it does not
    include raw stream bytes, so each visible string appears once and
    no binary byte can fake a match."""
    if raw_text is None:
        chunks = _decompressed_streams(data)
        raw_text = b"\n".join(chunks).decode("latin-1", errors="ignore")
    parts = re.findall(
        r"\((?:[^()\\]|\\.)*\)(?=\s*(?:Tj|TJ|'|\"))", raw_text
    )
    return " ".join(
        p[1:-1].replace("\\(", "(").replace("\\)", ")").replace("\\\\", "\\")
        for p in parts
    )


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
            "valid_until": "2026-12-28",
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


def _quote_api(client, number, **overrides):
    """A standalone quote (no opportunity) with one line, plus overrides."""
    payload = {
        "quote_number": number,
        "currency": "USD",
        "lines": [{"description": "Widget", "quantity": 10, "unit_price": 100.00}],
    }
    payload.update(overrides)
    resp = client.post("/api/quotes", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _build_pdf(quote_id, settings, **kwargs):
    """Build the PDF for a stored quote directly (bypasses the route)."""
    from app.database import SessionLocal
    from app.models import Quote

    db = SessionLocal()
    try:
        orm_quote = db.get(Quote, quote_id)
        return build_quote_pdf(
            orm_quote,
            kwargs.pop("company_name", "Acme Trading Co."),
            kwargs.pop("person_name", "Jane Buyer"),
            settings,
            **kwargs,
        )
    finally:
        db.close()


def test_fmt_money_usd_gets_dollar_prefix():
    assert _fmt_money(10600, "USD") == "$10,600.00"
    assert _fmt_money(25.5, "USD") == "$25.50"
    # Missing amounts render empty — the PDF hides the row/cell instead
    # of printing a placeholder (the old "—" fallback is gone).
    assert _fmt_money(None, "USD") == ""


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
        "Valid Until",
        "28 Dec 2026",  # valid_until in DD MMM YYYY, not ISO
        "PREPARED FOR",
        "COMMERCIAL TERMS",
        "Incoterms",
        "MOQ",
        "Payment Terms",
        "Product Description",
        "Qty",
        "Unit Price",
        "Amount",
        "Subtotal",
        "GRAND TOTAL (USD)",
        "$10,600.00",  # total: 400*25 + 400*1.5
        "$25.00",
    ):
        assert expected in text, f"{expected!r} missing from PDF text"
    for chinese in ("报价单", "报价编号", "报价日期", "报价明细", "单价", "报价金额", "合计", "付款方式"):
        assert chinese not in text, f"Chinese copy {chinese!r} still in PDF"
    # No ISO dates and no amount in words.
    assert "2026-12-28" not in text
    assert "Dollars" not in text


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
        company_address="RM18D, 27/F, Ho King Commercial Centre, 2–16 Fa Yuen Street, Mong Kok, Kowloon, Hong Kong",
        company_shenzhen_address="深圳市龙华区福城街道大三社区鑫源工业园A座",
    )


def _bank_settings():
    """_real_settings plus clearly-FAKE bank values (never real data)."""
    settings = _real_settings()
    settings.bank_name = "Test Bank Ltd"
    settings.bank_beneficiary = "TEST BENEFICIARY"
    settings.bank_account = "TEST-ONLY-0000"
    settings.bank_swift = "TESTSWIFTXXX"
    settings.bank_currency = "USD"
    settings.bank_address = "1 Test Street, Test City"
    return settings


def test_pdf_letterhead_has_real_company_info_and_logo(client):
    quote = _quote_with_lines(client)
    pdf = _build_pdf(
        quote["id"],
        _real_settings(),
        company_country="United States",
        company_website="https://acme.example",
    )
    assert pdf.startswith(b"%PDF")
    text = _pdf_text(pdf)
    for expected in (
        "QUOTATION",
        "PREPARED FOR",
        "Acme Trading Co.",
        "Jane Buyer",
        "United States",
        "GNKER",
        "sales@gnker.com",
        "+86 188 2376 3418",
        "https://www.gnker.com",
        "Ho King Commercial Centre",
        "Mong Kok",
        "Authorized Signature",
        "Page 1 of 1",
        "$10,600.00",
        "GRAND TOTAL (USD)",
    ):
        assert expected in text, f"{expected!r} missing from PDF text"
    assert "sales@example.com" not in text
    assert b"/Subtype /Image" in pdf  # the GNKER logo is embedded
    # The Shenzhen office address is still configured (see
    # _real_settings) but the quotation header no longer renders it —
    # only the Hong Kong registered address appears (user decision
    # 2026-11-29). Neither the English line nor the Chinese address
    # may appear in the PDF.
    assert "Shenzhen Office:" not in text
    assert "深圳" not in text
    assert "龙华" not in text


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
    # No buyer data: the whole buyer block is hidden, and no em-dash
    # placeholder (WinAnsi 0x97) appears in the drawn text.
    assert "PREPARED FOR" not in text
    assert "\x97" not in _pdf_drawn(resp.content)
    assert "$500.00" in text


# ---- 3. Dual templates (2026-11-29 rebuild) ----

def test_pdf_dates_use_dd_mmm_yyyy(client):
    from app.database import SessionLocal
    from app.models import Quote

    quote = _quote_api(client, "Q-DATE-001", valid_until="2026-12-28")
    db = SessionLocal()
    try:
        orm_quote = db.get(Quote, quote["id"])
        orm_quote.created_at = datetime(2026, 11, 28, 10, 0, 0)
        db.commit()
    finally:
        db.close()
    text = _pdf_text(_build_pdf(quote["id"], _real_settings()))
    assert "28 Nov 2026" in text
    assert "28 Dec 2026" in text
    assert "2026-11-28" not in text
    assert "2026-12-28" not in text


def test_pdf_empty_fields_hide_entire_rows(client):
    quote = _quote_api(client, "Q-EMPTY-001")
    pdf = _build_pdf(quote["id"], _real_settings())
    text = _pdf_text(pdf)
    drawn = _pdf_drawn(pdf)
    # Labels that never appear in the terms text: fully absent.
    for absent in (
        "MOQ",
        "Port of Loading",
        "Destination Port",
        "Shipping Method",
        "Order Type",
        "Setup / Sample",
        "Discount",
        "Estimated Freight",
        "Bank Details",
        "Total Cartons",
        "Remarks / Special Notes",
    ):
        assert absent not in text, f"{absent!r} should be hidden when empty"
    # Labels that also occur once inside the terms clauses: exactly one
    # occurrence in the drawn text (the clause) when the info row is hidden.
    assert drawn.count("Incoterms") == 1
    assert drawn.count("Lead Time") == 1
    assert drawn.count("Payment Terms") == 0
    assert drawn.count("Valid Until") == 1
    # No placeholder residue anywhere in the drawn text.
    assert "$0.00" not in drawn
    assert "\x97" not in drawn  # em dash
    assert "Currency" in text  # always shown (defaults to USD)
    assert "Subtotal" in text


def test_cost_summary_math_and_zero_rows_hidden(client):
    quote = _quote_api(
        client,
        "Q-COST-001",
        setup_fee=100,
        discount=50,
        freight=200,
    )
    text = _pdf_text(_build_pdf(quote["id"], _real_settings()))
    assert "$1,000.00" in text  # subtotal: 10 x $100
    assert "$100.00" in text
    assert "-$50.00" in text  # discount shows as negative
    assert "$200.00" in text
    assert "$1,250.00" in text  # 1000 + 100 - 50 + 200
    assert "GRAND TOTAL (USD)" in text
    assert "Setup / Sample / Customization Fee" in text
    assert "Estimated Freight / Shipping" in text

    zero = _quote_api(
        client, "Q-COST-002", setup_fee=0, discount=0, freight=0,
    )
    zero_text = _pdf_text(_build_pdf(zero["id"], _real_settings()))
    assert "Setup / Sample" not in zero_text
    assert "Discount" not in zero_text
    assert "Estimated Freight" not in zero_text
    assert "$0.00" not in zero_text
    assert "$1,000.00" in zero_text  # subtotal + grand total still show


def test_template_a_bank_block_shown_only_when_configured(client):
    quote = _quote_with_lines(client)
    text = _pdf_text(_build_pdf(quote["id"], _bank_settings()))
    for expected in (
        "Bank Details / Payment Instructions",
        "Test Bank Ltd",
        "TEST BENEFICIARY",
        "TEST-ONLY-0000",
        "TESTSWIFTXXX",
    ):
        assert expected in text, f"{expected!r} missing from template A bank block"
    unconfigured = _pdf_text(_build_pdf(quote["id"], _real_settings()))
    assert "Bank Details" not in unconfigured
    assert "TEST-ONLY-0000" not in unconfigured


def test_template_b_never_shows_bank_info(client):
    quote = _quote_api(client, "Q-B-BANK-001", template="B")
    text = _pdf_text(_build_pdf(quote["id"], _bank_settings()))
    assert "Bank Details" not in text
    assert "TEST-ONLY-0000" not in text
    assert "Test Bank Ltd" not in text
    assert "TESTSWIFTXXX" not in text


def test_template_a_terms_five_clauses_dual_signature(client):
    quote = _quote_with_lines(client)
    text = _pdf_text(_build_pdf(quote["id"], _real_settings()))
    for expected in (
        "Taxes",
        "Duties",
        "Packing",
        "Inspection",
        "Order Confirmation",
        "Accepted By (Buyer)",  # A has the dual-column signature
        "Authorized Signature",  # signature block present ("Issued By" is rasterised into the seal block)
    ):
        assert expected in text, f"{expected!r} missing from template A"


def test_template_b_terms_four_clauses_single_signature(client):
    quote = _quote_api(client, "Q-B-TERMS-001", template="B")
    text = _pdf_text(_build_pdf(quote["id"], _real_settings()))
    for expected in ("Customization", "Proofing", "Shipping", "Duties", "Authorized Signature"):
        assert expected in text, f"{expected!r} missing from template B"
    assert "Packing & Inspection" not in text  # A-only clause
    assert "Accepted By (Buyer)" not in text  # B has Issued By only (rasterised into the seal block)


def test_terms_override_replaces_defaults(client):
    quote = _quote_api(
        client,
        "Q-TERMS-001",
        terms_override="Custom clause one\nCustom clause two",
    )
    text = _pdf_text(_build_pdf(quote["id"], _real_settings()))
    assert "Custom clause one" in text
    assert "Custom clause two" in text
    assert "Validity" not in text
    assert "Packing & Inspection" not in text


def test_packing_bar_only_when_packing_data_filled(client):
    quote = _quote_api(
        client,
        "Q-PACK-001",
        total_cartons=10,
        total_gw_kg=120.5,
        total_volume_cbm=1.2,
    )
    text = _pdf_text(_build_pdf(quote["id"], _real_settings()))
    for expected in ("Total Qty", "Total Cartons", "Total G.W. (kg)", "Total Volume (CBM)"):
        assert expected in text, f"{expected!r} missing from packing bar"
    plain = _quote_api(client, "Q-PACK-002")
    plain_text = _pdf_text(_build_pdf(plain["id"], _real_settings()))
    assert "Total Cartons" not in plain_text
    assert "Total G.W." not in plain_text
    assert "Total Volume" not in plain_text


def test_remarks_shown_above_terms_and_hidden_when_empty(client):
    quote = _quote_api(client, "Q-REM-001", remarks="Handle with care")
    text = _pdf_text(_build_pdf(quote["id"], _real_settings()))
    assert "Remarks / Special Notes" in text
    assert "Handle with care" in text
    plain = _quote_api(client, "Q-REM-002")
    assert "Remarks / Special Notes" not in _pdf_text(_build_pdf(plain["id"], _real_settings()))


def test_pagination_repeats_header_and_keeps_pages(client):
    lines = [
        {"description": f"Bulk item {i}", "quantity": 100, "unit_price": 10.00}
        for i in range(1, 41)
    ]
    quote = _quote_api(client, "Q-PAGE-001", lines=lines)
    text = _pdf_text(_build_pdf(quote["id"], _real_settings()))
    assert "Page 2 of" in text  # multi-page quote
    assert text.count("Unit Price") >= 2  # header repeats on page 2
    assert "Bulk item 40" in text  # last row is not truncated away
    assert "$40,000.00" in text  # 40 x 100 x $10


def test_seal_overlay_embedded_in_both_templates(client):
    quote_a = _quote_api(client, "Q-SEAL-A-001")
    pdf_a = _build_pdf(quote_a["id"], _real_settings())
    # Logo + seal = at least 2 embedded images.
    assert pdf_a.count(b"/Subtype /Image") >= 2
    assert "Authorized Signature" in _pdf_text(pdf_a)
    quote_b = _quote_api(client, "Q-SEAL-B-001", template="B")
    pdf_b = _build_pdf(quote_b["id"], _real_settings())
    assert pdf_b.count(b"/Subtype /Image") >= 2
    assert "Authorized Signature" in _pdf_text(pdf_b)


def _pdf_image_sizes(data: bytes) -> list[tuple[int, int]]:
    """(width, height) of every embedded image XObject in a PDF.

    Image dictionaries are not compressed, so /Width and /Height read
    straight off the raw bytes.
    """
    sizes = []
    for m in re.finditer(rb"/Subtype\s*/Image", data):
        # The /Width and /Height keys can sit on either side of
        # /Subtype in the dictionary, so read the whole << ... >> dict.
        start = data.rfind(b"<<", 0, m.start())
        end = data.find(b">>", m.start())
        if start < 0 or end < 0:
            continue
        window = data[start:end]
        w = re.search(rb"/Width\s+(\d+)", window)
        h = re.search(rb"/Height\s+(\d+)", window)
        if w and h:
            sizes.append((int(w.group(1)), int(h.group(1))))
    return sizes


def test_pdf_seal_is_composite_block_not_clean_original(client):
    # The chop is burned into ONE raster block (Issued By line + seal +
    # quote-number watermark). The clean seal original must never appear
    # as its own image in the PDF. The overlap/watermark themselves are
    # verified by rendering the PDF and looking at it.
    import io

    from PIL import Image as _PilImage

    from app.services import quote_pdf as pdf_mod

    seal_raw = base64.b64decode(pdf_mod._SEAL_B64_PATH.read_text(encoding="ascii"))
    seal_size = _PilImage.open(io.BytesIO(seal_raw)).size
    assert seal_size == (1200, 1200)
    # 80 mm / 85 mm at 200 DPI, 30 mm tall.
    for template, number, block in (
        ("A", "Q-SEAL-COMP-A-001", (630, 236)),
        ("B", "Q-SEAL-COMP-B-001", (669, 236)),
    ):
        quote = _quote_api(client, number, template=template)
        pdf = _build_pdf(quote["id"], _real_settings())
        sizes = _pdf_image_sizes(pdf)
        assert seal_size not in sizes  # no clean seal original embedded
        assert block in sizes  # the burned-in composite block
        assert "Authorized Signature" in _pdf_text(pdf)


def test_seal_missing_falls_back_to_clean_signature_line(client, monkeypatch):
    import app.services.quote_pdf as pdf_mod

    monkeypatch.setattr(pdf_mod, "_load_seal", lambda settings=None: None)
    quote = _quote_api(client, "Q-SEAL-NONE-001")
    pdf = _build_pdf(quote["id"], _real_settings())
    assert pdf.startswith(b"%PDF")
    assert "Authorized Signature" in _pdf_text(pdf)


def test_template_b_image_column_auto_hides_without_images(client):
    quote = _quote_api(client, "Q-B-IMG-001", template="B")
    text = _pdf_text(_build_pdf(quote["id"], _real_settings()))
    assert "Image" not in text  # whole order has no images: column hidden
    assert "Item" in text and "Customization Details" in text


def test_template_b_image_column_shows_with_real_image(client, tmp_path):
    img_path = tmp_path / "product.png"
    img_path.write_bytes(base64.b64decode(_TINY_PNG_B64))
    # Baseline: template B with no images (logo + seal only, each with a
    # possible transparency mask — compare counts, never exact numbers).
    base = _quote_api(client, "Q-B-IMG-000", template="B")
    base_count = _build_pdf(base["id"], _real_settings()).count(b"/Subtype /Image")
    quote = _quote_api(
        client,
        "Q-B-IMG-002",
        template="B",
        lines=[
            {"description": "Widget with photo", "quantity": 50, "unit_price": 12.00, "unit": "PCS", "image": str(img_path)},
            {"description": "Widget without photo", "quantity": 50, "unit_price": 12.00, "unit": "PCS"},
        ],
    )
    pdf = _build_pdf(quote["id"], _real_settings())
    assert "Image" in _pdf_text(pdf)
    # The product photo adds at least one more embedded image.
    assert pdf.count(b"/Subtype /Image") > base_count
    assert "50 PCS" in _pdf_text(pdf)  # merged quantity + unit


def test_template_a_thumbnail_toggle(client, tmp_path):
    img_path = tmp_path / "product.png"
    img_path.write_bytes(base64.b64decode(_TINY_PNG_B64))
    lines = [
        {"description": "Widget with photo", "quantity": 10, "unit_price": 12.00, "image": str(img_path)},
    ]
    # Baseline: no product images at all (logo + seal only, each with a
    # possible transparency mask — so compare counts, never exact numbers).
    base = _quote_api(client, "Q-A-IMG-000", show_images=True)
    base_count = _build_pdf(base["id"], _real_settings()).count(b"/Subtype /Image")
    on = _quote_api(client, "Q-A-IMG-001", show_images=True, lines=lines)
    pdf_on = _build_pdf(on["id"], _real_settings())
    assert pdf_on.count(b"/Subtype /Image") > base_count  # thumbnail added
    off = _quote_api(client, "Q-A-IMG-002", show_images=False, lines=lines)
    pdf_off = _build_pdf(off["id"], _real_settings())
    assert pdf_off.count(b"/Subtype /Image") == base_count  # toggle off: no thumbnail


def test_template_a_line_subrows_hs_code_and_packing(client):
    quote = _quote_api(
        client,
        "Q-A-SUB-001",
        lines=[
            {
                "description": "Presenter",
                "quantity": 100,
                "unit_price": 25.00,
                "hs_code": "85176290",
                "packing": "20 pcs/ctn",
            }
        ],
    )
    text = _pdf_text(_build_pdf(quote["id"], _real_settings()))
    assert "HS Code: 85176290" in text
    assert "Packing: 20 pcs/ctn" in text


def test_template_b_customization_details(client):
    quote = _quote_api(
        client,
        "Q-B-CUST-001",
        template="B",
        lines=[
            {
                "description": "Custom presenter",
                "quantity": 50,
                "unit_price": 30.00,
                "unit": "PCS",
                "customization": "Matte black finish\nLaser logo on clip",
            }
        ],
    )
    text = _pdf_text(_build_pdf(quote["id"], _real_settings()))
    assert "Matte black finish" in text
    assert "Laser logo on clip" in text
    assert "50 PCS" in text


def test_api_roundtrip_new_fields_and_form_selector(client):
    resp = client.post(
        "/api/quotes",
        json={
            "quote_number": "Q-API-001",
            "currency": "USD",
            "template": "B",
            "lead_time": "15 days after artwork approval",
            "shipping_method": "DHL Express",
            "order_type": "Sample Order",
            "setup_fee": 80,
            "discount": 20,
            "freight": 45,
            "remarks": "Sample order remarks",
            "terms_override": "Only one custom clause",
            "show_images": True,
            "total_cartons": 2,
            "total_gw_kg": 3.5,
            "total_volume_cbm": 0.08,
            "lines": [
                {
                    "description": "Sample presenter",
                    "quantity": 5,
                    "unit_price": 30.00,
                    "unit": "PCS",
                    "hs_code": "85176290",
                    "packing": "5 pcs/ctn",
                    "image": "https://example.com/p.png",
                    "customization": "Black, laser logo",
                }
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["template"] == "B"
    assert data["lead_time"] == "15 days after artwork approval"
    assert data["shipping_method"] == "DHL Express"
    assert data["setup_fee"] == 80.0
    assert data["grand_total"] == 255.0  # 150 + 80 - 20 + 45
    assert data["lines"][0]["hs_code"] == "85176290"
    assert data["lines"][0]["customization"] == "Black, laser logo"
    # Partial update keeps the fields it does not mention.
    upd = client.put(f"/api/quotes/{data['id']}", json={"template": "A"})
    assert upd.status_code == 200, upd.text
    assert upd.json()["template"] == "A"
    assert upd.json()["setup_fee"] == 80.0
    assert upd.json()["lead_time"] == "15 days after artwork approval"
    # The PDF renders in the stored template.
    pdf_resp = client.get(f"/quotes/{data['id']}/pdf")
    assert pdf_resp.status_code == 200
    assert pdf_resp.content.startswith(b"%PDF")
    # The workbench form offers the template selector + new fields.
    form = client.get("/quotes/new")
    assert form.status_code == 200
    for field in (
        'name="template"',
        'value="B"',
        'name="lead_time"',
        'name="port_of_loading"',
        'name="shipping_method"',
        'name="setup_fee"',
        'name="remarks"',
        'name="terms_override"',
        'name="buyer_address"',
        'name="show_images"',
        'name="line_sku"',
        'name="line_hs_code"',
        'name="line_customization"',
        'name="line_image"',
    ):
        assert field in form.text, f"{field} missing from quote form"

# ---- 4. Buyer address + manual-line SKU (2026-11-29) ----
# Quotations show only the Hong Kong registered address (the seller
# Shenzhen office line was removed); the buyer address is filled per
# order and renders as the Address row of the buyer block, hidden when
# empty. Manual lines can carry a handwritten SKU; product lines fall
# back to the catalogue SKU.

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _quote_with_buyer(client, number, buyer_address=None, lines=None):
    """A quote linked to an opportunity, with an optional buyer address."""
    company = _company(client)
    opp = client.post(
        "/api/opportunities",
        json={"company_id": company["id"], "title": "Order", "amount": 100, "currency": "USD"},
    )
    assert opp.status_code == 201, opp.text
    payload = {
        "opportunity_id": opp.json()["id"],
        "quote_number": number,
        "currency": "USD",
        "lines": lines or [{"description": "Widget", "quantity": 10, "unit_price": 100.00}],
    }
    if buyer_address is not None:
        payload["buyer_address"] = buyer_address
    resp = client.post("/api/quotes", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


_BUYER_ADDR = "100 Buyer Street, Suite 5, New York, NY 10001, USA"


def test_pdf_buyer_address_row_shows_when_filled(client):
    quote = _quote_with_buyer(client, "Q-BUYER-001", buyer_address=_BUYER_ADDR)
    assert quote["buyer_address"] == _BUYER_ADDR
    resp = client.get(f"/quotes/{quote['id']}/pdf")
    assert resp.status_code == 200
    text = _pdf_text(resp.content)
    assert "Address" in text
    assert "100 Buyer Street" in text
    assert "Suite 5" in text
    assert "Shenzhen Office:" not in text
    assert not _CJK_RE.search(_pdf_drawn(resp.content))


def test_pdf_buyer_address_row_hidden_when_empty(client):
    quote = _quote_with_buyer(client, "Q-BUYER-002")
    assert quote["buyer_address"] == ""
    resp = client.get(f"/quotes/{quote['id']}/pdf")
    assert resp.status_code == 200
    assert "Address" not in _pdf_drawn(resp.content)


def test_pdf_buyer_address_hk_only_with_real_settings(client):
    quote = _quote_with_buyer(client, "Q-BUYER-003", buyer_address=_BUYER_ADDR)
    pdf = _build_pdf(quote["id"], _real_settings(), buyer_address=_BUYER_ADDR)
    text = _pdf_text(pdf)
    assert "Ho King Commercial Centre" in text  # HK address stays
    assert "Shenzhen Office:" not in text  # seller Shenzhen line is gone
    assert "深圳" not in text
    assert "Address" in text
    assert "100 Buyer Street" in text
    assert not _CJK_RE.search(_pdf_drawn(pdf))


def test_pdf_manual_line_sku_prints_and_product_sku_falls_back(client):
    company = _company(client)
    opp = client.post(
        "/api/opportunities",
        json={"company_id": company["id"], "title": "Order", "amount": 100, "currency": "USD"},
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
            "quote_number": "Q-SKU-001",
            "currency": "USD",
            "lines": [
                {"description": "Custom packaging", "quantity": 1, "unit_price": 5.00, "sku": "HAND-SKU-001"},
                {"product_id": product.json()["id"], "quantity": 2, "unit_price": 25.00},
            ],
        },
    )
    assert quote.status_code == 201, quote.text
    data = quote.json()
    assert data["lines"][0]["sku"] == "HAND-SKU-001"
    assert data["lines"][1]["sku"] == ""
    resp = client.get(f"/quotes/{data['id']}/pdf")
    assert resp.status_code == 200
    # The 24 mm SKU column wraps long SKUs, but only after a hyphen —
    # never mid-word. _pdf_drawn joins the drawn lines with spaces, so
    # a hyphen break reads as "HAND-SKU- 001" / "DEMO- WIDGET".
    drawn = _pdf_drawn(resp.content)
    assert "HAND-SKU- 001" in drawn  # handwritten SKU on the manual line
    assert "DEMO- WIDGET" in drawn  # product line falls back to catalogue SKU
    assert "DEMO-WIDG" not in drawn  # never broken mid-word
    assert "HAND-SKU-00" not in drawn


def test_pdf_long_sku_breaks_only_at_hyphens(client):
    company = _company(client)
    opp = client.post(
        "/api/opportunities",
        json={"company_id": company["id"], "title": "Order", "amount": 100, "currency": "USD"},
    )
    assert opp.status_code == 201, opp.text
    product_ids = {}
    # Product names carry no SKU: the SKU must only appear in the SKU
    # column, so a mid-word break anywhere else cannot fake a failure.
    for sku, name in (
        ("CORE-BUSINESS-22", "Widget A"),
        ("PRIME-STUDIO-24", "Widget B"),
        ("K400", "Widget C"),
    ):
        product = client.post(
            "/api/products",
            json={"name": name, "sku": sku, "default_price": 10.00},
        )
        assert product.status_code == 201, product.text
        product_ids[sku] = product.json()["id"]
    quote = client.post(
        "/api/quotes",
        json={
            "opportunity_id": opp.json()["id"],
            "quote_number": "Q-SKU-LONG-001",
            "currency": "USD",
            "lines": [
                {"product_id": product_ids["CORE-BUSINESS-22"], "quantity": 1, "unit_price": 10.00},
                {"product_id": product_ids["PRIME-STUDIO-24"], "quantity": 1, "unit_price": 10.00},
                {"product_id": product_ids["K400"], "quantity": 1, "unit_price": 10.00},
            ],
        },
    )
    assert quote.status_code == 201, quote.text
    resp = client.get(f"/quotes/{quote.json()['id']}/pdf")
    assert resp.status_code == 200
    drawn = _pdf_drawn(resp.content)
    # No mid-word fragments anywhere.
    assert "CORE-BUSIN" not in drawn
    assert "BUSIN ESS" not in drawn
    assert "PRIME-STUDI" not in drawn
    # Clean hyphen breaks only (lines joined with spaces by _pdf_drawn).
    assert "CORE- BUSINESS- 22" in drawn
    assert "PRIME- STUDIO-24" in drawn
    # A short SKU stays on one line.
    assert "K400" in drawn
    assert "K40 0" not in drawn


# ---- 5. Quote form trade-field dropdowns + guidance (2026-11-30) ----
# Incoterms / ports / shipping method / order type used to be free-text
# inputs. They are now dropdowns (ports: searchable datalists, free
# text still allowed), and the form carries a right-hand guidance
# panel in plain Chinese. All buyer data here is fake.

def test_quote_option_lists_cover_key_ports():
    from app.services.quote_options import (
        DESTINATION_PORTS,
        INCOTERMS_2020,
        LOADING_PORTS,
        ORDER_TYPES,
        SHIPPING_METHODS,
    )

    assert INCOTERMS_2020 == [
        "EXW", "FCA", "CPT", "CIP", "DAP", "DPU", "DDP", "FAS", "FOB", "CFR", "CIF",
    ]
    assert ("Shenzhen", "深圳") in LOADING_PORTS
    assert ("Ningbo", "宁波") in LOADING_PORTS
    assert len(LOADING_PORTS) >= 10
    assert len(DESTINATION_PORTS) >= 100
    assert len({n for n, _ in DESTINATION_PORTS}) == len(DESTINATION_PORTS)
    assert {v for v, _ in SHIPPING_METHODS} == {
        "Air Freight", "Ocean Freight", "Express Courier",
    }
    assert "Sample Order" in {v for v, _ in ORDER_TYPES}


def test_quote_form_trade_dropdowns_and_guidance(client):
    form = client.get("/quotes/new")
    assert form.status_code == 200
    # Incoterms: a select with the full 2020 set, default FOB.
    assert 'name="incoterms"' in form.text
    for code in (
        "EXW", "FCA", "CPT", "CIP", "DAP", "DPU", "DDP", "FAS", "FOB", "CFR", "CIF",
    ):
        assert f'<option value="{code}"' in form.text, f"{code} missing"
    assert '<option value="FOB" selected' in form.text
    # Ports: searchable datalists with Chinese labels.
    assert 'list="loading-ports"' in form.text
    assert 'list="destination-ports"' in form.text
    assert '<option value="Shenzhen" label="深圳">' in form.text
    assert '<option value="Ningbo" label="宁波">' in form.text
    assert '<option value="Los Angeles" label="美国">' in form.text
    assert '<option value="Rotterdam" label="荷兰">' in form.text
    # Shipping method + order type selects.
    assert 'name="shipping_method"' in form.text
    assert '<option value="Air Freight"' in form.text
    assert '<option value="Ocean Freight"' in form.text
    assert '<option value="Express Courier"' in form.text
    assert '<option value="Bulk Order"' in form.text
    assert '<option value="Sample Order"' in form.text
    assert '<option value="Custom Order"' in form.text
    # Right-hand guidance panel, in plain Chinese.
    assert "报价填写指导" in form.text
    assert "运费谁付、风险从哪一刻起" in form.text
    assert "其他页面的填写指导随后补上" in form.text


def test_quote_form_saves_trade_dropdown_values(client):
    resp = client.post(
        "/quotes/new",
        data={
            "quote_number": "Q-TRADE-001",
            "currency": "USD",
            "incoterms": "CIF",
            "port_of_loading": "Ningbo",
            "destination_port": "Rotterdam",
            "shipping_method": "Ocean Freight",
            "order_type": "Bulk Order",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    quote_id = resp.headers["location"].rsplit("/", 1)[-1]
    data = client.get(f"/api/quotes/{quote_id}").json()
    assert data["incoterms"] == "CIF"
    assert data["port_of_loading"] == "Ningbo"
    assert data["destination_port"] == "Rotterdam"
    assert data["shipping_method"] == "Ocean Freight"
    assert data["order_type"] == "Bulk Order"


def test_quote_form_rejects_invalid_trade_values(client):
    for bad in (
        {"incoterms": "XXX"},
        {"shipping_method": "Teleport"},
        {"order_type": "Magic Order"},
    ):
        resp = client.post(
            "/quotes/new",
            data={"quote_number": "Q-TRADE-BAD", "currency": "USD", **bad},
            follow_redirects=False,
        )
        assert resp.status_code == 400, resp.text
        assert "只能从下拉列表里选" in resp.text
    # Nothing was saved.
    assert client.get("/api/quotes", params={"q": "Q-TRADE-BAD"}).json() == []


def test_quote_form_keeps_legacy_trade_values(client):
    # "DHL Express" is the value the old free-text form used; an older
    # quote carrying it must stay editable and submittable.
    quote = client.post(
        "/api/quotes",
        json={
            "quote_number": "Q-TRADE-LEGACY",
            "shipping_method": "DHL Express",
            "order_type": "Sample Order",
            "incoterms": "FOB",
        },
    )
    assert quote.status_code == 201, quote.text
    qid = quote.json()["id"]
    form = client.get(f"/quotes/{qid}/edit")
    assert form.status_code == 200
    assert '<option value="DHL Express" selected' in form.text
    # Re-saving with the legacy value unchanged works.
    resp = client.post(
        f"/quotes/{qid}/edit",
        data={
            "quote_number": "Q-TRADE-LEGACY",
            "currency": "USD",
            "incoterms": "FOB",
            "shipping_method": "DHL Express",
            "order_type": "Sample Order",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    assert (
        client.get(f"/api/quotes/{qid}").json()["shipping_method"] == "DHL Express"
    )


def test_quote_form_edit_rejects_invalid_incoterms(client):
    quote = client.post(
        "/api/quotes",
        json={"quote_number": "Q-TRADE-EDIT", "incoterms": "FOB"},
    )
    assert quote.status_code == 201, quote.text
    qid = quote.json()["id"]
    resp = client.post(
        f"/quotes/{qid}/edit",
        data={
            "quote_number": "Q-TRADE-EDIT",
            "currency": "USD",
            "incoterms": "NOT-A-TERM",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 400, resp.text
    assert "只能从下拉列表里选" in resp.text
    # The original value is untouched.
    assert client.get(f"/api/quotes/{qid}").json()["incoterms"] == "FOB"
