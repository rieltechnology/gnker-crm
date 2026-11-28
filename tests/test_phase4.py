"""Phase 4 tests — iron rule, pricing, export files, collector API.

Fee rates are seeded from the same JSON the migration uses, so these
tests prove the shipped data, not a copy of it.
"""

import io

import pytest
from openpyxl import load_workbook

from app.database import SessionLocal
from app.models import (
    ApiToken,
    ExportLog,
    FeeRate,
    SourcingItem,
    SourcingPlatformPrice,
    User,
)
from app.models.platform_export import allowed_targets, generate_api_token
from app.models.sourcing import SourcingStatus
from app.services import platform_export as export_service
from app.services import pricing as pricing_service
from app.services.api_tokens import hash_token, verify_token


@pytest.fixture()
def seeded_db():
    """Insert the canonical fee-rate seed rows into the fresh test DB."""
    from datetime import date

    db = SessionLocal()
    for row in pricing_service.load_seed_fee_rates():
        effective = row.get("effective_date")
        db.add(
            FeeRate(
                platform=row["platform"],
                category=row.get("category", ""),
                fulfillment_mode=row.get("fulfillment_mode", ""),
                commission_pct=row.get("commission_pct"),
                commission_min=row.get("commission_min"),
                transaction_fee_pct=row.get("transaction_fee_pct"),
                fixed_fee=row.get("fixed_fee"),
                fulfillment_fee=row.get("fulfillment_fee"),
                currency=row.get("currency", "USD"),
                tiers_json=row.get("tiers_json", "[]"),
                version=row.get("version", "2026-11-28"),
                effective_date=date.fromisoformat(effective) if effective else None,
                source=row.get("source", ""),
                notes=row.get("notes", ""),
                is_active=True,
            )
        )
    db.commit()
    db.close()
    yield
    # conftest drops all tables after each test.


def make_item(db, sku="TST-001", source_platform="Walmart", **overrides):
    item = SourcingItem(
        sku=sku,
        title="Test Widget Pro",
        source_platform=source_platform,
        source_url=f"https://example.com/products/{sku.lower()}",
        source_price=29.99,
        source_currency="USD",
        cost_price=10.50,
        cost_currency="USD",
        description="A sturdy test widget with many fine features.",
        brand="TestBrand",
        category="家居",
        gtin="123456789012",
        weight_kg=0.5,
        length_cm=10,
        width_cm=8,
        height_cm=5,
        country_of_origin="China",
        name_ru="Тестовый виджет Про",
        highlights="Sturdy\nLightweight",
        box_contents="1 x Test Widget Pro",
        status=SourcingStatus.CONFIRMED,
    )
    item.images = ["https://example.com/images/widget.jpg"]
    item.bullets = ["Sturdy build", "Lightweight", "Easy to use"]
    for key, value in overrides.items():
        setattr(item, key, value)
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def make_price(db, item_id, platform, price=24.99, currency="USD", **overrides):
    row = SourcingPlatformPrice(
        sourcing_item_id=item_id,
        platform=platform,
        price=price,
        currency=currency,
        quantity=10,
        shipping_estimate=2.50,
        fulfillment_mode="自发",
        target_margin_pct=30,
        fx_rate=1.0,
    )
    for key, value in overrides.items():
        setattr(row, key, value)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


# ---- Iron rule ----

def test_allowed_targets_excludes_source():
    from app.models.platform_export import TARGET_PLATFORMS

    assert "Walmart" not in allowed_targets("Walmart")
    assert set(allowed_targets("Walmart")) == set(TARGET_PLATFORMS) - {"Walmart"}
    assert set(allowed_targets("eBay")) == set(TARGET_PLATFORMS)
    assert set(allowed_targets("")) == set(TARGET_PLATFORMS)
    assert len(TARGET_PLATFORMS) == 10


def test_build_refuses_same_platform(seeded_db):
    db = SessionLocal()
    item = make_item(db, source_platform="Walmart")
    make_price(db, item.id, "Walmart")
    filename, media, data, blocked, errors, warnings = export_service.build_export_file(
        db, [item], "Walmart", "家居", {"tax_code": "1234567"}
    )
    assert data is None
    assert blocked == [item]
    assert errors
    assert db.query(ExportLog).count() == 0
    db.close()


def test_build_cross_platform_writes_log(seeded_db):
    db = SessionLocal()
    item = make_item(db, source_platform="Walmart")
    make_price(db, item.id, "Amazon")
    filename, media, data, blocked, errors, warnings = export_service.build_export_file(
        db, [item], "Amazon", "家居", {}
    )
    assert errors == []
    assert blocked == []
    assert data is not None
    assert filename.endswith(".txt")
    log = db.query(ExportLog).one()
    assert log.sku == item.sku
    assert log.source_platform == "Walmart"
    assert log.target_platform == "Amazon"
    db.close()


# ---- Pricing ----

def test_pricing_forward_walmart(seeded_db):
    db = SessionLocal()
    # cost 10.50 USD, 15% commission, $2.50 shipping, 30% target margin:
    # price = (10.50 + 2.50) / (1 - 0.15 - 0.30) = 13 / 0.55 = 23.64
    result = pricing_service.calc_forward(
        db, cost=10.50, fx_rate=1.0, cost_currency="USD",
        target_currency="USD", platform="Walmart", category="家居",
        fulfillment_mode="自发", shipping=2.50, target_margin_pct=30.0,
    )
    assert result["price"] == pytest.approx(23.64, abs=0.02)
    assert result["commission_pct"] == 15.0
    assert result["margin_pct"] == pytest.approx(30.0, abs=0.5)
    db.close()


def test_pricing_backward_walmart(seeded_db):
    db = SessionLocal()
    result = pricing_service.calc_backward(
        db, price=24.99, cost=10.50, fx_rate=1.0, cost_currency="USD",
        target_currency="USD", platform="Walmart", category="家居",
        fulfillment_mode="自发", shipping=2.50,
    )
    assert result["commission"] == pytest.approx(24.99 * 0.15, abs=0.01)
    assert result["net_profit"] == pytest.approx(24.99 - 10.50 - 3.75 - 2.50, abs=0.02)
    db.close()


def test_pricing_ozon_tiers(seeded_db):
    db = SessionLocal()
    # 90 RUB -> 20% band; 200 RUB -> 26% band; 500 RUB apparel -> 52%.
    low = pricing_service.calc_backward(
        db, price=90, cost=40, fx_rate=1.0, cost_currency="RUB",
        target_currency="RUB", platform="OZON", category="服装",
        fulfillment_mode="realFBS", shipping=0,
    )
    assert low["commission_pct"] == 20.0
    mid = pricing_service.calc_backward(
        db, price=200, cost=80, fx_rate=1.0, cost_currency="RUB",
        target_currency="RUB", platform="OZON", category="服装",
        fulfillment_mode="realFBS", shipping=0,
    )
    assert mid["commission_pct"] == 26.0
    high = pricing_service.calc_backward(
        db, price=500, cost=150, fx_rate=1.0, cost_currency="RUB",
        target_currency="RUB", platform="OZON", category="服装",
        fulfillment_mode="realFBS", shipping=0,
    )
    assert high["commission_pct"] == 52.0
    db.close()


def test_pricing_lazada_unknown_commission_warns(seeded_db):
    db = SessionLocal()
    result = pricing_service.calc_backward(
        db, price=100, cost=50, fx_rate=1.0, cost_currency="USD",
        target_currency="USD", platform="Lazada", category="",
        fulfillment_mode="Lazada 物流", shipping=5,
    )
    # Transaction fee 1.82% is known; commission is a range, so 0% + warning.
    assert result["transaction_fee_pct"] == 1.82
    assert result["commission_pct"] == 0.0
    assert any("佣金" in w for w in result["warnings"])
    db.close()


def test_pricing_unreachable_margin_raises(seeded_db):
    db = SessionLocal()
    with pytest.raises(ValueError):
        pricing_service.calc_forward(
            db, cost=10.0, fx_rate=1.0, cost_currency="USD",
            target_currency="USD", platform="Walmart", category="家居",
            fulfillment_mode="自发", shipping=0, target_margin_pct=90.0,
        )
    db.close()


def test_fee_seed_covers_ten_platforms():
    rows = pricing_service.load_seed_fee_rates()
    platforms = {r["platform"] for r in rows}
    assert platforms == {
        "Walmart", "Amazon", "Lazada", "OZON", "Etsy", "MercadoLibre",
        "Coupang", "Fruugo", "Allegro", "eMAG",
    }
    assert all(r.get("source") for r in rows)
    # Range-only commissions stay null (never a made-up midpoint).
    range_rows = [
        r for r in rows
        if r["platform"] in ("MercadoLibre", "Allegro", "eMAG")
        and not r.get("fulfillment_mode")
    ]
    assert range_rows and all(r.get("commission_pct") is None for r in range_rows)


def test_pricing_api_forward(client, seeded_db):
    resp = client.get(
        "/api/pricing/calc",
        params={
            "cost": "10.50", "cost_currency": "USD", "fx_rate": "1",
            "platform": "Walmart", "category": "家居",
            "fulfillment": "自发", "shipping": "2.50", "target_margin": "30",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["price"] == pytest.approx(23.64, abs=0.02)
    resp2 = client.get(
        "/api/pricing/calc",
        params={"cost": "10.50", "platform": "Walmart"},
    )
    assert resp2.status_code == 400  # neither price nor target margin


# ---- Export files (all four platforms) ----

def _full_item(db, sku, source_platform):
    item = make_item(db, sku=sku, source_platform=source_platform)
    make_price(db, item.id, "Walmart", price=24.99)
    make_price(db, item.id, "Amazon", price=24.99)
    make_price(db, item.id, "Lazada", price=24.99)
    make_price(db, item.id, "OZON", price=1999, currency="RUB",
               fulfillment_mode="realFBS", shipping_estimate=0, fx_rate=90.0)
    return item


def test_export_walmart_xlsx(seeded_db):
    db = SessionLocal()
    item = _full_item(db, "TST-W", "Amazon")
    filename, media, data, blocked, errors, warnings = export_service.build_export_file(
        db, [item], "Walmart", "家居", {"tax_code": "1234567"}
    )
    assert errors == [], errors
    assert filename.endswith(".xlsx")
    wb = load_workbook(io.BytesIO(data))
    sheet = wb["Template"]
    headers = [c.value for c in sheet[1]]
    assert "SKU" in headers and "Product Name" in headers and "Price" in headers
    row = [c.value for c in sheet[2]]
    assert row[headers.index("SKU")] == "TST-W"
    assert row[headers.index("Price")] == 24.99
    assert row[headers.index("Product ID")] == "123456789012"
    assert "说明" in wb.sheetnames
    db.close()


def test_export_amazon_txt(seeded_db):
    db = SessionLocal()
    item = _full_item(db, "TST-A", "Walmart")
    filename, media, data, blocked, errors, warnings = export_service.build_export_file(
        db, [item], "Amazon", "家居", {}
    )
    assert errors == [], errors
    assert filename.endswith(".txt")
    text = data.decode("utf-8")
    lines = text.split("\n")
    assert "\t" in lines[0]
    headers = lines[0].split("\t")
    assert "item_sku" in headers and "item_name" in headers
    assert lines[1].split("\t")[0] == "必填"
    values = lines[2].split("\t")
    assert values[headers.index("item_sku")] == "TST-A"
    assert values[headers.index("external_product_id_type")] == "3"  # 12-digit UPC
    assert values[headers.index("update_delete")] == "Update"
    db.close()


def test_export_lazada_xlsx(seeded_db):
    db = SessionLocal()
    item = _full_item(db, "TST-L", "Walmart")
    filename, media, data, blocked, errors, warnings = export_service.build_export_file(
        db, [item], "Lazada", "家居", {}
    )
    assert errors == [], errors
    wb = load_workbook(io.BytesIO(data))
    sheet = wb["Template"]
    headers = [c.value for c in sheet[1]]
    assert "Product Name" in headers and "Product Image 1" in headers
    row = [c.value for c in sheet[2]]
    assert row[headers.index("Package Weight (g)")] == 500.0
    db.close()


def test_export_ozon_xlsx(seeded_db):
    db = SessionLocal()
    item = _full_item(db, "TST-O", "Walmart")
    filename, media, data, blocked, errors, warnings = export_service.build_export_file(
        db, [item], "OZON", "17030819", {}
    )
    assert errors == [], errors
    wb = load_workbook(io.BytesIO(data))
    sheet = wb["Template"]
    headers = [c.value for c in sheet[1]]
    assert "offer_id" in headers and "name_ru" in headers
    row = [c.value for c in sheet[2]]
    assert row[headers.index("name_ru")] == "Тестовый виджет Про"
    assert row[headers.index("price")] == 1999
    db.close()


def test_export_missing_fields_reported(seeded_db):
    db = SessionLocal()
    item = make_item(db, sku="TST-M", source_platform="Walmart")
    item.brand = ""
    item.gtin = ""
    db.commit()
    make_price(db, item.id, "Amazon")
    filename, media, data, blocked, errors, warnings = export_service.build_export_file(
        db, [item], "Amazon", "家居", {}
    )
    assert data is None
    assert any("brand_name" in e for e in errors)
    assert any("external_product_id" in e for e in errors)
    db.close()


def test_export_build_endpoint(client, seeded_db):
    db = SessionLocal()
    item = _full_item(db, "TST-E", "Amazon")
    item_id = item.id
    db.close()
    # Missing tax code for Walmart -> 400 listing the problem.
    resp = client.post(
        "/export/build",
        data={"item_ids": [str(item_id)], "target": "Walmart",
              "category": "家居", "tax_code": ""},
    )
    assert resp.status_code == 400
    assert "Product Tax Code" in resp.text
    # With the tax code it downloads.
    resp = client.post(
        "/export/build",
        data={"item_ids": [str(item_id)], "target": "Walmart",
              "category": "家居", "tax_code": "1234567",
              f"price-{item_id}-price": "24.99"},
    )
    assert resp.status_code == 200
    assert resp.headers["content-disposition"].startswith("attachment")
    wb = load_workbook(io.BytesIO(resp.content))
    assert "Template" in wb.sheetnames


def test_export_same_platform_via_endpoint(client, seeded_db):
    db = SessionLocal()
    item = make_item(db, sku="TST-S", source_platform="Amazon")
    make_price(db, item.id, "Amazon")
    item_id = item.id
    db.close()
    resp = client.post(
        "/export/build",
        data={"item_ids": [str(item_id)], "target": "Amazon",
              "category": "家居"},
    )
    assert resp.status_code == 400
    assert "全部来自该目标平台" in resp.text


# ---- Collector API + tokens ----

def _make_token(db, user_id):
    raw, digest = generate_api_token()
    token = ApiToken(user_id=user_id, name="test", token_hash=digest,
                     prefix=raw[:8])
    db.add(token)
    db.commit()
    return raw


def test_collect_requires_token(client):
    resp = client.post(
        "/api/sourcing/collect",
        json={"url": "https://www.amazon.com/dp/B000000000", "title": "X"},
    )
    assert resp.status_code == 401
    resp = client.post(
        "/api/sourcing/collect",
        json={"url": "https://www.amazon.com/dp/B000000000", "title": "X"},
        headers={"X-Api-Token": "gnker_bogus"},
    )
    assert resp.status_code == 401


def test_collect_ping(client):
    db = SessionLocal()
    user = db.query(User).filter(User.email == "admin@example.com").first()
    raw = _make_token(db, user.id)
    db.close()
    resp = client.get("/api/collect/ping", headers={"X-Api-Token": raw})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    resp = client.get("/api/collect/ping", headers={"X-Api-Token": "nope"})
    assert resp.status_code == 401


def test_collect_creates_and_dedups(client):
    db = SessionLocal()
    user = db.query(User).filter(User.email == "admin@example.com").first()
    raw = _make_token(db, user.id)
    db.close()
    payload = {
        "url": "https://www.amazon.com/dp/B0TEST1234",
        "title": "Collected Widget",
        "price": "19.99",
        "currency": "USD",
        "image_urls": ["https://example.com/a.jpg"],
    }
    resp = client.post("/api/sourcing/collect", json=payload,
                       headers={"X-Api-Token": raw})
    assert resp.status_code == 201
    data = resp.json()
    assert data["source_platform"] == "Amazon"  # auto-detected from URL
    assert data["existing"] is False
    assert data["sku"].startswith("SRC-AMA-")
    resp2 = client.post("/api/sourcing/collect", json=payload,
                        headers={"X-Api-Token": raw})
    assert resp2.status_code == 200  # existing item, not a new creation
    assert resp2.json()["existing"] is True
    assert resp2.json()["id"] == data["id"]


def test_revoked_token_rejected(client):
    db = SessionLocal()
    user = db.query(User).filter(User.email == "admin@example.com").first()
    raw = _make_token(db, user.id)
    token = db.query(ApiToken).filter(ApiToken.token_hash == hash_token(raw)).first()
    token.revoked = True
    db.commit()
    db.close()
    resp = client.get("/api/collect/ping", headers={"X-Api-Token": raw})
    assert resp.status_code == 401


def test_token_hash_only_stored(client):
    db = SessionLocal()
    user = db.query(User).filter(User.email == "admin@example.com").first()
    raw = _make_token(db, user.id)
    token = db.query(ApiToken).filter(ApiToken.token_hash == hash_token(raw)).first()
    assert token is not None
    assert raw not in (token.token_hash or "")
    assert verify_token(db, raw) is not None
    assert verify_token(db, "gnker_wrong") is None
    db.close()


# ---- Rich edit page ----

def test_edit_page_saves_price_rows(client, seeded_db):
    db = SessionLocal()
    item = make_item(db, sku="TST-P", source_platform="Walmart")
    item_id = item.id
    db.close()
    resp = client.get(f"/sourcing/{item_id}/edit")
    assert resp.status_code == 200
    assert "分平台售价表" in resp.text
    resp = client.post(
        f"/sourcing/{item_id}/edit",
        data={
            "sku": "TST-P", "title": "Test Widget Pro",
            "source_platform": "Walmart", "status": "已确认",
            "cost_price": "10.50", "cost_currency": "USD",
            "price_amazon_price": "27.99", "price_amazon_currency": "USD",
            "price_amazon_quantity": "5", "price_amazon_margin": "35",
            "price_amazon_fulfillment": "FBA",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    db = SessionLocal()
    row = (
        db.query(SourcingPlatformPrice)
        .filter(SourcingPlatformPrice.sourcing_item_id == item_id,
                SourcingPlatformPrice.platform == "Amazon")
        .one()
    )
    assert float(row.price) == 27.99
    assert row.fulfillment_mode == "FBA"
    db.close()


def test_plugins_page_and_zip(client):
    resp = client.get("/plugins")
    assert resp.status_code == 200
    assert "1688" in resp.text
    resp = client.get("/plugins/download/gnker-collector.zip")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    import zipfile

    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    names = zf.namelist()
    assert "manifest.json" in names
    assert "content.js" in names
    assert "background.js" in names
    manifest = zf.read("manifest.json").decode("utf-8")
    assert '"manifest_version": 3' in manifest or '"manifest_version":3' in manifest


def test_export_hub_and_logs_pages(client):
    assert client.get("/export").status_code == 200
    assert client.get("/export/logs").status_code == 200
    assert client.get("/settings/fees").status_code == 200
    assert client.get("/settings/api-tokens").status_code == 200


def test_delete_item_with_price_row_candidate_and_export_log(client):
    """Deleting an item that was priced/exported must not 500.

    Regression: delete_page did a plain db.delete(item), which hit the
    FKs from sourcing_platform_prices and export_logs. Price rows and
    candidates go with the item; the export log stays as an audit row
    with its SKU, only the link is dropped.
    """
    from app.models.sourcing import SupplierCandidate

    db = SessionLocal()
    item = make_item(db, sku="DEL-001", source_platform="Amazon")
    make_price(db, item.id, "Walmart")
    db.add(
        SupplierCandidate(
            sourcing_item_id=item.id,
            platform="1688",
            url="https://example.com/1688/offer",
            price=12.50,
        )
    )
    db.add(
        ExportLog(
            sourcing_item_id=item.id,
            sku="DEL-001",
            source_platform="Amazon",
            target_platform="Walmart",
            file_format="xlsx",
        )
    )
    db.commit()
    item_id = item.id
    db.close()

    resp = client.post(f"/sourcing/{item_id}/delete", follow_redirects=False)
    assert resp.status_code == 303

    db = SessionLocal()
    assert db.get(SourcingItem, item_id) is None
    assert (
        db.query(SourcingPlatformPrice)
        .filter(SourcingPlatformPrice.sourcing_item_id == item_id)
        .count()
        == 0
    )
    assert (
        db.query(SupplierCandidate)
        .filter(SupplierCandidate.sourcing_item_id == item_id)
        .count()
        == 0
    )
    log = db.query(ExportLog).filter(ExportLog.sku == "DEL-001").one()
    assert log.sourcing_item_id is None
    assert log.target_platform == "Walmart"
    db.close()
