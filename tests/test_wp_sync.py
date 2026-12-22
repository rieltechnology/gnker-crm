"""产品资料与认证库 Phase 2: WordPress sync (mocked WP REST).

No test touches the real gnker.com: every WP call goes through an
httpx MockTransport fake. The Application Password used here is a
throwaway fixture value, never a real credential.
"""

import json
from datetime import date, timedelta

import httpx
import pytest

from app.config import settings
from app.database import SessionLocal
from app.models import Product, ProductAsset, User, UserRole, WpSyncLog
from app.services import app_settings, wp_sync
from app.services import product_assets as asset_service
from app.services.passwords import hash_password
from app.services.sessions import COOKIE_NAME, make_session_cookie

PDF = b"%PDF-1.4\n% fake datasheet body\n%%EOF\n"
FAKE_PASSWORD = "abcd efgh ijkl mnop"  # fixture only, not a real secret
HAND_COPY = "<h1>K400</h1>\n<p>Hand-written marketing copy.</p>\n"


@pytest.fixture()
def uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "uploads_dir", str(tmp_path))
    return tmp_path


class FakeWp:
    """In-memory WordPress REST fake recording every request."""

    def __init__(self, page_content=HAND_COPY):
        self.page_content = page_content
        self.media_seq = 100
        self.requests = []  # (method, path)
        self.fail_page_get = False
        self.fail_media = False
        self.auth_headers = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        self.auth_headers.append(request.headers.get("authorization", ""))
        if path == "/wp-json/wp/v2/users/me":
            if not request.headers.get("authorization"):
                return httpx.Response(401, json={"code": "rest_not_logged_in"})
            return httpx.Response(200, json={
                "id": 7, "name": "Sales", "slug": "sales",
                "roles": ["administrator"],
            })
        if path == "/wp-json/wp/v2/media" and request.method == "POST":
            if self.fail_media:
                return httpx.Response(500, json={
                    "code": "rest_upload_error", "message": "disk full",
                })
            self.media_seq += 1
            filename = request.headers.get("content-disposition", "")
            name = filename.split('filename="')[-1].rstrip('"') or "file.pdf"
            return httpx.Response(201, json={
                "id": self.media_seq,
                "source_url": f"https://www.gnker.com/wp-content/uploads/{name}",
            })
        if path == "/wp-json/wp/v2/pages/77":
            if request.method == "GET":
                if self.fail_page_get:
                    return httpx.Response(500, json={
                        "code": "internal", "message": "boom",
                    })
                return httpx.Response(200, json={
                    "id": 77,
                    "link": "https://www.gnker.com/products/k400/",
                    "title": {"raw": "K400", "rendered": "K400"},
                    "content": {"raw": self.page_content,
                                "rendered": self.page_content},
                })
            payload = json.loads(request.content)
            self.page_content = payload["content"]
            return httpx.Response(200, json={
                "id": 77, "link": "https://www.gnker.com/products/k400/",
            })
        if path == "/products/k400/":
            return httpx.Response(200, text="<html>warm</html>")
        return httpx.Response(404, json={"code": "rest_no_route"})

    @property
    def transport(self):
        return httpx.MockTransport(self.handler)

    def count(self, method, path):
        return self.requests.count((method, path))


def _product(db, **kwargs):
    kwargs.setdefault("wp_page_id", 77)
    kwargs.setdefault("wp_slug", "k400")
    kwargs.setdefault("moq", 10)
    kwargs.setdefault("sample_lead_time", "3-5 working days")
    product = Product(sku="K400", name="K400", category="Remote", **kwargs)
    db.add(product)
    db.commit()
    db.refresh(product)
    return product


def _store(db, product, **kwargs):
    kwargs.setdefault("data", PDF)
    kwargs.setdefault("filename", "k400-datasheet.pdf")
    kwargs.setdefault("asset_type", "datasheet")
    kwargs.setdefault("title", "K400 Datasheet")
    asset, error = asset_service.store_asset(db, product, **kwargs)
    assert error is None, error
    return asset


def _configure(db):
    wp_sync.save_config(
        db, "https://www.gnker.com/", "sales@gnker.com", FAKE_PASSWORD
    )


def _patch_transport(monkeypatch, fake):
    original = wp_sync.make_client
    monkeypatch.setattr(
        wp_sync, "make_client",
        lambda config, transport=None: original(
            config, transport=fake.transport
        ),
    )


# ---- settings / credentials ----

def test_config_encrypted_masked_and_empty_keeps(client):
    with SessionLocal() as db:
        _configure(db)
        stored = app_settings.get_setting(db, "wp_app_password")
        assert stored and FAKE_PASSWORD not in stored  # encrypted at rest
        config = wp_sync.get_config(db)
        assert config.site_url == "https://www.gnker.com"  # slash trimmed
        assert config.app_password == FAKE_PASSWORD
        assert wp_sync.masked_password(db).endswith("mnop")
        # Empty password submit keeps the stored value.
        wp_sync.save_config(db, "https://www.gnker.com", "other@x.com", "")
        assert wp_sync.get_config(db).app_password == FAKE_PASSWORD
        assert wp_sync.get_config(db).username == "other@x.com"
    page = client.get("/settings/wordpress")
    assert page.status_code == 200
    assert FAKE_PASSWORD not in page.text
    assert "mnop" in page.text
    bad = client.post(
        "/settings/wordpress",
        data={"wp_site_url": "not-a-url", "wp_username": "u",
              "wp_app_password": ""},
        follow_redirects=False,
    )
    assert bad.status_code == 400


def test_settings_and_publish_are_admin_only(client):
    with SessionLocal() as db:
        member = User(
            email="member@example.com",
            password_hash=hash_password("member-password"),
            display_name="Member", role=UserRole.MEMBER, is_active=True,
        )
        db.add(member)
        db.commit()
        db.refresh(member)
        member_id = member.id
        pid = _product(db).id
    client.cookies.set(COOKIE_NAME, make_session_cookie(member_id))
    assert client.get("/settings/wordpress").status_code == 403
    assert client.get(f"/product-assets/{pid}/wp-preview").status_code == 403
    assert client.post(
        f"/product-assets/{pid}/wp-publish", follow_redirects=False
    ).status_code == 403


def test_connection_test_success_and_failure(client, monkeypatch):
    fake = FakeWp()
    with SessionLocal() as db:
        assert wp_sync.test_connection(db)["ok"] is False  # unconfigured
        _configure(db)
        result = wp_sync.test_connection(db, transport=fake.transport)
        assert result["ok"] is True
        assert result["user_id"] == 7
        assert result["roles"] == ["administrator"]
        assert FAKE_PASSWORD not in result["detail"]
        # Basic auth was sent, spaces stripped from the app password.
        assert fake.auth_headers[-1].startswith("Basic ")

    def deny(request):
        return httpx.Response(401, json={
            "code": "rest_forbidden", "message": "bad password",
        })

    with SessionLocal() as db:
        result = wp_sync.test_connection(
            db, transport=httpx.MockTransport(deny)
        )
        assert result["ok"] is False
        assert "401" in result["detail"]

    _patch_transport(monkeypatch, fake)
    page = client.post("/settings/wordpress/test")
    assert page.status_code == 200
    assert "连接成功" in page.text


# ---- managed block ----

def test_managed_block_insert_replace_preserve_outside(client, uploads):
    with SessionLocal() as db:
        product = _product(db, cpu_options="Intel N100\nIntel i5")
        asset = _store(db, product)
        asset.wp_media_id = 101
        asset.wp_media_url = "https://www.gnker.com/wp-content/uploads/d.pdf"
        db.commit()
        block = wp_sync.render_managed_block(product, [asset])
    assert "MOQ" in block and ">10<" in block
    assert "Intel N100<br>Intel i5" in block
    assert "Screen" not in block  # empty specs omitted, never guessed
    assert 'href="https://www.gnker.com/wp-content/uploads/d.pdf"' in block

    inserted = wp_sync.replace_managed_block(HAND_COPY, block)
    assert inserted.startswith(HAND_COPY)
    assert wp_sync.extract_managed_block(inserted) == block

    new_block = block.replace(">10<", ">20<")
    replaced = wp_sync.replace_managed_block(inserted, new_block)
    assert replaced.startswith(HAND_COPY)  # hand copy untouched
    assert ">20<" in replaced and ">10<" not in replaced

    duplicated = replaced + "\n" + new_block
    collapsed = wp_sync.replace_managed_block(duplicated, new_block)
    assert collapsed.count(wp_sync.BLOCK_START) == 1

    with pytest.raises(wp_sync.WpSyncError):
        wp_sync.replace_managed_block(
            HAND_COPY + wp_sync.BLOCK_START, new_block
        )


def test_render_escapes_html(client, uploads):
    with SessionLocal() as db:
        product = _product(db, gross_weight='<script>alert(1)</script>')
        block = wp_sync.render_managed_block(product, [])
    assert "<script>" not in block
    assert "&lt;script&gt;" in block


def test_diff_generation():
    diff = wp_sync.unified_diff("a\nb\n", "a\nc\n")
    assert "-b" in diff and "+c" in diff
    assert wp_sync.unified_diff("same", "same") == ""


# ---- media upload idempotency ----

def test_media_upload_idempotent_per_version(client, uploads):
    fake = FakeWp()
    with SessionLocal() as db:
        _configure(db)
        product = _product(db)
        asset = _store(db, product, version="v1")
        config = wp_sync.get_config(db)
        with wp_sync.make_client(config, fake.transport) as wp:
            media_id, url, uploaded = wp_sync.upload_asset_media(db, asset, wp)
            assert uploaded is True and media_id == 101
            again_id, again_url, again = wp_sync.upload_asset_media(
                db, asset, wp
            )
            assert (again_id, again_url, again) == (101, url, False)
        assert fake.count("POST", "/wp-json/wp/v2/media") == 1
        assert asset.wp_synced_at is not None

        # A new version is a new row and uploads fresh media.
        asset2 = _store(
            db, product, filename="k400-datasheet-v2.pdf",
            data=PDF + b"v2", version="v2",
        )
        with wp_sync.make_client(config, fake.transport) as wp:
            media2, _url2, uploaded2 = wp_sync.upload_asset_media(
                db, asset2, wp
            )
        assert uploaded2 is True and media2 == 102
        assert fake.count("POST", "/wp-json/wp/v2/media") == 2


# ---- preview / publish / retry ----

def test_preview_writes_nothing(client, uploads):
    fake = FakeWp()
    with SessionLocal() as db:
        _configure(db)
        product = _product(db)
        _store(db, product)
        _store(
            db, product, filename="ce.pdf", asset_type="certificate",
            cert_type="CE", title="K400 CE",
            expiry_date=date.today() - timedelta(days=1),
        )
        preview = wp_sync.build_preview(db, product, transport=fake.transport)
    assert preview["has_block"] is False
    assert len(preview["pending_uploads"]) == 1  # datasheet only
    assert [a.title for a in preview["skipped_expired"]] == ["K400 CE"]
    assert "+<h2>Specifications</h2>" in preview["diff"]
    assert all(method == "GET" for method, _ in fake.requests)


def test_publish_success_then_idempotent(client, uploads):
    fake = FakeWp()
    with SessionLocal() as db:
        _configure(db)
        product = _product(db)
        asset = _store(db, product)
        pid = product.id
        log = wp_sync.publish_product(db, product, transport=fake.transport)
        assert log.status == "success", log.detail
        assert "页面 77 已更新" in log.detail
        assert "缓存预热 HTTP 200" in log.detail
        assert FAKE_PASSWORD not in log.detail
        db.refresh(asset)
        assert asset.wp_media_id == 101
        assert asset.wp_media_url.endswith("k400-datasheet.pdf")
    assert fake.page_content.startswith(HAND_COPY)
    assert "Specifications" in fake.page_content
    assert "k400-datasheet.pdf" in fake.page_content
    assert fake.count("GET", "/products/k400/") == 1  # warm fetch

    # Second publish: no duplicate media, page not re-submitted.
    with SessionLocal() as db:
        product = db.get(Product, pid)
        log2 = wp_sync.publish_product(db, product, transport=fake.transport)
        assert log2.status == "success"
        assert "无变化" in log2.detail
        assert "复用已有媒体" in log2.detail
    assert fake.count("POST", "/wp-json/wp/v2/media") == 1
    assert fake.count("POST", "/wp-json/wp/v2/pages/77") == 1


def test_publish_failure_logged_and_retry(client, uploads):
    fake = FakeWp()
    fake.fail_media = True
    with SessionLocal() as db:
        _configure(db)
        product = _product(db)
        _store(db, product)
        log = wp_sync.publish_product(db, product, transport=fake.transport)
        assert log.status == "failed"
        assert "500" in log.detail
        failed_id = log.id
        # Retry of a non-failed / missing log is refused.
        with pytest.raises(wp_sync.WpSyncError):
            wp_sync.retry_log(db, 99999, transport=fake.transport)

        fake.fail_media = False
        retried = wp_sync.retry_log(db, failed_id, transport=fake.transport)
        assert retried.status == "success", retried.detail
        assert f"重试日志 #{failed_id}" in retried.detail
        with pytest.raises(wp_sync.WpSyncError):
            wp_sync.retry_log(db, retried.id, transport=fake.transport)
        logs = wp_sync.recent_logs(db, product.id)
        assert [row.status for row in logs] == ["success", "failed"]
    assert "Specifications" in fake.page_content


def test_publish_unbound_or_unconfigured_logs_failure(client, uploads):
    fake = FakeWp()
    with SessionLocal() as db:
        product = _product(db, wp_page_id=None)
        log = wp_sync.publish_product(db, product, transport=fake.transport)
        assert log.status == "failed" and "页面 ID" in log.detail
        product.wp_page_id = 77
        db.commit()
        log = wp_sync.publish_product(db, product, transport=fake.transport)
        assert log.status == "failed" and "未配置" in log.detail
    assert fake.requests == []  # nothing reached WordPress


def test_publish_routes_and_detail_log(client, uploads, monkeypatch):
    fake = FakeWp()
    _patch_transport(monkeypatch, fake)
    with SessionLocal() as db:
        _configure(db)
        product = _product(db)
        _store(db, product)
        pid = product.id
    preview = client.get(f"/product-assets/{pid}/wp-preview")
    assert preview.status_code == 200
    assert "拟发布受管区块" in preview.text
    assert "Specifications" in preview.text
    assert fake.count("POST", "/wp-json/wp/v2/pages/77") == 0

    resp = client.post(
        f"/product-assets/{pid}/wp-publish", follow_redirects=False
    )
    assert resp.status_code == 303
    assert "sync=success" in resp.headers["location"]
    detail = client.get(f"/product-assets/{pid}")
    assert "发布到官网" in detail.text
    assert "同步日志" in detail.text or "页面 77 已更新" in detail.text
    assert "官网媒体 #101" in detail.text
    with SessionLocal() as db:
        assert db.query(WpSyncLog).count() == 1
        assert db.query(ProductAsset).one().wp_media_id == 101


# ---- migration ----

def test_migration_single_head_and_roundtrip(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect

    db_file = tmp_path / "mig.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    cfg = Config("alembic.ini")
    assert ScriptDirectory.from_config(cfg).get_heads() == ["c9d8e7f6a501"]  # messenger channel migration

    command.upgrade(cfg, "c4a91f2e8b73")
    engine = create_engine(f"sqlite:///{db_file}")
    assert "wp_sync_log" not in inspect(engine).get_table_names()
    command.upgrade(cfg, "head")
    insp = inspect(engine)
    assert "wp_sync_log" in insp.get_table_names()
    cols = {c["name"] for c in insp.get_columns("product_assets")}
    assert {"wp_media_id", "wp_media_url", "wp_synced_at"} <= cols
    log_cols = {c["name"] for c in insp.get_columns("wp_sync_log")}
    assert {"product_id", "action", "status", "detail",
            "user_id", "created_at"} <= log_cols

    command.downgrade(cfg, "c4a91f2e8b73")
    insp = inspect(engine)
    assert "wp_sync_log" not in insp.get_table_names()
    cols = {c["name"] for c in insp.get_columns("product_assets")}
    assert "wp_media_id" not in cols
    command.upgrade(cfg, "head")
    assert "wp_sync_log" in inspect(engine).get_table_names()


# ---- presenter spec fields in the managed block ----

def test_managed_block_presenter_fields_english_labels(client, uploads):
    with SessionLocal() as db:
        product = _product(
            db,
            wireless_range="Up to 39 ft (12 m)",
            laser_range="Up to 328 ft (100 m)",
            controls="Slide forward/back\nRed laser",
            power_battery="2 AAA batteries (not included)",
            connectivity="2.4 GHz USB receiver",
            warranty="1-year warranty",
            certifications="CE, FCC and RoHS can be arranged per "
                           "customer requirement",
        )
        block = wp_sync.render_managed_block(product, [])
    for label in ("Wireless control range", "Laser pointer range",
                  "Controls", "Power", "Connectivity", "Warranty",
                  "Certifications"):
        assert f"<th>{label}</th>" in block, label
    assert "Up to 39 ft (12 m)" in block
    assert "Slide forward/back<br>Red laser" in block
    # Presenter rows render before the commercial MOQ row.
    assert block.index("Wireless control range") < block.index("<th>MOQ</th>")
    # Empty AIO fields stay omitted.
    assert "Display size" not in block and "Processor" not in block


def test_managed_block_aio_unchanged_no_presenter_rows(client, uploads):
    with SessionLocal() as db:
        product = _product(
            db, screen_size='23.8"', cpu_options="Intel N100",
        )
        block = wp_sync.render_managed_block(product, [])
    assert "<th>Display size</th>" in block
    assert "<th>Processor options</th>" in block
    for label in ("Wireless control range", "Laser pointer range",
                  "Controls", "Power", "Connectivity", "Warranty",
                  "Certifications"):
        assert label not in block, label
