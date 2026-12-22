"""Proforma invoices + sales contracts (app/services/documents.py,
app/services/contract_pdf.py).

Generated from a confirmed quote: the PI reuses the template-A quote
renderer (title PROFORMA INVOICE, PI number, bank block, composite
seal block with the PI number as watermark); the contract is a new
bilingual (EN + ZH) PDF with the standard foreign-trade clauses,
HKIAC arbitration in Hong Kong, and the composite seal block with the
contract number as watermark. Both documents are frozen snapshots —
editing the quote afterwards must not change an issued document.

Tests use clearly-FAKE bank values (never real data) via
tests.test_quote_pdf._bank_settings.
"""

import re
from datetime import date

import pytest

from app.database import SessionLocal
from app.models import DocSequence, ProformaInvoice, Quote, SalesContract
from app.services.contract_pdf import DEFAULT_CLAUSES
from app.services.documents import (
    create_proforma_invoice,
    create_sales_contract,
    proforma_invoice_pdf,
    sales_contract_pdf,
)
from tests.test_quote_pdf import (
    _bank_settings,
    _pdf_drawn,
    _pdf_image_sizes,
    _pdf_text,
    _quote_with_lines,
)

YEAR = date.today().year
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _doc_settings():
    """_bank_settings (clearly-FAKE bank values) with the company name
    as configured on the real server (COMPANY_NAME in the server .env
    is "RIEL TECHNOLOGY CO., LIMITED"; the shared _real_settings
    fixture uses the short name "GNKER")."""
    settings = _bank_settings()
    settings.company_name = "RIEL TECHNOLOGY CO., LIMITED"
    return settings


def _cjk_available() -> bool:
    """True when a real CJK font registered (server: wqy-microhei).
    The dev VM only has CFF-outlined Noto CJK, which ReportLab
    rejects, so the renderer falls back to Helvetica there and
    Chinese glyphs are dropped — the suite must not assert on
    embedded CJK in that case."""
    from app.services.quote_pdf import _register_fonts

    return _register_fonts() != "Helvetica"


def _quote_with_buyer(client, tag="A"):
    """A quote with lines + a real contact person (Jane Buyer) linked
    to the opportunity, so the buyer block is fully exercised. ``tag``
    keeps the quote number / product SKU unique when a test builds
    more than one quote in the same (fresh-per-test) database."""
    company = client.post(
        "/api/companies",
        json={"name": f"Acme Trading Co. {tag}", "country": "United States", "type": "Distributor"},
    )
    assert company.status_code == 201, company.text
    person = client.post(
        "/api/people",
        json={
            "company_id": company.json()["id"],
            "name": "Jane Buyer",
            "email": "jane@acme.example",
            "phone": "+1 555 0100",
        },
    )
    assert person.status_code == 201, person.text
    opp = client.post(
        "/api/opportunities",
        json={
            "company_id": company.json()["id"],
            "person_id": person.json()["id"],
            "title": f"Demo order {tag}",
            "amount": 12500,
            "currency": "USD",
        },
    )
    assert opp.status_code == 201, opp.text
    product = client.post(
        "/api/products",
        json={"name": "Demo Widget", "sku": f"DEMO-WIDGET-{tag}", "default_price": 25.00},
    )
    assert product.status_code == 201, product.text
    quote = client.post(
        "/api/quotes",
        json={
            "opportunity_id": opp.json()["id"],
            "quote_number": f"Q-DOC-{tag}",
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
    assert quote.json()["total"] == 10600.00
    return quote.json()


def _pi_for_quote(client, tag="A", quote=None):
    """A quote with lines + buyer, and its PI (fake bank settings)."""
    if quote is None:
        quote = _quote_with_buyer(client, tag)
    db = SessionLocal()
    try:
        orm = db.get(Quote, quote["id"])
        pi = create_proforma_invoice(db, orm, _doc_settings())
        return pi
    finally:
        db.close()


def _contract_for_quote(client, tag="A", quote=None):
    if quote is None:
        quote = _quote_with_buyer(client, tag)
    db = SessionLocal()
    try:
        orm = db.get(Quote, quote["id"])
        contract = create_sales_contract(db, orm, _doc_settings())
        return contract
    finally:
        db.close()


# ---- Numbering ----


def test_pi_numbers_run_in_sequence(client):
    pi1 = _pi_for_quote(client, tag="A")
    pi2 = _pi_for_quote(client, tag="B")
    assert pi1.pi_number == f"PI-{YEAR}-001"
    assert pi2.pi_number == f"PI-{YEAR}-002"
    assert pi1.pi_number != pi2.pi_number


def test_contract_numbers_run_in_sequence(client):
    c1 = _contract_for_quote(client, tag="A")
    c2 = _contract_for_quote(client, tag="B")
    assert c1.contract_number == f"GNKER-{YEAR}-001"
    assert c2.contract_number == f"GNKER-{YEAR}-002"


def test_number_allocation_retries_past_a_collision(client):
    """A PI number that already exists (sequence out of sync) must not
    loop on the same number: the sequence advance is committed on its
    own, so the retry allocates the next free number."""
    quote = _quote_with_buyer(client, tag="A")
    db = SessionLocal()
    try:
        # A PI row that the sequence does not know about.
        db.add(
            ProformaInvoice(
                pi_number=f"PI-{YEAR}-001",
                quote_id=quote["id"],
                snapshot="{}",
            )
        )
        db.commit()
        orm = db.get(Quote, quote["id"])
        pi = create_proforma_invoice(db, orm, _doc_settings())
        assert pi.pi_number == f"PI-{YEAR}-002"
    finally:
        db.close()


# ---- Frozen snapshot ----


def test_pi_snapshot_computes_amount_when_stored_amount_is_null(client):
    """The stored line amount is normally kept in sync on write, but a
    row written outside the API can carry NULL — the snapshot must
    still freeze quantity x unit_price, not $0.00."""
    from app.models import QuoteLineItem

    quote = _quote_with_buyer(client, tag="A")
    db = SessionLocal()
    try:
        db.query(QuoteLineItem).filter(
            QuoteLineItem.quote_id == quote["id"]
        ).update({"amount": None})
        db.commit()
        orm = db.get(Quote, quote["id"])
        pi = create_proforma_invoice(db, orm, _doc_settings())
        assert pi.data["lines"][0]["amount"] == 10000.0
        assert pi.data["lines"][1]["amount"] == 600.0
    finally:
        db.close()
    pdf = proforma_invoice_pdf(pi, _doc_settings())
    assert "$10,600.00" in _pdf_text(pdf)


def test_pi_is_a_frozen_snapshot(client):
    pi = _pi_for_quote(client)
    assert pi.data["buyer"]["company"] == "Acme Trading Co. A"
    assert pi.data["lines"][0]["amount"] == 10000.0
    # Edit the quote afterwards: new price + new buyer address.
    quote_id = pi.quote_id
    resp = client.put(
        f"/api/quotes/{quote_id}",
        json={
            "buyer_address": "999 Changed Street, Nowhere",
            "lines": [
                {"description": "Demo Widget", "quantity": 400, "unit_price": 99.00},
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    # The issued PI is unchanged — snapshot and re-rendered PDF.
    db = SessionLocal()
    try:
        stored = db.get(ProformaInvoice, pi.id)
        assert stored.data["lines"][0]["amount"] == 10000.0
        assert stored.data["buyer"]["address"] == ""
        assert "999 Changed Street" not in stored.snapshot
    finally:
        db.close()
    pdf = proforma_invoice_pdf(pi, _doc_settings())
    text = _pdf_text(pdf)
    assert "$10,600.00" in text
    assert "$39,600.00" not in text
    assert "999 Changed Street" not in text


def test_contract_snapshot_freezes_clauses_and_amount(client):
    contract = _contract_for_quote(client)
    assert len(contract.data["clauses"]) == 11
    assert contract.data["clauses"][0]["title_en"] == "Product & Quality"
    assert contract.data["clauses"][0]["title_zh"] == "产品与质量"
    assert contract.data["lines"][0]["amount"] == 10000.0
    # Edit the quote afterwards; the contract snapshot does not move.
    resp = client.put(
        f"/api/quotes/{contract.quote_id}",
        json={"lines": [{"description": "Demo Widget", "quantity": 1, "unit_price": 1.00}]},
    )
    assert resp.status_code == 200, resp.text
    db = SessionLocal()
    try:
        stored = db.get(SalesContract, contract.id)
        assert stored.data["lines"][0]["amount"] == 10000.0
        assert len(stored.data["clauses"]) == 11
    finally:
        db.close()


# ---- PI PDF ----


def test_pi_pdf_renders_template_a_content(client):
    quote = _quote_with_buyer(client)
    resp = client.put(
        f"/api/quotes/{quote['id']}",
        json={"buyer_address": "100 Buyer Street, New York, NY 10001, United States"},
    )
    assert resp.status_code == 200, resp.text
    pi = _pi_for_quote(client, quote=quote)
    pdf = proforma_invoice_pdf(pi, _doc_settings())
    assert pdf.startswith(b"%PDF")
    text = _pdf_text(pdf)
    drawn = _pdf_drawn(pdf)
    for expected in (
        "PROFORMA INVOICE",
        f"PI-{YEAR}-001",
        "PI No.",
        "PI Date",
        "Acme Trading Co.",
        "Jane Buyer",
        "100 Buyer Street",
        "United States",
        "RIEL TECHNOLOGY CO., LIMITED",
        "GRAND TOTAL (USD)",
        "$10,600.00",
        "Bank Details",
        "Test Bank Ltd",
        "TEST BENEFICIARY",
        "TEST-ONLY-0000",
        "TESTSWIFTXXX",
        "Authorized Signature",
        # The bank block + terms push this fixture to 2 pages.
        "PI No. PI-2026-001 | RIEL TECHNOLOGY CO., LIMITED",
        "Page 1 of 2",
        "Page 2 of 2",
    ):
        assert expected in text, f"{expected!r} missing from PI PDF text"
    # The PI is an English document: zero Chinese characters.
    assert not _CJK_RE.search(drawn), "PI PDF must stay 0 Chinese characters"
    # It is a PI, not a quotation: no quotation title anywhere.
    assert "QUOTATION" not in text
    # The composite seal block is embedded (logo + seal block); the
    # clean seal original (1200x1200) is never its own image. The logo
    # carries an smask, so the raw /Subtype count is 3, not 2 — use
    # the image sizes instead.
    sizes = _pdf_image_sizes(pdf)
    assert (1200, 1200) not in sizes
    assert (630, 236) in sizes


def test_contract_sign_date_defaults_to_today(client):
    contract = _contract_for_quote(client)
    assert contract.sign_date == date.today()
    assert contract.data["sign_date"] == date.today().isoformat()


def test_contract_pdf_is_bilingual_with_hkiac_arbitration(client):
    contract = _contract_for_quote(client)
    pdf = sales_contract_pdf(contract, _doc_settings())
    assert pdf.startswith(b"%PDF")
    text = _pdf_text(pdf)
    for expected in (
        "SALES CONTRACT",
        f"GNKER-{YEAR}-001",
        "Contract No.",
        "Acme Trading Co.",
        "RIEL TECHNOLOGY CO., LIMITED",
        "Hong Kong International",
        "GRAND TOTAL (USD)",
        "$10,600.00",
        "Date of Signing",
        date.today().strftime("%d %b %Y"),
        "Authorized Signature",
        "Contract No. GNKER-2026-001 | RIEL TECHNOLOGY CO., LIMITED",
        "Page 1 of",
    ):
        assert expected in text, f"{expected!r} missing from contract PDF text"
    # The arbitration clause names HKIAC and its rules. The full
    # institution name spans a page break in this fixture, so the
    # halves are asserted separately (the footer sits between them in
    # the extracted text, but the PDF itself is continuous).
    assert "Arbitration Centre (HKIAC)" in text
    assert "HKIAC Administered Arbitration Rules" in text
    # Bank details live on the PI only — never on the contract.
    assert "Bank Details" not in text
    assert "TEST-ONLY-0000" not in text
    assert "TESTSWIFTXXX" not in text
    # Bilingual clause titles are frozen in the snapshot (Chinese is
    # drawn with the CJK font, so the PDF carries the font, not
    # literal UTF-8 in the content streams).
    titles_zh = [c["title_zh"] for c in contract.data["clauses"]]
    assert titles_zh[0] == "产品与质量"
    assert titles_zh[8] == "仲裁"
    assert titles_zh[9] == "适用法律"
    # A real CJK font is embedded for the Chinese — but only where one
    # registered (the dev VM has no usable CJK font; the server does).
    if _cjk_available():
        assert b"CJK" in pdf
    # The composite seal block is embedded; the clean seal original
    # (1200x1200) is never its own image.
    sizes = _pdf_image_sizes(pdf)
    assert (1200, 1200) not in sizes
    assert (630, 236) in sizes


def test_contract_default_clauses_cover_the_required_topics():
    titles_en = [c["title_en"] for c in DEFAULT_CLAUSES]
    assert titles_en == [
        "Product & Quality",
        "Quantity, Price & Total Amount",
        "Payment",
        "Delivery & Shipment",
        "Packing",
        "Inspection",
        "Claims",
        "Force Majeure",
        "Arbitration",
        "Governing Law",
        "Effectiveness & Miscellaneous",
    ]
    arbitration = DEFAULT_CLAUSES[8]
    assert "Hong Kong International Arbitration Centre" in arbitration["body_en"]
    assert "Hong Kong" in arbitration["body_en"]
    assert "HKIAC Administered Arbitration Rules" in arbitration["body_en"]


# ---- Routes ----


def test_generate_routes_and_pages(client):
    quote = _quote_with_lines(client)
    qid = quote["id"]

    # Quote detail page offers both generation actions.
    resp = client.get(f"/quotes/{qid}")
    assert resp.status_code == 200
    assert "生成形式发票" in resp.text
    assert "生成销售合同" in resp.text

    # Generate a PI from the quote.
    resp = client.post(f"/quotes/{qid}/generate-pi", follow_redirects=False)
    assert resp.status_code == 303, resp.text
    pi_url = resp.headers["location"]
    assert pi_url.startswith("/sales-docs/pi/")
    resp = client.get(pi_url)
    assert resp.status_code == 200
    assert f"PI-{YEAR}-001" in resp.text
    pi_id = pi_url.rsplit("/", 1)[-1]
    resp = client.get(f"/sales-docs/pi/{pi_id}/pdf")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/pdf"
    assert resp.content.startswith(b"%PDF")

    # Generate a contract with an explicit signing date.
    resp = client.post(
        f"/quotes/{qid}/generate-contract",
        data={"sign_date": "2026-12-01"},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    contract_url = resp.headers["location"]
    assert contract_url.startswith("/sales-docs/contracts/")
    resp = client.get(contract_url)
    assert resp.status_code == 200
    assert f"GNKER-{YEAR}-001" in resp.text
    assert "2026-12-01" in resp.text
    contract_id = contract_url.rsplit("/", 1)[-1]
    resp = client.get(f"/sales-docs/contracts/{contract_id}/pdf")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/pdf"

    # The documents list shows both.
    resp = client.get("/sales-docs")
    assert resp.status_code == 200
    assert f"PI-{YEAR}-001" in resp.text
    assert f"GNKER-{YEAR}-001" in resp.text

    # A second contract with no date defaults to today.
    resp = client.post(
        f"/quotes/{qid}/generate-contract",
        data={"sign_date": ""},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    resp = client.get(resp.headers["location"])
    assert resp.status_code == 200
    assert date.today().isoformat() in resp.text


def test_generate_on_missing_quote_redirects(client):
    assert client.post("/quotes/99999/generate-pi", follow_redirects=False).status_code == 303
    assert client.post("/quotes/99999/generate-contract", follow_redirects=False).status_code == 303
    assert client.get("/sales-docs/pi/99999/pdf").status_code == 404
    assert client.get("/sales-docs/contracts/99999/pdf").status_code == 404


# ---- Migration ----


def test_migration_creates_documents_tables(tmp_path, monkeypatch):
    """The 109efcf2818e migration: upgrade to head, single head, and a
    downgrade/upgrade round trip on a throwaway SQLite file.

    Head is now b8e4f2a6c913 (presenter spec fields); the
    downgrade still walks back through it to f69ba8dc9e3b.
    """
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect

    db_url = f"sqlite:///{tmp_path}/docs-mig.sqlite3"
    monkeypatch.setenv("DATABASE_URL", db_url)
    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    assert ScriptDirectory.from_config(cfg).get_heads() == ["c9d8e7f6a501"]  # messenger channel migration
    command.upgrade(cfg, "head")
    inspector = inspect(create_engine(db_url))
    for table in ("document_sequences", "proforma_invoices", "sales_contracts"):
        assert table in inspector.get_table_names(), f"{table} missing after upgrade"
    command.downgrade(cfg, "f69ba8dc9e3b")
    assert "proforma_invoices" not in inspect(create_engine(db_url)).get_table_names()
    command.upgrade(cfg, "head")
    assert "sales_contracts" in inspect(create_engine(db_url)).get_table_names()
