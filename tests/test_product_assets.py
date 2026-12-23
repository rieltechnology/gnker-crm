"""产品资料与认证库 Phase 1: specs, assets, expiry, mail/quote hooks."""

from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import SessionLocal
from app.main import app
from app.models import (
    MailAccount,
    MailProvider,
    Product,
    ProductAsset,
    Quote,
    QuoteLineItem,
)
from app.models.product_asset import CertificateType, ProductAssetType
from app.services import product_assets as asset_service
from app.services.mail_send import build_mime
from app.services.product_sync import parse_listing_page, sync_products

PDF = b"%PDF-1.4\n% fake datasheet body\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"fake-scan-body"


@pytest.fixture()
def uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "uploads_dir", str(tmp_path))
    return tmp_path


def _product(db, sku="K400", name="K400", **kwargs):
    product = Product(sku=sku, name=name, category="Remote", **kwargs)
    db.add(product)
    db.commit()
    db.refresh(product)
    return product


def _store(db, product, **kwargs):
    kwargs.setdefault("data", PDF)
    kwargs.setdefault("filename", "doc.pdf")
    kwargs.setdefault("asset_type", "datasheet")
    asset, error = asset_service.store_asset(db, product, **kwargs)
    assert error is None, error
    return asset


def _upload(client, product_id, filename="k400-datasheet.pdf", data=PDF,
            mime="application/pdf", **form):
    form.setdefault("asset_type", "datasheet")
    return client.post(
        f"/product-assets/{product_id}/assets",
        data=form,
        files={"file": (filename, data, mime)},
        follow_redirects=False,
    )


def test_spec_and_binding_crud(client, uploads):
    with SessionLocal() as db:
        product = _product(db)
        pid = product.id
    resp = client.post(
        f"/product-assets/{pid}/specs",
        data={
            "wp_page_id": "77",
            "wp_slug": "https://www.gnker.com/products/k400/",
            "screen_size": "",
            "cpu_options": "Intel N100\nIntel i5",
            "moq": "10",
            "sample_lead_time": "3-5 working days",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    with SessionLocal() as db:
        product = db.get(Product, pid)
        assert product.wp_page_id == 77
        assert product.wp_slug == "k400"
        assert product.cpu_options == "Intel N100\nIntel i5"
        assert product.moq == 10
        # Untouched specs stay empty (待定), never fabricated.
        assert product.screen_size == ""
        assert product.specs_filled == 3
    detail = client.get(f"/product-assets/{pid}")
    assert detail.status_code == 200
    assert "post" in detail.text and "Intel N100" in detail.text
    listing = client.get("/product-assets")
    # Remote category + a filled AIO field (cpu_options) makes both
    # spec groups count toward the denominator: 7 shared + 7 presenter
    # + 5 AIO = 19.
    assert "已绑定" in listing.text and "3/19" in listing.text
    api = client.get(f"/api/products/{pid}")
    assert api.json()["wp_page_id"] == 77
    assert api.json()["moq"] == 10


def test_spec_validation_rejects_bad_values(client, uploads):
    with SessionLocal() as db:
        pid = _product(db).id
    for data in ({"wp_page_id": "0"}, {"wp_page_id": "abc"}, {"moq": "-1"}):
        resp = client.post(
            f"/product-assets/{pid}/specs", data=data, follow_redirects=False
        )
        assert resp.status_code == 400
    with SessionLocal() as db:
        product = db.get(Product, pid)
        assert product.wp_page_id is None and product.moq is None


def test_upload_supersede_and_history_download(client, uploads):
    with SessionLocal() as db:
        pid = _product(db).id
    assert _upload(client, pid, version="v1").status_code == 303
    assert _upload(
        client, pid, filename="k400-datasheet-v2.pdf",
        data=PDF + b"v2", version="v2",
    ).status_code == 303
    with SessionLocal() as db:
        rows = (
            db.query(ProductAsset)
            .filter_by(product_id=pid)
            .order_by(ProductAsset.id)
            .all()
        )
        assert len(rows) == 2
        old, new = rows
        assert old.is_current is False
        assert new.is_current is True
        assert new.supersedes_id == old.id
        assert new.stored_path.startswith("product-assets/")
        assert (uploads / new.stored_path).exists()
        old_id, new_id = old.id, new.id
    # History version is still downloadable by a logged-in user.
    resp = client.get(f"/product-assets/assets/{old_id}/download")
    assert resp.status_code == 200
    assert resp.content == PDF
    assert "k400-datasheet.pdf" in resp.headers["content-disposition"]
    detail = client.get(f"/product-assets/{pid}")
    assert "历史版本" in detail.text and "v2" in detail.text


def test_certificate_groups_supersede_independently(client, uploads):
    with SessionLocal() as db:
        pid = _product(db, sku="PRIME-SLIM-24", name="Prime Slim 24").id
    for cert, version in (("CE", "2025"), ("FCC", "2025"), ("CE", "2026")):
        resp = _upload(
            client, pid, filename=f"{cert}-{version}.pdf",
            asset_type="certificate", cert_type=cert, version=version,
        )
        assert resp.status_code == 303
    with SessionLocal() as db:
        current = asset_service.current_assets(db, [pid])
        by_cert = {a.cert_type: a for a in current}
        assert set(by_cert) == {CertificateType.CE, CertificateType.FCC}
        assert by_cert[CertificateType.CE].version == "2026"
        assert by_cert[CertificateType.FCC].version == "2025"


def test_other_assets_group_by_title(client, uploads):
    with SessionLocal() as db:
        pid = _product(db).id
    assert _upload(client, pid, filename="manual.pdf",
                   asset_type="other", title="User manual").status_code == 303
    assert _upload(client, pid, filename="packing.pdf",
                   asset_type="other", title="Packing list").status_code == 303
    assert _upload(client, pid, filename="manual-v2.pdf",
                   asset_type="other", title="User manual",
                   version="v2").status_code == 303
    with SessionLocal() as db:
        current = asset_service.current_assets(db, [pid])
        assert sorted(a.title for a in current) == ["Packing list", "User manual"]


def test_upload_validation(client, uploads, monkeypatch):
    with SessionLocal() as db:
        pid = _product(db).id
    # Executable extension rejected.
    resp = _upload(client, pid, filename="evil.exe", data=b"MZ....",
                   mime="application/octet-stream")
    assert resp.status_code == 400
    # Renamed executable with a .pdf name rejected by magic bytes.
    resp = _upload(client, pid, filename="fake.pdf", data=b"MZ....")
    assert resp.status_code == 400
    # Certificate without a cert type rejected.
    resp = _upload(client, pid, asset_type="certificate")
    assert resp.status_code == 400
    # Expiry before issue rejected.
    resp = _upload(client, pid, issued_date="2026-06-01",
                   expiry_date="2026-01-01")
    assert resp.status_code == 400
    # Oversize rejected.
    monkeypatch.setattr(asset_service, "MAX_UPLOAD_BYTES", 10)
    resp = _upload(client, pid)
    assert resp.status_code == 400
    with SessionLocal() as db:
        assert db.query(ProductAsset).count() == 0


def test_image_scan_upload_accepted(client, uploads):
    with SessionLocal() as db:
        pid = _product(db).id
    resp = _upload(client, pid, filename="ce-scan.png", data=PNG,
                   mime="image/png", asset_type="certificate", cert_type="CE")
    assert resp.status_code == 303
    with SessionLocal() as db:
        asset = db.query(ProductAsset).one()
        assert asset.mime == "image/png"
        assert asset.cert_type == CertificateType.CE


def test_expiry_status_and_completeness(client, uploads):
    today = date.today()
    with SessionLocal() as db:
        product = _product(db, wp_page_id=77, wp_slug="k400",
                           screen_size='24"')
        pid = product.id
        specs = [
            (ProductAssetType.DATASHEET, None, None),
            (ProductAssetType.CERTIFICATE, CertificateType.CE,
             today - timedelta(days=1)),          # expired
            (ProductAssetType.CERTIFICATE, CertificateType.FCC,
             today + timedelta(days=30)),         # expiring
            (ProductAssetType.CERTIFICATE, CertificateType.ROHS,
             today + timedelta(days=400)),        # valid
        ]
        for asset_type, cert_type, expiry in specs:
            _store(
                db, product, asset_type=asset_type.value,
                cert_type=cert_type.value if cert_type else "",
                expiry_date=expiry,
            )
        db.refresh(product)
        info = asset_service.completeness_for(
            product, asset_service.assets_for_product(db, pid), today=today
        )
        assert info["datasheet"] is not None
        assert info["certs"][CertificateType.CE]["status"] == "expired"
        assert info["certs"][CertificateType.FCC]["status"] == "expiring"
        assert info["certs"][CertificateType.ROHS]["status"] == "valid"
        assert info["certs"][CertificateType.ISO]["status"] == "missing"
        assert info["certs_present"] == 3
        assert len(info["expired"]) == 1 and len(info["expiring"]) == 1
        assert info["specs_filled"] == 1 and info["wp_bound"] is True
    listing = client.get("/product-assets")
    assert "已过期" in listing.text
    assert "90天内到期" in listing.text
    detail = client.get(f"/product-assets/{pid}")
    assert "已过期" in detail.text and "天后到期" in detail.text


def test_download_requires_login(client, uploads):
    with SessionLocal() as db:
        product = _product(db)
        asset = _store(
            db, product, filename="secret.pdf",
            asset_type="certificate", cert_type="CE",
        )
        asset_id = asset.id
    anon = TestClient(app, raise_server_exceptions=False)
    resp = anon.get(f"/product-assets/assets/{asset_id}/download",
                    follow_redirects=False)
    assert resp.status_code in (302, 303, 401)
    assert PDF not in resp.content
    # Logged-in download works and is an attachment.
    resp = client.get(f"/product-assets/assets/{asset_id}/download")
    assert resp.status_code == 200 and resp.content == PDF
    assert "attachment" in resp.headers["content-disposition"]


def test_product_delete_removes_asset_files(client, uploads):
    with SessionLocal() as db:
        product = _product(db)
        asset = _store(db, product)
        pid, path = product.id, uploads / asset.stored_path
    assert path.exists()
    resp = client.post(f"/products/{pid}/delete", follow_redirects=False)
    assert resp.status_code == 303
    assert not path.exists()
    with SessionLocal() as db:
        assert db.query(ProductAsset).count() == 0


def test_sync_fills_slug_but_never_overwrites(client, uploads):
    html = (
        '<article class="product-card">'
        '<a class="product-card-image" href="/products/k400/">img</a>'
        '<div class="product-card-body">'
        '<div class="product-meta"><span>K400</span><span>ESSENTIAL</span></div>'
        "<h3>Wireless Presentation Remote</h3><p>Presenter.</p>"
        "</div></article>"
    )
    rows = parse_listing_page("products", html)
    assert rows[0]["wp_slug"] == "k400"
    with SessionLocal() as db:
        sync_products(db, lambda: rows)
        product = db.query(Product).filter_by(sku="K400").one()
        assert product.wp_slug == "k400"
        product.wp_slug = "k400-custom"
        product.wp_page_id = 77
        product.screen_size = '24"'
        db.commit()
        sync_products(db, lambda: rows)
        db.refresh(product)
        assert product.wp_slug == "k400-custom"
        assert product.wp_page_id == 77
        assert product.screen_size == '24"'


def _mail_setup(db):
    account = MailAccount(
        name="Sales", provider=MailProvider.IMAP_SMTP,
        email="sales@example.com", can_send=True,
    )
    db.add(account)
    product = _product(db)
    asset = _store(
        db, product, filename="k400-datasheet.pdf", version="v2",
    )
    db.commit()
    return account, product, asset


def test_mail_compose_picker_and_send_attachment(client, uploads, monkeypatch):
    with SessionLocal() as db:
        account, product, asset = _mail_setup(db)
        account_id, asset_id = account.id, asset.id
    compose = client.get("/mail/compose")
    assert compose.status_code == 200
    assert "附产品资料" in compose.text
    assert f'value="{asset_id}"' in compose.text
    assert "k400-datasheet" in compose.text or "Datasheet" in compose.text

    captured = {}

    def fake_send_mail(db, *args, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(id=123)

    monkeypatch.setattr("app.routers.mail.send_mail", fake_send_mail)
    resp = client.post(
        "/mail/send",
        data={
            "account_id": str(account_id),
            "to": "buyer@example.com",
            "subject": "K400 datasheet",
            "body": "Attached.",
            "asset_ids": [str(asset_id)],
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert captured["attachments"] == [
        ("k400-datasheet.pdf", PDF, "application/pdf")
    ]


def test_mail_send_rejects_stale_asset(client, uploads, monkeypatch):
    with SessionLocal() as db:
        account, product, asset = _mail_setup(db)
        old_id, account_id = asset.id, account.id
        _store(
            db, product, data=PDF + b"new",
            filename="k400-datasheet-v3.pdf", version="v3",
        )
    called = []
    monkeypatch.setattr(
        "app.routers.mail.send_mail",
        lambda db, **kw: called.append(kw),
    )
    resp = client.post(
        "/mail/send",
        data={
            "account_id": str(account_id),
            "to": "buyer@example.com",
            "subject": "stale",
            "body": "x",
            "asset_ids": [str(old_id)],
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]  # Chinese stale-asset message
    assert called == []


def test_build_mime_carries_asset_attachment():
    msg = build_mime(
        from_addr="sales@example.com",
        to_addrs=["buyer@example.com"],
        cc_addrs=[],
        subject="Docs",
        body_text="See attached.",
        attachments=[("ce.pdf", PDF, "application/pdf")],
    )
    parts = list(msg.iter_attachments())
    assert len(parts) == 1
    assert parts[0].get_filename() == "ce.pdf"
    assert parts[0].get_payload(decode=True) == PDF


def test_quote_detail_and_form_show_current_assets(client, uploads):
    with SessionLocal() as db:
        product = _product(db)
        asset = _store(
            db, product, filename="k400-ce.pdf",
            asset_type="certificate", cert_type="CE",
            title="K400 CE certificate",
        )
        quote = Quote(quote_number="Q-ASSET-1", currency="USD")
        db.add(quote)
        db.flush()
        db.add(QuoteLineItem(
            quote_id=quote.id, product_id=product.id,
            description="K400", quantity=10, unit_price=20,
        ))
        db.commit()
        quote_id, asset_id = quote.id, asset.id
    for url in (f"/quotes/{quote_id}", f"/quotes/{quote_id}/edit", "/quotes/new"):
        resp = client.get(url)
        assert resp.status_code == 200, url
        assert "产品资料与认证" in resp.text
        assert "K400 CE certificate" in resp.text
        assert f"/product-assets/assets/{asset_id}/download" in resp.text


def test_migration_single_head_backfill_and_roundtrip(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect, text

    db_file = tmp_path / "mig.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    cfg = Config("alembic.ini")
    assert ScriptDirectory.from_config(cfg).get_heads() == ["d4e5f6a7b801"]  # quote requests migration

    # Start from the previous head and seed the known models.
    command.upgrade(cfg, "7f85bab6e70c")
    engine = create_engine(f"sqlite:///{db_file}")
    with engine.begin() as conn:
        for sku, name in (
            ("K400", "K400"),
            ("PRIME-SLIM-24", "Prime Slim 24"),
            ("CORE-HOME", "Core Home"),
            ("CORE-BUSINESS", "Core Business"),
            ("GO-22", "Go 22"),
        ):
            conn.execute(
                text(
                    "INSERT INTO products (name, sku, category, spec, unit,"
                    " currency, notes, created_at, updated_at) VALUES"
                    " (:name, :sku, '', '', 'pc', 'USD', '',"
                    " CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {"name": name, "sku": sku},
            )
    command.upgrade(cfg, "head")
    insp = inspect(engine)
    assert "product_assets" in insp.get_table_names()
    cols = {c["name"] for c in insp.get_columns("products")}
    assert {"wp_page_id", "wp_slug", "screen_size", "cpu_options",
            "moq", "gross_weight"} <= cols
    with engine.connect() as conn:
        rows = {
            r.sku: (r.wp_page_id, r.wp_slug)
            for r in conn.execute(
                text("SELECT sku, wp_page_id, wp_slug FROM products")
            )
        }
    assert rows["K400"] == (77, "k400")
    assert rows["PRIME-SLIM-24"] == (232, "prime-slim")
    assert rows["CORE-HOME"][0] == 423
    assert rows["CORE-BUSINESS"][0] == 422
    assert rows["GO-22"] == (None, "")

    command.downgrade(cfg, "7f85bab6e70c")
    insp = inspect(engine)
    assert "product_assets" not in insp.get_table_names()
    cols = {c["name"] for c in insp.get_columns("products")}
    assert "wp_page_id" not in cols and "screen_size" not in cols
    command.upgrade(cfg, "head")
    assert "product_assets" in inspect(engine).get_table_names()


def test_presenter_spec_fields_form_api_and_completeness(client, uploads):
    with SessionLocal() as db:
        pid = _product(db).id  # category="Remote"
    resp = client.post(
        f"/product-assets/{pid}/specs",
        data={
            "wireless_range": "Up to 39 ft (12 m)",
            "laser_range": "Up to 328 ft (100 m)",
            "controls": "Slide forward/back\nRed laser",
            "power_battery": "2 AAA batteries (not included)",
            "connectivity": "2.4 GHz USB receiver",
            "warranty": "1-year warranty",
            "certifications": "CE/FCC/RoHS per customer requirement",
            "moq": "10",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    with SessionLocal() as db:
        product = db.get(Product, pid)
        assert product.wireless_range == "Up to 39 ft (12 m)"
        assert product.controls == "Slide forward/back\nRed laser"
        assert product.certifications.startswith("CE/FCC/RoHS")
        assert product.specs_filled == 8
        # Remote: shared 7 + presenter 7; empty AIO fields don't count.
        assert product.specs_total == 14
        info = asset_service.completeness_for(product, [])
        assert info["specs_filled"] == 8 and info["specs_total"] == 14
    detail = client.get(f"/product-assets/{pid}")
    assert detail.status_code == 200
    assert "无线控制距离" in detail.text and "8/14" in detail.text
    api = client.get(f"/api/products/{pid}")
    assert api.json()["laser_range"] == "Up to 328 ft (100 m)"
    assert api.json()["warranty"] == "1-year warranty"


def test_specs_total_category_aware_denominator():
    remote = Product(sku="R1", name="R1", category="Remote")
    assert remote.specs_total == 14  # shared 7 + presenter 7
    aio = Product(sku="A1", name="A1", category="All-in-One PC")
    assert aio.specs_total == 12  # shared 7 + AIO 5
    unknown = Product(sku="U1", name="U1", category="")
    assert unknown.specs_total == 19  # no signal: both groups
    # Filling a group makes it count even without a category.
    unknown.wireless_range = "12 m"
    assert unknown.specs_total == 14
    # A stray cross-group value pulls that group in too, so
    # filled can never exceed total.
    remote.cpu_options = "Intel N100"
    assert remote.specs_total == 19


def test_migration_presenter_columns_roundtrip(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect

    db_file = tmp_path / "mig.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    cfg = Config("alembic.ini")
    assert ScriptDirectory.from_config(cfg).get_heads() == ["d4e5f6a7b801"]  # quote requests migration

    presenter_cols = {
        "wireless_range", "laser_range", "controls", "power_battery",
        "connectivity", "warranty", "certifications",
    }
    command.upgrade(cfg, "d2f7a91c4b03")
    engine = create_engine(f"sqlite:///{db_file}")
    cols = {c["name"] for c in inspect(engine).get_columns("products")}
    assert not (presenter_cols & cols)

    command.upgrade(cfg, "head")
    cols = {c["name"] for c in inspect(engine).get_columns("products")}
    assert presenter_cols <= cols

    command.downgrade(cfg, "d2f7a91c4b03")
    cols = {c["name"] for c in inspect(engine).get_columns("products")}
    assert not (presenter_cols & cols)

    command.upgrade(cfg, "head")
    cols = {c["name"] for c in inspect(engine).get_columns("products")}
    assert presenter_cols <= cols
