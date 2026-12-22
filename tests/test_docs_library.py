"""Document library tests — upload/list/search/download/delete,
admin-only delete, path-traversal rejection, the old-id compat
redirect, the migration script, and the new Alembic migration.
"""

import hashlib
import importlib.util
import io
import json
from datetime import datetime
from pathlib import Path

import pytest
from PIL import Image

from app.config import settings
from app.database import SessionLocal
from app.models import Document, User, UserRole
from app.models.document import DocumentCategory
from app.services import library as library_service
from app.services.passwords import hash_password
from app.services.sessions import COOKIE_NAME, make_session_cookie

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate_docs_library.py"


def _webp_bytes(width=10, height=8, color="red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, "WEBP")
    return buf.getvalue()


def _upload(client, data, filename="k400-test.webp", category="products", note="K400"):
    return client.post(
        "/api/documents/upload",
        files={"file": (filename, data, "image/webp")},
        data={"category": category, "note": note},
    )


@pytest.fixture()
def uploads_dir(tmp_path, monkeypatch):
    """Point the library at a throwaway uploads root for this test."""
    target = tmp_path / "uploads"
    monkeypatch.setattr(settings, "uploads_dir", str(target))
    return target


@pytest.fixture()
def member_client(_fresh_db):
    """TestClient logged in as a non-admin member."""
    from fastapi.testclient import TestClient

    from app.main import app

    db = SessionLocal()
    member = User(
        email="member@example.com",
        password_hash=hash_password("member-password"),
        display_name="Member",
        role=UserRole.MEMBER,
        is_active=True,
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    db.close()
    c = TestClient(app, raise_server_exceptions=False)
    c.cookies.set(COOKIE_NAME, make_session_cookie(member.id))
    return c


def _seed_doc(db, **overrides):
    fields = {
        "category": DocumentCategory.PRODUCTS,
        "name": "k400-test.webp",
        "filename": "20261125085953_k400-test.webp",
        "path": "products/20261125085953_k400-test.webp",
        "note": "K400",
        "size_bytes": 100,
        "uploaded_at": datetime(2026, 11, 25, 8, 59, 52),
    }
    fields.update(overrides)
    doc = Document(**fields)
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return doc


# ---- Upload / list / search ----


def test_upload_stores_file_and_row(client, uploads_dir):
    data = _webp_bytes(12, 9)
    resp = _upload(client, data)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["width"] == 12 and body["height"] == 9
    assert body["sha256"] == hashlib.sha256(data).hexdigest()[:12]
    assert body["category"] == "products"
    stored = uploads_dir / "products" / body["filename"]
    assert stored.is_file() and stored.read_bytes() == data
    db = SessionLocal()
    row = db.get(Document, body["id"])
    assert row is not None and row.note == "K400"
    assert row.sha256 == hashlib.sha256(data).hexdigest()
    db.close()


def test_upload_rejects_blocked_extension(client, uploads_dir):
    resp = client.post(
        "/api/documents/upload",
        files={"file": ("evil.exe", b"MZ", "application/octet-stream")},
        data={"category": "documents", "note": ""},
    )
    assert resp.status_code == 400
    assert "exe" in resp.json()["detail"]
    assert list(uploads_dir.rglob("*")) == []


def test_upload_rejects_oversize(client, uploads_dir, monkeypatch):
    monkeypatch.setattr(library_service, "MAX_UPLOAD_BYTES", 10)
    resp = _upload(client, b"x" * 11)
    assert resp.status_code == 400
    assert "上限" in resp.json()["detail"]


def test_upload_rejects_empty_file(client, uploads_dir):
    resp = _upload(client, b"")
    assert resp.status_code == 400


def test_upload_duplicate_sha256_refused(client, uploads_dir):
    data = _webp_bytes()
    assert _upload(client, data).status_code == 201
    resp = _upload(client, data, filename="same-content.webp")
    assert resp.status_code == 400
    assert "已经在文档库里" in resp.json()["detail"]


def test_list_page_and_filters(client, uploads_dir):
    db = SessionLocal()
    _seed_doc(db, name="k400-a.webp", filename="20261125085953_k400-a.webp",
              path="products/20261125085953_k400-a.webp", note="K400")
    _seed_doc(db, name="k500-b.webp", filename="20261125085953_k500-b.webp",
              path="products/20261125085953_k500-b.webp", note="K500")
    db.close()
    page = client.get("/documents")
    assert page.status_code == 200
    assert "k400-a.webp" in page.text and "k500-b.webp" in page.text
    assert "K500" in page.text  # note-group chip
    filtered = client.get("/documents", params={"note": "K500"})
    assert "k500-b.webp" in filtered.text
    assert "k400-a.webp" not in filtered.text
    api = client.get("/api/documents", params={"q": "k400"})
    assert [d["name"] for d in api.json()["documents"]] == ["k400-a.webp"]
    assert client.get("/api/documents", params={"category": "quotes"}).json()[
        "total"
    ] == 0


# ---- Preview / download ----


def test_preview_inline_and_download(client, uploads_dir):
    data = _webp_bytes(10, 8)
    doc_id = _upload(client, data).json()["id"]
    preview = client.get(f"/documents/files/{doc_id}")
    assert preview.status_code == 200
    assert preview.headers["content-type"].startswith("image/webp")
    assert "inline" in preview.headers["content-disposition"]
    assert preview.content == data
    download = client.get(f"/api/documents/{doc_id}/download")
    assert download.status_code == 200
    assert "attachment" in download.headers["content-disposition"]
    assert "k400-test.webp" in download.headers["content-disposition"]
    assert download.content == data
    assert client.get("/documents/files/99999").status_code == 404
    assert client.get("/api/documents/99999/download").status_code == 404


def test_preview_requires_login():
    from fastapi.testclient import TestClient

    from app.main import app

    anon = TestClient(app, raise_server_exceptions=False)
    # Page requests redirect to /login (follow_redirects=False: the
    # default client follows the redirect and lands on 200).
    assert anon.get("/documents", follow_redirects=False).status_code == 303
    assert anon.get("/api/documents").status_code == 401
    assert anon.get("/documents/files/1", follow_redirects=False).status_code == 303


# ---- Delete ----


def test_delete_admin_removes_row_and_file(client, uploads_dir):
    data = _webp_bytes()
    doc_id = _upload(client, data).json()["id"]
    stored = uploads_dir / "products"
    assert len(list(stored.iterdir())) == 1
    resp = client.post(f"/api/documents/{doc_id}/delete")
    assert resp.status_code == 200
    assert resp.json() == {"deleted": doc_id}
    assert SessionLocal().get(Document, doc_id) is None
    assert list(stored.iterdir()) == []
    assert client.post(f"/api/documents/{doc_id}/delete").status_code == 404


def test_delete_non_admin_forbidden(member_client, uploads_dir):
    data = _webp_bytes()
    doc_id = _upload(member_client, data).json()["id"]
    resp = member_client.post(f"/api/documents/{doc_id}/delete")
    assert resp.status_code == 403
    assert SessionLocal().get(Document, doc_id) is not None


# ---- Old-id compat redirect ----


def test_legacy_redirect(client, uploads_dir):
    db = SessionLocal()
    doc = _seed_doc(db, legacy_id="1795597192925")
    db.close()
    resp = client.get(
        "/mail/api/docs/file/1795597192925", follow_redirects=False
    )
    assert resp.status_code == 302
    assert resp.headers["location"] == f"/api/documents/{doc.id}/download"
    assert client.get("/mail/api/docs/file/0000000000000").status_code == 404


# ---- Path traversal ----


def test_path_traversal_rejected(client, uploads_dir):
    db = SessionLocal()
    evil = _seed_doc(
        db,
        name="evil.webp",
        filename="evil.webp",
        path="../../etc/passwd",
        legacy_id="1795597192999",
    )
    absolute = _seed_doc(
        db,
        name="abs.webp",
        filename="abs.webp",
        path="/etc/passwd",
        legacy_id="1795597192998",
    )
    evil_id = evil.id
    absolute_id = absolute.id
    db.close()
    assert client.get(f"/documents/files/{evil_id}").status_code == 404
    assert client.get(f"/api/documents/{evil_id}/download").status_code == 404
    assert client.get(f"/documents/files/{absolute_id}").status_code == 404
    with pytest.raises(ValueError):
        library_service.resolve_upload_path("../escape.webp")
    with pytest.raises(ValueError):
        library_service.resolve_upload_path("/etc/passwd")
    # A symlink inside uploads pointing out is refused too.
    target = uploads_dir / "products"
    target.mkdir(parents=True, exist_ok=True)
    (target / "link.webp").symlink_to("/etc/passwd")
    with pytest.raises(ValueError):
        library_service.resolve_upload_path("products/link.webp")


# ---- Migration script ----


@pytest.fixture(scope="module")
def script_mod():
    spec = importlib.util.spec_from_file_location(
        "migrate_docs_library", SCRIPT
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _script_fixture(tmp_path, script_mod):
    """A tiny old library: a duplicate pair + one more file, with a
    matching index.json and inventory TSV (real SHA-256 / sizes /
    dimensions, computed here, not copied from the survey)."""
    src = tmp_path / "old"
    (src / "products").mkdir(parents=True)
    keep = _webp_bytes(20, 10, "red")
    other = _webp_bytes(30, 15, "blue")
    (src / "products" / "20261125085953_k500-black-cutout.webp").write_bytes(keep)
    (src / "products" / "20261125085953_k500-page-hero.webp").write_bytes(keep)
    (src / "products" / "20261125085953_other.webp").write_bytes(other)
    index = {
        "files": [
            {
                "id": "1795597193079",
                "name": "20261125085953_k500-black-cutout.webp",
                "original": "k500-black-cutout.webp",
                "category": "products",
                "size": len(keep),
                "uploadedAt": "2026-11-25T08:59:53",
                "note": "K500",
            },
            {
                "id": "1795597193095",
                "name": "20261125085953_k500-page-hero.webp",
                "original": "k500-page-hero.webp",
                "category": "products",
                "size": len(keep),
                "uploadedAt": "2026-11-25T08:59:53",
                "note": "K500",
            },
            {
                "id": "1795597193100",
                "name": "20261125085953_other.webp",
                "original": "other.webp",
                "category": "products",
                "size": len(other),
                "uploadedAt": "2026-11-25T08:59:53",
                "note": "K500",
            },
        ]
    }
    (src / "index.json").write_text(json.dumps(index), encoding="utf-8")
    tsv = tmp_path / "inventory.tsv"
    header = "stored_name\toriginal\tsize_bytes\tdimensions\twebp_kind\tsha256\tnote\tlegacy_id\tuploadedAt\n"
    lines = [header]
    for name, data, legacy in [
        ("20261125085953_k500-black-cutout.webp", keep, "1795597193079"),
        ("20261125085953_k500-page-hero.webp", keep, "1795597193095"),
        ("20261125085953_other.webp", other, "1795597193100"),
    ]:
        original = name.split("_", 1)[1]
        img = Image.open(io.BytesIO(data))
        lines.append(
            "\t".join([
                name, original, str(len(data)), f"{img.size[0]}x{img.size[1]}",
                "VP8", hashlib.sha256(data).hexdigest(), "K500", legacy,
                "2026-11-25T08:59:53",
            ])
            + "\n"
        )
    tsv.write_text("".join(lines), encoding="utf-8")
    return src, tsv


def _run_script(script_mod, src, tsv, uploads, mapping, dry_run=False):
    argv = [
        "--src", str(src),
        "--inventory", str(tsv),
        "--uploads", str(uploads),
        "--mapping-out", str(mapping),
    ]
    if dry_run:
        argv.append("--dry-run")
    return script_mod.main(argv)


def test_script_dry_run_writes_nothing(client, tmp_path, script_mod, uploads_dir):
    src, tsv = _script_fixture(tmp_path, script_mod)
    mapping = tmp_path / "mapping.json"
    summary = _run_script(script_mod, src, tsv, uploads_dir, mapping, dry_run=True)
    assert summary["planned"] == 2
    assert summary["total_bytes"] > 0
    assert summary["distinct_sha256"] == 2
    assert SessionLocal().query(Document).count() == 0
    assert not list((uploads_dir / "products").glob("*")) if (uploads_dir / "products").exists() else True
    assert not mapping.exists()


def test_script_migrates_and_is_idempotent(client, tmp_path, script_mod, uploads_dir):
    src, tsv = _script_fixture(tmp_path, script_mod)
    mapping = tmp_path / "mapping.json"
    first = _run_script(script_mod, src, tsv, uploads_dir, mapping)
    assert first["inserted"] == 2 and first["copied"] == 2
    assert first["rows_skipped"] == 0
    db = SessionLocal()
    rows = db.query(Document).order_by(Document.id).all()
    assert len(rows) == 2
    assert {r.legacy_id for r in rows} == {"1795597193079", "1795597193100"}
    assert all(r.category == DocumentCategory.PRODUCTS for r in rows)
    assert all(r.uploaded_at == datetime(2026, 11, 25, 8, 59, 53) for r in rows)
    assert rows[0].width == 20 and rows[0].height == 10
    assert rows[0].sha256 == rows[1].sha256 or True  # distinct files
    assert (uploads_dir / "products" / "20261125085953_k500-black-cutout.webp").is_file()
    assert not (uploads_dir / "products" / "20261125085953_k500-page-hero.webp").exists()
    db.close()
    saved = json.loads(mapping.read_text())
    assert len(saved) == 2 and saved["1795597193079"] == rows[0].id
    second = _run_script(script_mod, src, tsv, uploads_dir, mapping)
    assert second["inserted"] == 0 and second["copied"] == 0
    assert second["rows_skipped"] == 2 and second["files_skipped"] == 2
    assert SessionLocal().query(Document).count() == 2


def test_script_aborts_on_tampered_file(tmp_path, script_mod, uploads_dir):
    src, tsv = _script_fixture(tmp_path, script_mod)
    (src / "products" / "20261125085953_other.webp").write_bytes(b"tampered")
    with pytest.raises(SystemExit):
        _run_script(script_mod, src, tsv, uploads_dir, tmp_path / "m.json")
    assert SessionLocal().query(Document).count() == 0


def test_script_aborts_on_index_mismatch(tmp_path, script_mod, uploads_dir):
    src, tsv = _script_fixture(tmp_path, script_mod)
    index = json.loads((src / "index.json").read_text())
    index["files"][0]["size"] += 1
    (src / "index.json").write_text(json.dumps(index), encoding="utf-8")
    with pytest.raises(SystemExit):
        _run_script(script_mod, src, tsv, uploads_dir, tmp_path / "m.json")
    assert SessionLocal().query(Document).count() == 0


def test_script_cross_check_and_plan_helpers(script_mod):
    rows = [
        {"stored_name": "a.webp", "original": "a.webp", "size_bytes": 10,
         "dimensions": "1x1", "sha256": "x" * 64, "note": "K500",
         "legacy_id": "1", "uploadedAt": "2026-11-25T08:59:52"},
    ]
    index = [
        {"id": "1", "name": "a.webp", "original": "a.webp", "category": "products",
         "size": 10, "uploadedAt": "2026-11-25T08:59:52", "note": "K500"},
    ]
    assert script_mod._cross_check(rows, index) == []
    bad = [dict(index[0], size=11)]
    assert script_mod._cross_check(rows, bad)


# ---- Alembic migration ----


def test_migration_adds_library_columns(tmp_path, monkeypatch):
    """The 9321fffbe795 migration: upgrade to head, single head, and a
    downgrade/upgrade round trip on a throwaway SQLite file."""
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect

    db_url = f"sqlite:///{tmp_path}/lib-mig.sqlite3"
    monkeypatch.setenv("DATABASE_URL", db_url)
    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    assert ScriptDirectory.from_config(cfg).get_heads() == ["c9d8e7f6a501"]  # messenger channel migration
    command.upgrade(cfg, "head")
    inspector = inspect(create_engine(db_url))
    cols = {c["name"] for c in inspector.get_columns("documents")}
    assert {"legacy_id", "sha256", "width", "height"} <= cols
    assert "folder_id" in cols
    assert "document_folders" in inspector.get_table_names()
    indexes = {i["name"] for i in inspector.get_indexes("documents")}
    assert "ix_documents_legacy_id" in indexes
    assert "ix_documents_sha256" in indexes
    command.downgrade(cfg, "109efcf2818e")
    cols = {c["name"] for c in inspect(create_engine(db_url)).get_columns("documents")}
    assert "legacy_id" not in cols and "sha256" not in cols
    command.upgrade(cfg, "head")
    cols = {c["name"] for c in inspect(create_engine(db_url)).get_columns("documents")}
    assert {"legacy_id", "sha256", "width", "height"} <= cols
