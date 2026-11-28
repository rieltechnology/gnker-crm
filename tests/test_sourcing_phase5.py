"""Phase 5 tests — six more platforms, rehosted images, skip-row exports.

Fee rates are seeded from the same JSON the migration uses, so these
tests prove the shipped data, not a copy of it. Image downloads are
mocked at the httpx.stream boundary (no real network in tests).
"""

import csv
import io
from datetime import date, datetime

import httpx
import pytest
from openpyxl import load_workbook
from PIL import Image

from app.config import settings
from app.database import SessionLocal
from app.models import FeeRate, SourcingImage, SourcingItem, SourcingPlatformPrice
from app.models.platform_export import TARGET_PLATFORMS, allowed_targets
from app.models.sourcing import SourcingStatus
from app.services import image_store, platform_export as export_service
from app.services import pricing as pricing_service


@pytest.fixture()
def seeded_db():
    """Insert the canonical fee-rate seed rows into the fresh test DB."""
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


def make_item(db, sku="P5-001", source_platform="Amazon", **overrides):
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


def _build(db, item, platform, category="", batch=None):
    return export_service.build_export_file(
        db, [item], platform, category, batch or {}
    )


def _csv_rows(data: bytes):
    text = data.decode("utf-8")
    return list(csv.DictReader(io.StringIO(text)))


def _xlsx_rows(data: bytes):
    wb = load_workbook(io.BytesIO(data))
    sheet = wb[wb.sheetnames[0]]
    headers = [c.value for c in sheet[1]]
    rows = []
    for values in sheet.iter_rows(min_row=2, values_only=True):
        rows.append(dict(zip(headers, values)))
    return headers, rows


# ---- Templates: all six new platforms generate valid files ----

def test_export_etsy_csv(seeded_db):
    db = SessionLocal()
    item = make_item(
        db, tags="wireless presenter, office gift", stock_qty=5,
    )
    make_price(db, item.id, "Etsy", price=25.00)
    filename, media, data, blocked, errors, warnings = _build(
        db, item, "Etsy", batch={"shipping_profile": "Standard"}
    )
    assert errors == [], errors
    assert filename.endswith(".csv") and media == "text/csv"
    rows = _csv_rows(data)
    assert len(rows) == 1
    row = rows[0]
    assert row["title"] == "Test Widget Pro"
    assert float(row["price"]) == 25.0
    assert row["currency_code"] == "USD"
    assert int(row["quantity"]) == 10
    assert row["tags"] == "wireless presenter, office gift"
    assert row["shipping_profile"] == "Standard"
    assert row["sku"] == "P5-001"
    db.close()


def test_export_etsy_tags_too_many_errors(seeded_db):
    db = SessionLocal()
    item = make_item(db, tags=", ".join(f"tag{i}" for i in range(14)))
    make_price(db, item.id, "Etsy", price=25.00)
    filename, media, data, blocked, errors, warnings = _build(
        db, item, "Etsy", batch={"shipping_profile": "Standard"}
    )
    assert data is None
    assert any("太多" in e for e in errors)
    db.close()


def test_export_mercadolibre_xlsx(seeded_db):
    db = SessionLocal()
    item = make_item(db)
    make_price(db, item.id, "MercadoLibre", price=499.00, currency="MXN")
    filename, media, data, blocked, errors, warnings = _build(
        db, item, "MercadoLibre", batch={}
    )
    assert errors == [], errors
    assert filename.endswith(".xlsx")
    headers, rows = _xlsx_rows(data)
    assert "title" in headers and "listing_type" in headers
    assert len(rows) == 1
    row = rows[0]
    assert row["listing_type"] == "gold_special"
    assert row["site"] == "MLM"
    assert row["condition"] == "new"
    assert float(row["price"]) == 499.0
    db.close()


def test_export_coupang_xlsx(seeded_db):
    db = SessionLocal()
    item = make_item(db)
    make_price(db, item.id, "Coupang", price=39000, currency="KRW")
    batch = {
        "vendor_id": "A12345678",
        "delivery_method": "SEQUENCIAL",
        "delivery_company": "CJ대한통운",
        "delivery_charge_type": "FREE",
    }
    filename, media, data, blocked, errors, warnings = _build(
        db, item, "Coupang", batch=batch
    )
    assert errors == [], errors
    headers, rows = _xlsx_rows(data)
    assert len(rows) == 1
    row = rows[0]
    assert row["vendorId"] == "A12345678"
    assert row["deliveryMethod"] == "SEQUENCIAL"
    assert row["deliveryChargeType"] == "FREE"
    assert row["saleStartedAt"] == datetime.now().strftime("%Y-%m-%d")
    assert float(row["optionPrice"]) == 39000
    assert int(row["optionStock"]) == 10
    db.close()


def test_export_fruugo_csv_vat_and_stock(seeded_db):
    db = SessionLocal()
    item = make_item(db)
    make_price(db, item.id, "Fruugo", price=24.99, currency="EUR")
    filename, media, data, blocked, errors, warnings = _build(
        db, item, "Fruugo", batch={"vat_rate": "20", "language": "en"}
    )
    assert errors == [], errors
    rows = _csv_rows(data)
    assert len(rows) == 1
    row = rows[0]
    assert float(row["Price with VAT"]) == pytest.approx(29.99, abs=0.01)
    assert row["Stock status"] == "In Stock"
    assert row["VAT rate"] == "20"
    assert row["Language"] == "en"
    db.close()


def test_export_allegro_csv(seeded_db):
    db = SessionLocal()
    item = make_item(
        db,
        description="A sturdy test widget with many fine features. " * 6,
    )
    make_price(db, item.id, "Allegro", price=99.00, currency="PLN")
    batch = {"delivery": "Standard", "returns": "Standard", "warranty": "Standard"}
    filename, media, data, blocked, errors, warnings = _build(
        db, item, "Allegro", batch=batch
    )
    assert errors == [], errors
    rows = _csv_rows(data)
    assert len(rows) == 1
    row = rows[0]
    assert row["title"] == "Test Widget Pro"
    assert row["delivery"] == "Standard"
    assert row["returns"] == "Standard"
    assert row["warranty"] == "Standard"
    assert row["ean"] == "123456789012"
    db.close()


def test_export_allegro_short_description_errors(seeded_db):
    db = SessionLocal()
    item = make_item(db)  # 44-char description, below the 200 minimum
    make_price(db, item.id, "Allegro", price=99.00, currency="PLN")
    batch = {"delivery": "Standard", "returns": "Standard", "warranty": "Standard"}
    filename, media, data, blocked, errors, warnings = _build(
        db, item, "Allegro", batch=batch
    )
    assert data is None
    assert any("太短" in e for e in errors)
    db.close()


def test_export_emag_csv(seeded_db):
    db = SessionLocal()
    item = make_item(db)
    make_price(db, item.id, "eMAG", price=129.00, currency="RON")
    filename, media, data, blocked, errors, warnings = _build(
        db, item, "eMAG", batch={"vat": "0.2"}
    )
    assert errors == [], errors
    rows = _csv_rows(data)
    assert len(rows) == 1
    row = rows[0]
    assert row["Product EAN"] == "123456789012"
    assert float(row["Sale Price"]) == 129.0
    assert row["VAT"] == "0.2"
    assert row["Product ID"] == str(item.id)
    db.close()


def test_export_emag_missing_gtin_row_skipped(seeded_db):
    db = SessionLocal()
    with_gtin = make_item(db, sku="P5-GTIN")
    without_gtin = make_item(db, sku="P5-NOGTIN", gtin="")
    make_price(db, with_gtin.id, "eMAG", price=129.00, currency="RON")
    make_price(db, without_gtin.id, "eMAG", price=129.00, currency="RON")
    filename, media, data, blocked, errors, warnings = export_service.build_export_file(
        db, [with_gtin, without_gtin], "eMAG", "", {"vat": "0.2"}
    )
    assert errors == []
    assert any("P5-NOGTIN" in w and "跳过" in w for w in warnings)
    rows = _csv_rows(data)
    assert len(rows) == 1
    assert rows[0]["Product Code"] == "P5-GTIN"
    db.close()


def test_export_emag_all_rows_skipped_is_error(seeded_db):
    db = SessionLocal()
    item = make_item(db, gtin="")
    make_price(db, item.id, "eMAG", price=129.00, currency="RON")
    filename, media, data, blocked, errors, warnings = _build(
        db, item, "eMAG", batch={"vat": "0.2"}
    )
    assert data is None
    assert any("全部跳过" in e for e in errors)
    db.close()


def test_all_ten_templates_load():
    for platform in TARGET_PLATFORMS:
        template = export_service.load_template(platform)
        assert template["platform"] == platform
        assert template["columns"]
        assert template["format"] in ("xlsx", "csv", "txt")


# ---- Iron rule on the new platforms ----

def test_allowed_targets_new_platforms():
    assert "Etsy" not in allowed_targets("Etsy")
    assert set(allowed_targets("Etsy")) == set(TARGET_PLATFORMS) - {"Etsy"}
    assert "Coupang" not in allowed_targets("Coupang")
    assert set(allowed_targets("Coupang")) == set(TARGET_PLATFORMS) - {"Coupang"}


def test_build_refuses_new_platform_source(seeded_db):
    db = SessionLocal()
    item = make_item(db, source_platform="Etsy")
    make_price(db, item.id, "Etsy", price=25.00)
    filename, media, data, blocked, errors, warnings = _build(
        db, item, "Etsy", batch={"shipping_profile": "Standard"}
    )
    assert data is None
    assert blocked == [item]
    assert any("不能导出" in e for e in errors)
    db.close()


# ---- Pricing on the new platforms ----

def test_pricing_etsy_backward(seeded_db):
    db = SessionLocal()
    result = pricing_service.calc_backward(
        db, price=25.00, cost=10.50, fx_rate=1.0,
        cost_currency="USD", target_currency="USD",
        platform="Etsy", category="", fulfillment_mode="", shipping=0.0,
    )
    assert result["commission_pct"] == 6.5
    assert result["transaction_fee"] == pytest.approx(0.75, abs=0.01)
    assert result["fixed_fee"] == pytest.approx(0.25, abs=0.01)
    assert result["net_profit"] == pytest.approx(11.88, abs=0.01)
    assert result["warnings"] == []
    db.close()


def test_pricing_fruugo_backward(seeded_db):
    db = SessionLocal()
    result = pricing_service.calc_backward(
        db, price=20.00, cost=10.00, fx_rate=1.0,
        cost_currency="EUR", target_currency="EUR",
        platform="Fruugo", category="", fulfillment_mode="", shipping=0.0,
    )
    assert result["commission_pct"] == 15.0
    assert result["transaction_fee"] == pytest.approx(0.47, abs=0.01)
    assert result["net_profit"] == pytest.approx(6.53, abs=0.01)
    db.close()


def test_pricing_coupang_category_rate(seeded_db):
    db = SessionLocal()
    result = pricing_service.calc_backward(
        db, price=100000, cost=50000, fx_rate=1.0,
        cost_currency="KRW", target_currency="KRW",
        platform="Coupang", category="电子/数码", fulfillment_mode="", shipping=0.0,
    )
    assert result["commission_pct"] == 7.8
    assert result["commission"] == pytest.approx(7800, abs=0.01)
    db.close()


@pytest.mark.parametrize("platform", ["MercadoLibre", "Allegro", "eMAG"])
def test_pricing_range_only_warns_at_zero(seeded_db, platform):
    db = SessionLocal()
    result = pricing_service.calc_backward(
        db, price=100.00, cost=50.00, fx_rate=1.0,
        cost_currency="USD", target_currency="USD",
        platform=platform, category="", fulfillment_mode="", shipping=0.0,
    )
    assert result["commission_pct"] == 0.0
    assert result["commission"] == 0.0
    assert result["warnings"], f"{platform} should warn about the range-only rate"
    db.close()


# ---- Rehosted images ----

def _png_bytes(fmt="PNG", size=(40, 30), color=(200, 30, 30)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, fmt)
    return buf.getvalue()


class _FakeResp:
    def __init__(self, data=b"", status=200):
        self._data = data
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=None, response=None)

    def iter_bytes(self, size=65536):
        for i in range(0, len(self._data), size):
            yield self._data[i:i + size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _fake_stream(data=b"", status=200):
    def _stream(method, url, **kwargs):
        return _FakeResp(data, status)
    return _stream


@pytest.fixture()
def tmp_uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(image_store, "uploads_dir", lambda: tmp_path)
    monkeypatch.setattr(settings, "uploads_base_url", "https://crm.gnker.com")
    monkeypatch.setattr(settings, "uploads_cap_gb", 20.0)
    return tmp_path


def test_image_download_ok_and_dedup(tmp_uploads, monkeypatch):
    db = SessionLocal()
    item = make_item(db)
    item.images = [
        "https://example.com/images/a.png",
        "https://example.com/images/a.png",  # same URL twice
        "https://example.com/images/b.png",
    ]
    db.commit()
    assert image_store.enqueue_images(db, item) == 2
    assert image_store.enqueue_images(db, item) == 0  # dedup on re-enqueue
    monkeypatch.setattr(httpx, "stream", _fake_stream(_png_bytes()))
    stats = image_store.download_pending(db)
    assert stats["downloaded"] == 2 and stats["failed"] == 0
    rows = db.query(SourcingImage).order_by(SourcingImage.position).all()
    assert [r.status for r in rows] == ["ok", "ok"]
    assert rows[0].width == 40 and rows[0].height == 30
    assert rows[0].bytes == len(_png_bytes())
    assert (tmp_uploads / "sourcing" / "P5-001" / "1.png").is_file()
    urls, warnings = image_store.export_image_urls(db, item, "Etsy")
    assert urls[0] == "https://crm.gnker.com/uploads/sourcing/P5-001/1.png"
    assert warnings == []
    db.close()


def test_image_ten_per_item_cap(tmp_uploads):
    db = SessionLocal()
    item = make_item(db)
    item.images = [f"https://example.com/images/{i}.png" for i in range(12)]
    db.commit()
    assert image_store.enqueue_images(db, item) == 10
    assert db.query(SourcingImage).filter_by(sourcing_item_id=item.id).count() == 10
    db.close()


def test_image_over_10mb_skipped(tmp_uploads, monkeypatch):
    db = SessionLocal()
    item = make_item(db)
    item.images = ["https://example.com/images/huge.png"]
    db.commit()
    image_store.enqueue_images(db, item)
    monkeypatch.setattr(
        httpx, "stream", _fake_stream(b"\x00" * (10 * 1024 * 1024 + 1))
    )
    stats = image_store.download_pending(db)
    assert stats["downloaded"] == 0 and stats["failed"] == 1
    row = db.query(SourcingImage).one()
    assert row.status == "failed"
    assert "10MB" in (row.error or "")
    urls, warnings = image_store.export_image_urls(db, item, "Etsy")
    assert urls == ["https://example.com/images/huge.png"]  # remote fallback
    assert any("转存失败" in w for w in warnings)
    db.close()


def test_image_webp_gets_jpg_derivative(tmp_uploads, monkeypatch):
    db = SessionLocal()
    item = make_item(db)
    item.images = ["https://example.com/images/w.webp"]
    db.commit()
    image_store.enqueue_images(db, item)
    monkeypatch.setattr(httpx, "stream", _fake_stream(_png_bytes("WEBP")))
    stats = image_store.download_pending(db)
    assert stats["downloaded"] == 1
    row = db.query(SourcingImage).one()
    assert row.status == "ok"
    assert row.local_path.endswith(".webp")
    assert row.derivative_path.endswith(".jpg")
    assert (tmp_uploads / row.derivative_path).is_file()
    urls, warnings = image_store.export_image_urls(db, item, "Etsy")
    assert urls[0].endswith(".jpg")  # derivative, not the WebP
    assert warnings == []
    db.close()


def test_image_download_failure_retries_three_times(tmp_uploads, monkeypatch):
    db = SessionLocal()
    item = make_item(db)
    item.images = ["https://example.com/images/gone.png"]
    db.commit()
    image_store.enqueue_images(db, item)
    monkeypatch.setattr(httpx, "stream", _fake_stream(b"", status=404))
    for _ in range(3):
        stats = image_store.download_pending(db)
        assert stats["failed"] == 1
    row = db.query(SourcingImage).one()
    assert row.status == "failed" and row.attempts == 3
    # Fourth cycle: no more retries.
    stats = image_store.download_pending(db)
    assert stats["checked"] == 0
    db.close()


def test_storage_usage_warn_and_cap(tmp_uploads):
    db = SessionLocal()
    item = make_item(db)
    db.add(SourcingImage(
        sourcing_item_id=item.id, source_url="https://example.com/a.png",
        position=1, status="ok", local_path="sourcing/P5-001/1.png",
        bytes=17 * 1024**3,
    ))
    db.commit()
    usage = image_store.storage_usage(db)
    assert usage["file_count"] == 1 and usage["item_count"] == 1
    assert usage["pct"] == pytest.approx(85.0, abs=0.1)
    assert usage["warn"] is True and usage["over_cap"] is False
    row = db.query(SourcingImage).one()
    row.bytes = 21 * 1024**3
    db.commit()
    usage = image_store.storage_usage(db)
    assert usage["over_cap"] is True
    db.close()


def test_delete_item_files(tmp_uploads):
    db = SessionLocal()
    item = make_item(db)
    item.images = ["https://example.com/images/a.png"]
    db.commit()
    image_store.enqueue_images(db, item)
    row = db.query(SourcingImage).one()
    row.status = "ok"
    row.local_path = "sourcing/P5-001/1.png"
    row.derivative_path = "sourcing/P5-001/1.jpg"
    db.commit()
    target = tmp_uploads / "sourcing" / "P5-001"
    target.mkdir(parents=True, exist_ok=True)
    (target / "1.png").write_bytes(b"png")
    (target / "1.jpg").write_bytes(b"jpg")
    image_store.delete_item_files(db, item)
    assert not (target / "1.png").exists()
    assert not (target / "1.jpg").exists()
    assert not target.exists()  # empty dir removed too
    db.close()


def test_export_uses_rehosted_link(seeded_db, tmp_uploads, monkeypatch):
    db = SessionLocal()
    item = make_item(db)
    item.images = ["https://example.com/images/widget.jpg"]
    db.commit()
    image_store.enqueue_images(db, item)
    monkeypatch.setattr(httpx, "stream", _fake_stream(_png_bytes()))
    image_store.download_pending(db)
    make_price(db, item.id, "Fruugo", price=24.99, currency="EUR")
    filename, media, data, blocked, errors, warnings = _build(
        db, item, "Fruugo", batch={"vat_rate": "20", "language": "en"}
    )
    assert errors == [], errors
    rows = _csv_rows(data)
    assert rows[0]["Imageurl1"] == (
        "https://crm.gnker.com/uploads/sourcing/P5-001/1.png"
    )
    db.close()


# ---- Sourcing API / pages: stock_qty + tags + image enqueue ----

def test_api_create_saves_stock_qty_and_tags(client):
    resp = client.post(
        "/api/sourcing",
        json={
            "sku": "P5-API-1", "title": "API Widget", "source_platform": "Amazon",
            "stock_qty": 7, "tags": "a, b",
            "image_urls": ["https://example.com/images/x.png"],
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["stock_qty"] == 7
    assert body["tags"] == "a, b"
    assert len(body["stored_images"]) == 1
    assert body["stored_images"][0]["status"] == "pending"


def test_api_delete_with_price_row_and_export_log(client, seeded_db):
    db = SessionLocal()
    item = make_item(db, tags="wireless presenter, office gift")
    make_price(db, item.id, "Etsy", price=25.00)
    _build(db, item, "Etsy", batch={"shipping_profile": "Standard"})
    item_id = item.id
    db.close()
    resp = client.delete(f"/api/sourcing/{item_id}")
    assert resp.status_code == 200
    db = SessionLocal()
    assert db.get(SourcingItem, item_id) is None
    assert db.query(SourcingPlatformPrice).filter_by(sourcing_item_id=item_id).count() == 0
    db.close()


def test_detect_platform_new_sites():
    from app.routers.sourcing import detect_platform

    assert detect_platform("https://www.etsy.com/listing/1234567890/x") == "Etsy"
    assert detect_platform("https://articulo.mercadolibre.com.mx/MLM-1234567890-x") == "MercadoLibre"
    assert detect_platform("https://www.coupang.com/vp/products/1234567890") == "Coupang"
    assert detect_platform("https://www.fruugo.co.uk/p-1234567/x") == "Fruugo"
    assert detect_platform("https://allegro.pl/oferta/some-title-12345678901") == "Allegro"
    assert detect_platform("https://www.emag.ro/pd/ABC123/") == "eMAG"
    assert detect_platform("https://www.amazon.com/dp/B002GHBUTK") == "Amazon"


def test_sourcing_list_shows_storage_usage(client):
    resp = client.get("/sourcing")
    assert resp.status_code == 200
    assert "图片转存" in resp.text


def test_migration_schema_accepts_pending_image_row(tmp_path, monkeypatch):
    """Regression: the migration's sourcing_images.bytes is NOT NULL, so
    a pending row must insert with bytes=0. The model used to declare
    bytes nullable and sent NULL — the live collect 500d on 2026-11-28
    (caught by live verification; the create_all test DB never showed
    it because create_all follows the model, not the migration)."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    db_url = f"sqlite:///{tmp_path}/mig.sqlite3"
    monkeypatch.setenv("DATABASE_URL", db_url)
    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    command.upgrade(cfg, "head")
    engine = create_engine(db_url)
    db = sessionmaker(bind=engine)()
    item = SourcingItem(
        sku="MIG-IMG-1", title="x", source_platform="Amazon",
        status=SourcingStatus.PENDING,
    )
    db.add(item)
    db.commit()
    row = SourcingImage(
        sourcing_item_id=item.id,
        source_url="https://example.com/a.png",
        position=1, status="pending",
    )
    db.add(row)
    db.commit()
    assert row.id is not None
    assert row.bytes == 0
    db.close()
