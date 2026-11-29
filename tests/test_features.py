"""Feature tests: sourcing cost price + margin, quote PDF, products +
quote lines, customer timeline, Excel import/export, sales funnel,
17track links and WhatsApp shortcuts."""

from io import BytesIO

from openpyxl import Workbook

from app.services.excel import COMPANY_HEADERS



def _company(client, name="Acme Trading Co."):
    resp = client.post(
        "/api/companies",
        json={"name": name, "country": "United States", "type": "Distributor"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _opportunity(client, company_id, title="Demo order — 500 units", stage=None, amount=12500):
    payload = {
        "company_id": company_id,
        "title": title,
        "amount": amount,
        "currency": "USD",
        "probability": 60,
    }
    if stage:
        payload["stage"] = stage
    resp = client.post("/api/opportunities", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


# ---- 0. Sourcing cost price + margin ----

def test_cost_price_in_api_and_by_sku(client):
    item = client.post(
        "/api/sourcing",
        json={
            "sku": "COST-001",
            "title": "Demo Widget Pro",
            "source_platform": "Amazon",
            "source_price": 29.99,
            "source_currency": "USD",
            "supplier_price": 12.50,
            "supplier_currency": "USD",
            "cost_price": 10.50,
            "cost_currency": "USD",
        },
    )
    assert item.status_code == 201, item.text
    assert item.json()["cost_price"] == 10.50

    found = client.get("/api/sourcing/by-sku/COST-001")
    assert found.status_code == 200
    data = found.json()
    assert data["cost_price"] == 10.50
    assert data["cost_currency"] == "USD"
    assert data["purchase_price"] == 12.50

    # Detail page shows the cost price and the margin (29.99 - 10.50).
    page = client.get(f"/sourcing/{item.json()['id']}")
    assert page.status_code == 200
    assert "采购成本价" in page.text
    assert "10.50" in page.text
    assert "19.49" in page.text  # margin amount

    # List page shows the cost price column.
    assert "10.50" in client.get("/sourcing").text


def test_margin_is_none_when_currencies_differ(client):
    item = client.post(
        "/api/sourcing",
        json={
            "sku": "COST-002",
            "title": "Demo Gadget",
            "source_price": 29.99,
            "source_currency": "USD",
            "cost_price": 10.50,
            "cost_currency": "EUR",
        },
    )
    assert item.status_code == 201, item.text
    page = client.get(f"/sourcing/{item.json()['id']}")
    assert page.status_code == 200
    assert "毛利" not in page.text  # never mixes currencies


# ---- 1. Quote PDF ----

def _quote_with_lines(client):
    company = _company(client)
    opp = _opportunity(client, company["id"])
    product = client.post(
        "/api/products",
        json={"name": "Demo Widget", "sku": "DEMO-WIDGET", "default_price": 25.00},
    )
    assert product.status_code == 201, product.text
    quote = client.post(
        "/api/quotes",
        json={
            "opportunity_id": opp["id"],
            "quote_number": "Q-PDF-001",
            "currency": "USD",
            "incoterms": "FOB",
            "moq": 100,
            "payment_terms": "T/T",
            "lines": [
                {
                    "product_id": product.json()["id"],
                    "quantity": 400,
                    "unit_price": 25.00,
                },
                {"description": "Custom packaging", "quantity": 400, "unit_price": 1.50},
            ],
        },
    )
    assert quote.status_code == 201, quote.text
    return quote.json()


def test_quote_pdf_returns_pdf(client):
    quote = _quote_with_lines(client)
    assert quote["total"] == 10600.00  # 400*25 + 400*1.5
    assert len(quote["lines"]) == 2

    resp = client.get(f"/quotes/{quote['id']}/pdf")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("application/pdf")
    assert resp.content.startswith(b"%PDF")
    assert len(resp.content) > 1000

    # Detail page links the PDF and shows the line total.
    page = client.get(f"/quotes/{quote['id']}")
    assert page.status_code == 200
    assert "下载 PDF" in page.text
    assert "$10,600.00" in page.text


def test_quote_without_lines_uses_header_amount(client):
    company = _company(client)
    opp = _opportunity(client, company["id"])
    quote = client.post(
        "/api/quotes",
        json={"opportunity_id": opp["id"], "quote_number": "Q-PDF-002", "amount": 5000},
    )
    assert quote.status_code == 201, quote.text
    assert quote.json()["total"] == 5000.0
    resp = client.get(f"/quotes/{quote.json()['id']}/pdf")
    assert resp.status_code == 200
    assert resp.content.startswith(b"%PDF")


# ---- 2. Products + quote lines ----

def test_product_crud_and_quote_line_totals(client):
    product = client.post(
        "/api/products",
        json={
            "name": "Demo Widget",
            "sku": "W-1",
            "category": "Demo",
            "spec": "Fictional demo product.",
            "unit": "pc",
            "default_price": 25.00,
        },
    )
    assert product.status_code == 201, product.text
    product = product.json()

    dup = client.post("/api/products", json={"name": "Other", "sku": "W-1"})
    assert dup.status_code == 400

    company = _company(client)
    opp = _opportunity(client, company["id"])
    quote = client.post(
        "/api/quotes",
        json={"opportunity_id": opp["id"], "quote_number": "Q-LINE-001"},
    )
    assert quote.status_code == 201, quote.text
    quote = quote.json()

    # Adding a product line auto-fills description + price from the catalogue.
    line = client.post(
        f"/api/quotes/{quote['id']}/lines",
        json={"product_id": product["id"], "quantity": 10},
    )
    assert line.status_code == 201, line.text
    assert line.json()["description"] == "Demo Widget"
    assert line.json()["unit_price"] == 25.00
    assert line.json()["amount"] == 250.00

    updated = client.get(f"/api/quotes/{quote['id']}")
    assert updated.json()["total"] == 250.00

    deleted = client.delete(
        f"/api/quotes/{quote['id']}/lines/{line.json()['id']}"
    )
    assert deleted.status_code == 200
    assert client.get(f"/api/quotes/{quote['id']}").json()["total"] is None

    page = client.get("/products")
    assert page.status_code == 200
    assert "Demo Widget" in page.text


def test_quote_form_with_lines(client):
    company = _company(client)
    opp = _opportunity(client, company["id"])
    product = client.post(
        "/api/products",
        json={"name": "Demo Widget", "sku": "W-2", "default_price": 10.00},
    ).json()
    resp = client.post(
        "/quotes/new",
        data={
            "opportunity_id": str(opp["id"]),
            "quote_number": "Q-FORM-001",
            "currency": "USD",
            "line_product_id": [str(product["id"]), ""],
            "line_description": ["", "Manual row"],
            "line_quantity": ["5", "2"],
            "line_unit_price": ["", "3.00"],
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    quote_id = resp.headers["location"].rsplit("/", 1)[-1]
    quote = client.get(f"/api/quotes/{quote_id}").json()
    assert quote["total"] == 56.00  # 5*10 + 2*3
    assert len(quote["lines"]) == 2


def test_quote_form_saves_buyer_address_and_line_sku(client):
    company = _company(client)
    opp = _opportunity(client, company["id"])
    product = client.post(
        "/api/products",
        json={"name": "Demo Widget", "sku": "W-2", "default_price": 10.00},
    ).json()
    resp = client.post(
        "/quotes/new",
        data={
            "opportunity_id": str(opp["id"]),
            "quote_number": "Q-FORM-SKU-001",
            "currency": "USD",
            "buyer_address": "100 Buyer Street, New York, NY 10001, USA",
            "line_product_id": [str(product["id"]), ""],
            "line_sku": ["W-2", "HAND-SKU-001"],
            "line_description": ["", "Manual row"],
            "line_quantity": ["5", "2"],
            "line_unit_price": ["", "3.00"],
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    quote_id = resp.headers["location"].rsplit("/", 1)[-1]
    quote = client.get(f"/api/quotes/{quote_id}").json()
    assert quote["buyer_address"] == "100 Buyer Street, New York, NY 10001, USA"
    assert quote["lines"][0]["sku"] == "W-2"
    assert quote["lines"][1]["sku"] == "HAND-SKU-001"
    # Edit via the form: change the buyer address and the manual SKU.
    resp = client.post(
        f"/quotes/{quote_id}/edit",
        data={
            "opportunity_id": str(opp["id"]),
            "quote_number": "Q-FORM-SKU-001",
            "currency": "USD",
            "buyer_address": "200 Other Road, Boston, MA 02101, USA",
            "line_product_id": [str(product["id"]), ""],
            "line_sku": ["W-2", "HAND-SKU-002"],
            "line_description": ["", "Manual row"],
            "line_quantity": ["5", "2"],
            "line_unit_price": ["", "3.00"],
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    quote = client.get(f"/api/quotes/{quote_id}").json()
    assert quote["buyer_address"] == "200 Other Road, Boston, MA 02101, USA"
    assert quote["lines"][1]["sku"] == "HAND-SKU-002"
    # API partial update also accepts the new fields.
    upd = client.put(
        f"/api/quotes/{quote_id}",
        json={"buyer_address": "300 Third Ave, Chicago, IL 60601, USA"},
    )
    assert upd.status_code == 200, upd.text
    assert upd.json()["buyer_address"] == "300 Third Ave, Chicago, IL 60601, USA"


def test_quote_without_opportunity(client):
    # Opportunity is optional since 2026-11-29: a quote opens fine with
    # no opportunity, the detail page shows "—" for 商机/客户, the PDF
    # still downloads, and an opportunity can be linked later on edit.
    quote = client.post(
        "/api/quotes",
        json={"quote_number": "Q-NO-OPP-001", "amount": 100},
    )
    assert quote.status_code == 201, quote.text
    quote = quote.json()
    assert quote["opportunity_id"] is None

    page = client.get(f"/quotes/{quote['id']}")
    assert page.status_code == 200
    assert "<dt>商机</dt><dd>—</dd>" in page.text
    assert "<dt>客户</dt><dd>—</dd>" in page.text

    resp = client.get(f"/quotes/{quote['id']}/pdf")
    assert resp.status_code == 200
    assert resp.content.startswith(b"%PDF")

    # The HTML form also accepts a blank opportunity.
    resp = client.post(
        "/quotes/new",
        data={"opportunity_id": "", "quote_number": "Q-NO-OPP-002", "currency": "USD"},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    quote_id = resp.headers["location"].rsplit("/", 1)[-1]
    assert client.get(f"/api/quotes/{quote_id}").json()["opportunity_id"] is None

    # Linking an opportunity later on edit works, and the old flow
    # (create with an opportunity) is unchanged.
    company = _company(client)
    opp = _opportunity(client, company["id"])
    resp = client.post(
        f"/quotes/{quote['id']}/edit",
        data={
            "opportunity_id": str(opp["id"]),
            "quote_number": "Q-NO-OPP-001",
            "currency": "USD",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    assert client.get(f"/api/quotes/{quote['id']}").json()["opportunity_id"] == opp["id"]
    page = client.get(f"/quotes/{quote['id']}")
    assert "Demo order" in page.text


# ---- 3. Customer timeline ----

def test_timeline_records_and_renders(client):
    company = _company(client)
    opp = _opportunity(client, company["id"])
    quote = client.post(
        "/api/quotes",
        json={"opportunity_id": opp["id"], "quote_number": "Q-TL-001", "amount": 100},
    )
    assert quote.status_code == 201, quote.text
    sample = client.post(
        "/api/samples",
        json={"opportunity_id": opp["id"], "product_name": "Demo Widget", "quantity": 2},
    )
    assert sample.status_code == 201, sample.text

    note = client.post(
        f"/companies/{company['id']}/notes",
        data={
            "type": "电话",
            "content": "Called the buyer about the 500-unit order.",
            "opportunity_id": str(opp["id"]),
        },
        follow_redirects=False,
    )
    assert note.status_code == 303, note.text

    page = client.get(f"/companies/{company['id']}")
    assert page.status_code == 200
    assert "Called the buyer about the 500-unit order." in page.text
    assert "沟通 · 电话" in page.text
    assert "Demo order" in page.text
    assert "Q-TL-001" in page.text
    assert "Demo Widget" in page.text


# ---- 4. Excel import/export ----

def _workbook_bytes(rows):
    wb = Workbook()
    ws = wb.active
    ws.append(COMPANY_HEADERS)
    for row in rows:
        ws.append(row)
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_excel_export_and_import_roundtrip(client):
    company = _company(client, "Export Co")
    _opportunity(client, company["id"])
    client.post(
        "/api/sourcing",
        json={"sku": "XL-001", "title": "Demo Widget", "cost_price": 10.50},
    )

    for url in ("/companies/export.xlsx", "/opportunities/export.xlsx", "/sourcing/export.xlsx"):
        resp = client.get(url)
        assert resp.status_code == 200, url
        assert resp.content[:2] == b"PK"  # zip container = xlsx

    tpl = client.get("/companies/import-template.xlsx")
    assert tpl.status_code == 200
    assert tpl.content[:2] == b"PK"

    data = _workbook_bytes(
        [
            ["Import Co One", "Distributor", "United States", "https://example.com",
             "one@example.com", "+1 555 010 0001", "first import"],
            ["Import Co One", "Distributor", "United States", "", "", "", ""],
            ["", "Retailer", "Germany", "", "", "", ""],
            ["Import Co Two", "Retailer", "Germany", "", "", "", ""],
        ]
    )
    resp = client.post(
        "/companies/import",
        files={"file": ("companies.xlsx", data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert resp.status_code == 200, resp.text
    assert "成功导入 <strong>2</strong> 家" in resp.text
    assert "公司已存在，跳过" in resp.text
    assert "公司名为空" in resp.text

    listed = client.get("/api/companies?q=Import")
    names = [c["name"] for c in listed.json()]
    assert "Import Co One" in names
    assert "Import Co Two" in names
    assert len(names) == 2


def test_excel_import_rejects_non_xlsx(client):
    resp = client.post(
        "/companies/import",
        files={"file": ("companies.csv", b"a,b,c", "text/csv")},
    )
    assert resp.status_code == 400
    assert "只接受 .xlsx 文件" in resp.text


# ---- 5. Sales funnel ----

def test_funnel_stats_and_reports_page(client):
    company = _company(client)
    _opportunity(client, company["id"], title="Won deal", stage="成交", amount=10000)
    _opportunity(client, company["id"], title="Lost deal", stage="丢单", amount=5000)
    _opportunity(client, company["id"], title="Open deal", stage="谈判", amount=8000)

    data = client.get("/api/reports/funnel").json()
    by_stage = {s["stage"]: s for s in data["by_stage"]}
    assert by_stage["成交"]["count"] == 1
    assert by_stage["成交"]["amounts"]["USD"] == 10000.0
    assert by_stage["谈判"]["amounts"]["USD"] == 8000.0
    assert data["win_rate"] == 50.0
    assert data["open_total"]["USD"] == 8000.0

    page = client.get("/reports")
    assert page.status_code == 200
    assert "赢单率" in page.text
    assert "50.0%" in page.text

    summary = client.get("/api/dashboard/summary").json()
    funnel = {s["stage"]: s for s in summary["funnel"]}
    assert funnel["成交"]["count"] == 1
    assert funnel["谈判"]["count"] == 1


# ---- 6. Tracking link + 7. WhatsApp ----

def test_sample_detail_has_tracking_link(client):
    company = _company(client)
    opp = _opportunity(client, company["id"])
    sample = client.post(
        "/api/samples",
        json={
            "opportunity_id": opp["id"],
            "product_name": "Demo Widget",
            "quantity": 1,
            "tracking_number": "TRACK123456",
        },
    )
    assert sample.status_code == 201, sample.text
    page = client.get(f"/samples/{sample.json()['id']}")
    assert page.status_code == 200
    assert "t.17track.net" in page.text
    assert "TRACK123456" in page.text


def test_whatsapp_links_on_people_list(client):
    company = _company(client)
    person = client.post(
        "/api/people",
        json={
            "company_id": company["id"],
            "name": "John Doe",
            "phone": "+1 555 010 1234",
        },
    )
    assert person.status_code == 201, person.text
    no_code = client.post(
        "/api/people",
        json={
            "company_id": company["id"],
            "name": "Jane Smith",
            "phone": "5550105678",
        },
    )
    assert no_code.status_code == 201, no_code.text

    page = client.get("/people")
    assert page.status_code == 200
    assert "https://wa.me/15550101234" in page.text
    assert "https://wa.me/5550105678" in page.text
    assert "号码没有国家码" in page.text  # the no-country-code tooltip
