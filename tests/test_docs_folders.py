"""Document library folders + hosted image URL tests.

Folders (user-created, nested, DB rows only — never filesystem paths):
create / rename / delete-when-empty / per-file and bulk move, folder
filtering, upload into a folder, the folder migration (auto-file the
12 product groups by note, idempotent), and the hosted URL shown on
the list page, the detail page and the JSON API (built from the
stored path, never the display name).
"""

import importlib.util
import io
from datetime import datetime
from pathlib import Path

import pytest
from PIL import Image

from app.config import settings
from app.database import SessionLocal
from app.models import Document, DocumentFolder, User, UserRole
from app.models.document import DocumentCategory
from app.services import library as library_service
from app.services.passwords import hash_password
from app.services.sessions import COOKIE_NAME, make_session_cookie

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "7a56330ea40d_docs_library_folders.py"
)


def _webp_bytes(width=10, height=8, color="red") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, "WEBP")
    return buf.getvalue()


def _upload(client, data, filename="k400-test.webp", category="products",
            note="K400", folder_id=None):
    payload = {"category": category, "note": note}
    if folder_id is not None:
        payload["folder_id"] = str(folder_id)
    return client.post(
        "/api/documents/upload",
        files={"file": (filename, data, "image/webp")},
        data=payload,
    )


@pytest.fixture()
def uploads_dir(tmp_path, monkeypatch):
    target = tmp_path / "uploads"
    monkeypatch.setattr(settings, "uploads_dir", str(target))
    return target


@pytest.fixture()
def member_client(_fresh_db):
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


def _make_folder(client, name="K500", parent_id=None):
    return client.post(
        "/api/documents/folders",
        json={"name": name, "parent_id": parent_id},
    )


# ---- Create / rename ----


def test_create_folder_root_and_nested(client):
    resp = _make_folder(client, "K500")
    assert resp.status_code == 201, resp.text
    root = resp.json()
    assert root["name"] == "K500" and root["parent_id"] is None
    child = _make_folder(client, "K500 细节图", parent_id=root["id"])
    assert child.status_code == 201, child.text
    assert child.json()["parent_id"] == root["id"]
    listing = client.get("/api/documents/folders").json()
    assert [f["name"] for f in listing["folders"]] == ["K500", "K500 细节图"]
    assert listing["folders"][1]["depth"] == 1
    assert listing["root_count"] == 0
    page = client.get("/documents")
    assert page.status_code == 200
    assert "K500 细节图" in page.text


def test_create_folder_rejects_empty_duplicate_and_bad_parent(client):
    assert _make_folder(client, "   ").status_code == 400
    assert _make_folder(client, "K500").status_code == 201
    # Same name under the same parent, even in a different case.
    assert _make_folder(client, "k500").status_code == 400
    # Same name under a different parent is fine.
    other = _make_folder(client, "系列")
    assert other.status_code == 201
    assert _make_folder(
        client, "K500", parent_id=other.json()["id"]
    ).status_code == 201
    assert _make_folder(client, "孤儿", parent_id=99999).status_code == 400


def test_rename_folder(client):
    folder = _make_folder(client, "K500").json()
    other = _make_folder(client, "K400").json()
    resp = client.post(
        f"/api/documents/folders/{folder['id']}/rename",
        json={"name": "K500 新版"},
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "K500 新版"
    # Renaming onto a sibling's name is refused.
    assert client.post(
        f"/api/documents/folders/{folder['id']}/rename",
        json={"name": "K400"},
    ).status_code == 400
    assert client.post(
        f"/api/documents/folders/{folder['id']}/rename",
        json={"name": "  "},
    ).status_code == 400
    assert client.post(
        "/api/documents/folders/99999/rename", json={"name": "x"}
    ).status_code == 404
    assert SessionLocal().get(DocumentFolder, other["id"]).name == "K400"


# ---- Delete guard ----


def test_delete_folder_only_when_empty(client, member_client, uploads_dir):
    folder = _make_folder(client, "K500").json()
    child = _make_folder(
        client, "子文件夹", parent_id=folder["id"]
    ).json()
    # A folder with a subfolder cannot be deleted.
    resp = client.post(f"/api/documents/folders/{folder['id']}/delete")
    assert resp.status_code == 400
    assert "子文件夹" in resp.json()["detail"]
    assert client.post(
        f"/api/documents/folders/{child['id']}/delete"
    ).status_code == 200
    # A folder with files cannot be deleted.
    doc_id = _upload(client, _webp_bytes()).json()["id"]
    assert client.post(
        f"/api/documents/{doc_id}/move", json={"folder_id": folder["id"]}
    ).status_code == 200
    resp = client.post(f"/api/documents/folders/{folder['id']}/delete")
    assert resp.status_code == 400
    assert "文件" in resp.json()["detail"]
    # Non-admins cannot delete folders at all.
    assert member_client.post(
        f"/api/documents/folders/{folder['id']}/delete"
    ).status_code == 403
    # Move the file out, then the delete goes through.
    assert client.post(
        f"/api/documents/{doc_id}/move", json={"folder_id": None}
    ).status_code == 200
    assert client.post(
        f"/api/documents/folders/{folder['id']}/delete"
    ).status_code == 200
    assert SessionLocal().get(DocumentFolder, folder["id"]) is None
    assert client.post(
        "/api/documents/folders/99999/delete"
    ).status_code == 404


# ---- Move ----


def test_move_document_single(client, uploads_dir):
    folder = _make_folder(client, "K500").json()
    doc_id = _upload(client, _webp_bytes()).json()["id"]
    resp = client.post(
        f"/api/documents/{doc_id}/move", json={"folder_id": folder["id"]}
    )
    assert resp.status_code == 200
    assert resp.json()["folder_id"] == folder["id"]
    assert resp.json()["folder_name"] == "K500"
    assert SessionLocal().get(Document, doc_id).folder_id == folder["id"]
    # Back to root.
    resp = client.post(
        f"/api/documents/{doc_id}/move", json={"folder_id": None}
    )
    assert resp.status_code == 200
    assert resp.json()["folder_id"] is None
    assert SessionLocal().get(Document, doc_id).folder_id is None
    # Unknown folder / document.
    assert client.post(
        f"/api/documents/{doc_id}/move", json={"folder_id": 99999}
    ).status_code == 400
    assert client.post(
        "/api/documents/99999/move", json={"folder_id": folder["id"]}
    ).status_code == 404


def test_bulk_move(client, uploads_dir):
    folder = _make_folder(client, "K500").json()
    # Distinct content per file: identical bytes would trip the
    # duplicate-SHA-256 guard and the 2nd/3rd upload would be refused.
    ids = [
        _upload(
            client, _webp_bytes(color=c), filename=f"f{i}.webp"
        ).json()["id"]
        for i, c in enumerate(["red", "blue", "green"])
    ]
    resp = client.post(
        "/api/documents/move",
        json={"doc_ids": ids[:2] + [99999], "folder_id": folder["id"]},
    )
    assert resp.status_code == 200
    assert resp.json() == {"moved": 2}
    db = SessionLocal()
    assert db.get(Document, ids[0]).folder_id == folder["id"]
    assert db.get(Document, ids[1]).folder_id == folder["id"]
    assert db.get(Document, ids[2]).folder_id is None
    db.close()
    # Unknown target folder aborts the whole move.
    resp = client.post(
        "/api/documents/move", json={"doc_ids": ids, "folder_id": 99999}
    )
    assert resp.status_code == 400
    assert SessionLocal().get(Document, ids[2]).folder_id is None
    # Bulk move back to root.
    resp = client.post(
        "/api/documents/move", json={"doc_ids": ids, "folder_id": None}
    )
    assert resp.json() == {"moved": 3}


def test_upload_into_folder(client, uploads_dir):
    folder = _make_folder(client, "K500").json()
    resp = _upload(client, _webp_bytes(), folder_id=folder["id"])
    assert resp.status_code == 201
    assert resp.json()["folder_id"] == folder["id"]
    assert resp.json()["folder_name"] == "K500"
    assert _upload(client, _webp_bytes(), folder_id=99999).status_code == 400


# ---- Folder filter ----


def test_folder_filter(client, uploads_dir):
    db = SessionLocal()
    folder_a = DocumentFolder(name="K500")
    folder_b = DocumentFolder(name="K400")
    db.add_all([folder_a, folder_b])
    db.commit()
    db.refresh(folder_a)
    db.refresh(folder_b)
    # Capture plain ints now: the commits inside _seed_doc expire the
    # ORM objects, and after db.close() they are detached.
    a_id, b_id = folder_a.id, folder_b.id
    _seed_doc(db, name="in-a.webp", filename="20261125085953_in-a.webp",
              path="products/20261125085953_in-a.webp",
              folder_id=a_id)
    _seed_doc(db, name="in-b.webp", filename="20261125085953_in-b.webp",
              path="products/20261125085953_in-b.webp",
              folder_id=b_id)
    _seed_doc(db, name="at-root.webp",
              filename="20261125085953_at-root.webp",
              path="products/20261125085953_at-root.webp",
              folder_id=None)
    db.close()
    page_a = client.get("/documents", params={"folder": str(a_id)})
    assert "in-a.webp" in page_a.text
    assert "in-b.webp" not in page_a.text
    assert "at-root.webp" not in page_a.text
    page_root = client.get("/documents", params={"folder": "root"})
    assert "at-root.webp" in page_root.text
    assert "in-a.webp" not in page_root.text
    api = client.get("/api/documents", params={"folder": str(b_id)})
    assert [d["name"] for d in api.json()["documents"]] == ["in-b.webp"]
    assert client.get("/api/documents", params={"folder": "nope"}).json()[
        "total"
    ] == 0


# ---- Hosted URL ----


def test_hosted_url_from_stored_path(client, uploads_dir, monkeypatch):
    monkeypatch.setattr(settings, "uploads_base_url", "https://crm.gnker.com")
    db = SessionLocal()
    # The display name was changed after upload; the hosted URL must
    # still use the stored filename, never the display name.
    doc = _seed_doc(
        db, name="renamed-by-user.webp",
        filename="20261125085953_k500-black-cutout.webp",
        path="products/20261125085953_k500-black-cutout.webp",
    )
    db.close()
    expected = (
        "https://crm.gnker.com/uploads/products/"
        "20261125085953_k500-black-cutout.webp"
    )
    api = client.get("/api/documents").json()["documents"]
    assert len(api) == 1
    assert api[0]["hosted_url"] == expected
    assert "renamed-by-user.webp" not in api[0]["hosted_url"]
    page = client.get("/documents")
    assert expected in page.text
    assert "复制链接" in page.text
    detail = client.get(f"/documents/{doc.id}")
    assert detail.status_code == 200
    assert expected in detail.text
    assert "复制链接" in detail.text
    assert "renamed-by-user.webp" in detail.text


def test_hosted_url_without_base_url_is_relative(client, uploads_dir):
    db = SessionLocal()
    doc = _seed_doc(db)
    db.close()
    assert client.get("/api/documents").json()["documents"][0][
        "hosted_url"
    ] == "/uploads/products/20261125085953_k400-test.webp"
    assert client.get(f"/documents/{doc.id}").status_code == 200
    assert client.get("/documents/99999").status_code == 404


def test_folder_tree_counts_and_options(client):
    db = SessionLocal()
    parent = DocumentFolder(name="K500")
    db.add(parent)
    db.commit()
    db.refresh(parent)
    child = DocumentFolder(name="细节图", parent_id=parent.id)
    db.add(child)
    db.commit()
    db.refresh(child)
    parent_id, child_id = parent.id, child.id
    _seed_doc(db, folder_id=parent_id)
    _seed_doc(db, name="root.webp",
              filename="20261125085953_root.webp",
              path="products/20261125085953_root.webp", folder_id=None)
    db.close()
    tree = library_service.folder_tree(SessionLocal())
    assert tree["root_count"] == 1
    assert len(tree["tree"]) == 1
    node = tree["tree"][0]
    assert node["folder"].name == "K500" and node["count"] == 1
    assert node["children"][0]["folder"].name == "细节图"
    options = library_service.folder_options(SessionLocal())
    assert options[0] == (parent_id, "K500")
    assert options[1][0] == child_id
    assert options[1][1].startswith("　└ ")


# ---- Migration: auto-file by note, idempotent ----


def _load_migration():
    spec = importlib.util.spec_from_file_location(
        "docs_library_folders", MIGRATION
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_auto_files_by_note(tmp_path, monkeypatch):
    """Upgrade from 717014edd7a1 with seeded rows: one folder per
    distinct note, documents assigned by note, empty note stays root;
    a downgrade/upgrade round trip re-creates the same folders."""
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect, text

    db_url = f"sqlite:///{tmp_path}/folders-mig.sqlite3"
    monkeypatch.setenv("DATABASE_URL", db_url)
    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    assert ScriptDirectory.from_config(cfg).get_heads() == ["c9d8e7f6a501"]  # messenger channel migration
    command.upgrade(cfg, "717014edd7a1")
    engine = create_engine(db_url)
    with engine.begin() as conn:
        for i, (name, note) in enumerate([
            ("a.webp", "K500"),
            ("b.webp", "K500"),
            ("c.webp", "K400"),
            ("d.webp", ""),
        ]):
            conn.execute(
                text(
                    "INSERT INTO documents (category, name, filename, path,"
                    " note, size_bytes, uploaded_at) VALUES "
                    "('products', :name, :name, :path, :note, 100,"
                    " '2026-11-25 08:59:52')"
                ),
                {"name": name, "path": f"products/{name}", "note": note},
            )
    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        folders = {
            row[1]: row[0]
            for row in conn.execute(
                text("SELECT id, name FROM document_folders")
            ).fetchall()
        }
        assert set(folders) == {"K500", "K400"}
        rows = {
            row[0]: row[1]
            for row in conn.execute(
                text("SELECT name, folder_id FROM documents")
            ).fetchall()
        }
        assert rows["a.webp"] == folders["K500"]
        assert rows["b.webp"] == folders["K500"]
        assert rows["c.webp"] == folders["K400"]
        assert rows["d.webp"] is None
    # Downgrade drops the folders; upgrading again re-creates them.
    command.downgrade(cfg, "717014edd7a1")
    assert "document_folders" not in inspect(engine).get_table_names()
    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT COUNT(*) FROM document_folders")
        ).scalar() == 2


def test_assign_note_folders_is_idempotent(tmp_path, monkeypatch):
    """Calling the data migration twice creates nothing twice."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text

    module = _load_migration()
    db_url = f"sqlite:///{tmp_path}/folders-idem.sqlite3"
    monkeypatch.setenv("DATABASE_URL", db_url)
    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    command.upgrade(cfg, "head")
    engine = create_engine(db_url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO documents (category, name, filename, path,"
                " note, size_bytes, uploaded_at) VALUES "
                "('products', 'x.webp', 'x.webp', 'products/x.webp',"
                " 'K500', 100, '2026-11-25 08:59:52')"
            )
        )
    with engine.begin() as conn:
        module.assign_note_folders(conn)
        module.assign_note_folders(conn)
        assert conn.execute(
            text("SELECT COUNT(*) FROM document_folders")
        ).scalar() == 1
        assert conn.execute(
            text("SELECT folder_id FROM documents WHERE name = 'x.webp'")
        ).scalar() is not None
