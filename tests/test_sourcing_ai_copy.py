"""AI listing-copy generation for sourcing items (Agnes).

Generation writes drafts only — nothing is auto-approved, and a
re-generation never overwrites an approved copy (the new version waits
in the draft_* fields). Only approved copies feed an export file;
anything else falls back to the generic item fields and is listed as
such. OZON name_ru is never generated. Agnes is mocked at the service
boundary (no network in tests).
"""

import io
import json

import pytest
from openpyxl import load_workbook

from app.config import settings
from app.database import SessionLocal
from app.models import SourcingItem, SourcingPlatformCopy
from app.models.sourcing import SourcingStatus
from app.routers.platform_export import _missing_and_copy_note
from app.services import ai_chain, sourcing_ai
from app.services import platform_export as export_service

AMAZON_REPLY = json.dumps(
    {
        "title": "Test Widget Pro - Sturdy Wireless Gadget for Home and Office",
        "description": "A sturdy test widget with many fine features, built for daily use.",
        "bullets": ["Sturdy build", "Lightweight", "Easy to use", "Fits any desk"],
        "attributes": {},
    },
    ensure_ascii=False,
)


def make_item(db, sku="AI-001", source_platform="Walmart", **overrides):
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


def make_copy(db, item_id, platform, status="draft", **overrides):
    row = SourcingPlatformCopy(
        sourcing_item_id=item_id,
        platform=platform,
        title="Draft Amazon Title",
        bullets=["Draft bullet 1", "Draft bullet 2"],
        description="Draft description.",
        attributes={},
        status=status,
        model="agnes-3.0-flash",
    )
    for key, value in overrides.items():
        setattr(row, key, value)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def make_price(db, item_id, platform, price=24.99, currency="USD", **overrides):
    from app.models import SourcingPlatformPrice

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


def _xlsx_rows(data: bytes):
    wb = load_workbook(io.BytesIO(data))
    sheet = wb[wb.sheetnames[0]]
    headers = [c.value for c in sheet[1]]
    rows = []
    for values in sheet.iter_rows(min_row=2, values_only=True):
        rows.append(dict(zip(headers, values)))
    return headers, rows


def _xlsx_all_text(data: bytes) -> str:
    wb = load_workbook(io.BytesIO(data))
    parts = []
    for sheet in wb.worksheets:
        for row in sheet.iter_rows(values_only=True):
            for value in row:
                if value:
                    parts.append(str(value))
    return "\n".join(parts)


def _get_copy(db, item_id, platform):
    return (
        db.query(SourcingPlatformCopy)
        .filter(
            SourcingPlatformCopy.sourcing_item_id == item_id,
            SourcingPlatformCopy.platform == platform,
        )
        .first()
    )


@pytest.fixture()
def fake_ai(monkeypatch):
    """The AI chain returns the canned Amazon reply for every call
    (as if served by the Agnes leg)."""

    def _complete(messages, max_tokens=800, temperature=0.7, db=None):
        return AMAZON_REPLY, "agnes", "agnes-3.0-flash"

    monkeypatch.setattr(settings, "agnes_api_key", "test-key")
    monkeypatch.setattr(sourcing_ai.ai_chain, "complete_with_provider", _complete)
    return _complete


def test_generate_stores_draft_not_approved(client, fake_ai):
    db = SessionLocal()
    item = make_item(db, source_platform="Walmart")
    db.close()
    resp = client.post(
        f"/sourcing/{item.id}/ai-copy/generate",
        data={"platforms": "Amazon"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith(f"/sourcing/{item.id}?ok=")
    db = SessionLocal()
    row = _get_copy(db, item.id, "Amazon")
    assert row is not None
    assert row.status == "draft"
    assert row.title == "Test Widget Pro - Sturdy Wireless Gadget for Home and Office"
    assert row.bullets == ["Sturdy build", "Lightweight", "Easy to use", "Fits any desk"]
    assert row.description.startswith("A sturdy test widget")
    db.close()


def test_generate_requires_ai_configured(client, monkeypatch):
    """No AI provider configured -> the generate endpoint refuses
    with an error, and no copy row is created."""
    monkeypatch.setattr(settings, "agnes_api_key", "")
    db = SessionLocal()
    item = make_item(db, source_platform="Walmart")
    db.close()
    resp = client.post(
        f"/sourcing/{item.id}/ai-copy/generate",
        data={"platforms": "Amazon"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]
    db = SessionLocal()
    assert _get_copy(db, item.id, "Amazon") is None
    db.close()


def test_generate_skips_source_platform(client, fake_ai):
    """The iron rule applies to copy too: the source platform is never
    a generation target."""
    db = SessionLocal()
    item = make_item(db, source_platform="Amazon")
    db.close()
    resp = client.post(
        f"/sourcing/{item.id}/ai-copy/generate",
        data={"platforms": "Amazon"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]
    db = SessionLocal()
    assert _get_copy(db, item.id, "Amazon") is None
    db.close()


def test_approved_copy_used_in_export():
    """An approved copy replaces the generic fields in the file, and
    no fallback warning is raised for the columns it covers."""
    db = SessionLocal()
    item = make_item(db, source_platform="Walmart")
    make_price(db, item.id, "Amazon")
    make_copy(
        db,
        item.id,
        "Amazon",
        status="approved",
        title="Approved Amazon Title",
        description="Approved Amazon description.",
        bullets=["Approved bullet 1", "Approved bullet 2"],
    )
    filename, media_type, data, blocked, errors, warnings = (
        export_service.build_export_file(db, [item], "Amazon", "", {})
    )
    assert errors == []
    assert data is not None
    text = data.decode("utf-8")
    lines = [line.split("\t") for line in text.splitlines()]
    headers = lines[0]
    values = lines[2]
    row = dict(zip(headers, values))
    assert row["item_name"] == "Approved Amazon Title"
    assert row["product_description"] == "Approved Amazon description."
    assert row["bullet_point1"] == "Approved bullet 1"
    assert row["bullet_point2"] == "Approved bullet 2"
    # The copy only had 2 bullets, so bullet 3-5 fell back to the
    # generic fields and are listed by column — the covered columns
    # are NOT listed.
    fallback = [w for w in warnings if "用了通用文案" in w]
    assert len(fallback) == 1
    assert "bullet_point3" in fallback[0]
    assert "bullet_point4" in fallback[0]
    assert "bullet_point5" in fallback[0]
    assert "item_name" not in fallback[0]
    assert "product_description" not in fallback[0]
    assert "bullet_point1" not in fallback[0]
    assert "bullet_point2" not in fallback[0]
    db.close()


def test_unapproved_copy_falls_back_with_warning():
    """A draft (or no copy at all) never feeds the file: the generic
    fields are used and the fallback is listed by column."""
    db = SessionLocal()
    item = make_item(db, source_platform="Walmart")
    make_price(db, item.id, "Amazon")
    make_copy(
        db,
        item.id,
        "Amazon",
        status="draft",
        title="Draft Amazon Title",
    )
    filename, media_type, data, blocked, errors, warnings = (
        export_service.build_export_file(db, [item], "Amazon", "", {})
    )
    assert errors == []
    text = data.decode("utf-8")
    lines = [line.split("\t") for line in text.splitlines()]
    row = dict(zip(lines[0], lines[2]))
    assert row["item_name"] == "Test Widget Pro"
    assert row["product_description"] == "A sturdy test widget with many fine features."
    fallback = [w for w in warnings if "用了通用文案" in w]
    assert len(fallback) == 1
    assert "item_name" in fallback[0]
    assert "product_description" in fallback[0]
    assert "bullet_point1" in fallback[0]
    db.close()


def test_missing_fields_uses_approved_copy():
    """The prepare page's missing-field check counts an approved copy
    the same way the file does (Amazon product_description is
    required)."""
    db = SessionLocal()
    item = make_item(db, source_platform="Walmart", description="")
    template = export_service.load_template("Amazon")
    missing, _note = _missing_and_copy_note(template, item, None, "", {})
    assert "product_description" in missing
    make_copy(
        db,
        item.id,
        "Amazon",
        status="approved",
        description="Approved Amazon description.",
        bullets=["B1", "B2", "B3", "B4", "B5"],
    )
    copy_row = export_service.get_copy_row(db, item.id, "Amazon")
    missing, note = _missing_and_copy_note(
        template, item, None, "", {}, copy_row=copy_row, platform="Amazon"
    )
    assert "product_description" not in missing
    assert note == "AI 文案：已批准，用平台文案导出"
    db.close()


def test_regenerate_does_not_overwrite_approved(monkeypatch):
    """Re-generating beside an approved copy writes the draft_* fields
    only; approval is the one moment the approved copy changes."""
    db = SessionLocal()
    item = make_item(db, source_platform="Walmart")
    make_price(db, item.id, "Amazon")
    row = make_copy(
        db,
        item.id,
        "Amazon",
        status="approved",
        title="Approved Amazon Title",
        description="Approved description.",
    )
    monkeypatch.setattr(settings, "agnes_api_key", "test-key")
    monkeypatch.setattr(
        sourcing_ai.ai_chain,
        "complete_with_provider",
        lambda messages, max_tokens=800, temperature=0.7, db=None: (
            json.dumps(
                {
                    "title": "New AI Title",
                    "description": "New AI description.",
                    "bullets": ["New bullet"],
                    "attributes": {},
                }
            ),
            "agnes",
            "agnes-3.0-flash",
        ),
    )
    rows, errors = sourcing_ai.generate_copies(db, item, ["Amazon"])
    assert errors == {}
    assert len(rows) == 1
    db.refresh(row)
    assert row.status == "approved"
    assert row.title == "Approved Amazon Title"
    assert row.description == "Approved description."
    assert row.draft_title == "New AI Title"
    assert row.draft_description == "New AI description."
    assert row.has_pending_draft
    # The file still uses the approved copy, not the pending draft.
    filename, media_type, data, blocked, errs, warnings = (
        export_service.build_export_file(db, [item], "Amazon", "", {})
    )
    assert errs == []
    row_data = dict(
        zip(
            data.decode("utf-8").splitlines()[0].split("\t"),
            data.decode("utf-8").splitlines()[2].split("\t"),
        )
    )
    assert row_data["item_name"] == "Approved Amazon Title"
    # Approve the pending draft: now it replaces the approved copy.
    sourcing_ai.approve_copy(db, row)
    db.refresh(row)
    assert row.title == "New AI Title"
    assert row.draft_title == ""
    assert row.draft_created_at is None
    assert not row.has_pending_draft
    db.close()


def test_discard_draft_keeps_approved_copy():
    db = SessionLocal()
    item = make_item(db, source_platform="Walmart")
    row = make_copy(
        db,
        item.id,
        "Amazon",
        status="approved",
        title="Approved Amazon Title",
        draft_title="New AI Title",
        draft_description="New AI description.",
    )
    from datetime import datetime

    row.draft_created_at = datetime.utcnow()
    db.add(row)
    db.commit()
    assert row.has_pending_draft
    sourcing_ai.discard_draft(db, row)
    db.refresh(row)
    assert row.title == "Approved Amazon Title"
    assert row.draft_title == ""
    assert not row.has_pending_draft
    db.close()


def test_save_draft_edits_approved_becomes_pending_draft():
    """Editing an approved copy never edits it in place — the edits
    become a pending draft beside it."""
    db = SessionLocal()
    item = make_item(db, source_platform="Walmart")
    row = make_copy(
        db, item.id, "Amazon", status="approved", title="Approved Amazon Title"
    )
    sourcing_ai.save_draft_edits(
        db,
        row,
        title="Human-edited title",
        description="Human-edited description.",
        bullets=["Human bullet"],
        attributes={},
    )
    db.refresh(row)
    assert row.title == "Approved Amazon Title"
    assert row.draft_title == "Human-edited title"
    assert row.has_pending_draft
    db.close()


def test_ozon_never_translates_name_ru(monkeypatch):
    """Even when the model returns a name_ru, it is dropped: the
    Russian title stays the human-filled item field, and the export
    uses exactly that."""
    db = SessionLocal()
    item = make_item(db, source_platform="Walmart")
    make_price(db, item.id, "OZON")
    monkeypatch.setattr(settings, "agnes_api_key", "test-key")
    monkeypatch.setattr(
        sourcing_ai.ai_chain,
        "complete_with_provider",
        lambda messages, max_tokens=800, temperature=0.7, db=None: (
            json.dumps(
                {
                    "title": "Test Widget Pro - English OZON Title",
                    "description": "English OZON description.",
                    "bullets": [],
                    "attributes": {},
                    "name_ru": "Машинный перевод виджета",
                },
                ensure_ascii=False,
            ),
            "agnes",
            "agnes-3.0-flash",
        ),
    )
    rows, errors = sourcing_ai.generate_copies(db, item, ["OZON"])
    assert errors == {}
    row = _get_copy(db, item.id, "OZON")
    assert row is not None
    assert "name_ru" not in json.dumps(row.attributes, ensure_ascii=False)
    assert row.title == "Test Widget Pro - English OZON Title"
    # The item's human-filled Russian title is untouched.
    db.refresh(item)
    assert item.name_ru == "Тестовый виджет Про"
    # Approve and export: name_ru in the file is the human value, and
    # the English title comes from the approved copy (OZON is xlsx).
    sourcing_ai.approve_copy(db, row)
    filename, media_type, data, blocked, errs, warnings = (
        export_service.build_export_file(db, [item], "OZON", "", {})
    )
    assert errs == [], errs
    assert data is not None
    assert filename.endswith(".xlsx")
    headers, rows = _xlsx_rows(data)
    assert len(rows) == 1
    ozon_row = rows[0]
    assert ozon_row["name_ru"] == "Тестовый виджет Про"
    assert ozon_row["name_en"] == "Test Widget Pro - English OZON Title"
    assert "Машинный перевод" not in _xlsx_all_text(data)
    db.close()


def test_prompt_rules():
    """Prompts forbid inventing facts and use only the item's real
    data; OZON's prompt explicitly bans a Russian title."""
    db = SessionLocal()
    item = make_item(db, source_platform="Walmart")
    messages = sourcing_ai.build_copy_messages(item, "Amazon")
    system = messages[0]["content"]
    user = messages[1]["content"]
    assert "ONLY the facts" in system
    assert "Do not invent" in system
    assert "TestBrand" in user
    assert "123456789012" in user
    assert "200" in user  # Amazon title limit
    ozon = sourcing_ai.build_copy_messages(item, "OZON")
    assert "Do NOT write a Russian title" in ozon[1]["content"]
    db.close()
    # Nothing to work with -> a clear error, not a hallucinated draft.
    db = SessionLocal()
    empty = make_item(db, sku="AI-EMPTY", title="", description="")
    with pytest.raises(ai_chain.AIChainError):
        sourcing_ai.build_copy_messages(empty, "Amazon")
    db.close()


def test_parse_truncates_long_title_and_drops_name_ru():
    long_title = "W" * 300
    parsed = sourcing_ai.parse_copy_response(
        json.dumps(
            {
                "title": long_title,
                "description": "Desc.",
                "bullets": ["one", "two"],
                "attributes": {"tags": "a, b"},
                "name_ru": "Не переводить",
            }
        ),
        "Amazon",
    )
    assert len(parsed["title"]) == 200  # Amazon limit
    assert "name_ru" not in parsed
    assert "name_ru" not in parsed["attributes"]
    with pytest.raises(ai_chain.AIChainError):
        sourcing_ai.parse_copy_response("not json at all", "Amazon")


def test_approve_save_discard_endpoints(client):
    db = SessionLocal()
    item = make_item(db, source_platform="Walmart")
    item_id = item.id  # capture before later commits expire the instance
    row = make_copy(db, item.id, "Amazon", status="draft", title="Draft Title")
    db.close()
    # Save edits on a draft: edited in place.
    resp = client.post(
        f"/sourcing/{item_id}/ai-copy/Amazon/save",
        data={
            "title": "Edited draft title",
            "description": "Edited description.",
            "bullet_1": "Edited bullet",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    db = SessionLocal()
    row = _get_copy(db, item_id, "Amazon")
    assert row.title == "Edited draft title"
    assert row.bullets == ["Edited bullet"]
    db.close()
    # Approve.
    resp = client.post(
        f"/sourcing/{item_id}/ai-copy/Amazon/approve", follow_redirects=False
    )
    assert resp.status_code == 303
    db = SessionLocal()
    row = _get_copy(db, item_id, "Amazon")
    assert row.status == "approved"
    db.close()
    # Discard with no pending draft -> error, approved copy intact.
    resp = client.post(
        f"/sourcing/{item_id}/ai-copy/Amazon/discard-draft", follow_redirects=False
    )
    assert resp.status_code == 303
    assert "error=" in resp.headers["location"]
    db = SessionLocal()
    row = _get_copy(db, item_id, "Amazon")
    assert row.title == "Edited draft title"
    db.close()


def test_delete_removes_copy_rows(client):
    db = SessionLocal()
    item = make_item(db, source_platform="Walmart")
    item_id = item.id  # capture before later commits expire the instance
    make_copy(db, item.id, "Amazon", status="approved")
    db.close()
    resp = client.post(f"/sourcing/{item_id}/delete", follow_redirects=False)
    assert resp.status_code == 303
    db = SessionLocal()
    assert _get_copy(db, item_id, "Amazon") is None
    assert db.get(SourcingItem, item_id) is None
    db.close()


def test_detail_and_list_pages_show_ai_copy(client):
    db = SessionLocal()
    item = make_item(db, source_platform="Walmart")
    item_id = item.id  # capture before later commits expire the instance
    make_copy(db, item.id, "Amazon", status="approved", title="Approved Title")
    make_copy(db, item.id, "Etsy", status="draft", title="Draft Etsy Title")
    db.close()
    detail = client.get(f"/sourcing/{item_id}")
    assert detail.status_code == 200
    assert "AI 上架文案" in detail.text
    assert "Approved Title" in detail.text
    assert "Draft Etsy Title" in detail.text
    edit = client.get(f"/sourcing/{item_id}/edit")
    assert edit.status_code == 200
    assert "AI 上架文案" in edit.text
    listing = client.get("/sourcing")
    assert listing.status_code == 200
    assert "已批准：Amazon" in listing.text
    assert "草稿：Etsy" in listing.text


def test_migration_creates_sourcing_platform_copies(tmp_path, monkeypatch):
    """The sourcing-platform-copies table: upgrade to head (now
    d2f7a91c4b03), single head, and a downgrade/upgrade round trip
    on a throwaway SQLite file."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect

    db_url = f"sqlite:///{tmp_path}/ai-copy-mig.sqlite3"
    monkeypatch.setenv("DATABASE_URL", db_url)
    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    assert ScriptDirectory.from_config(cfg).get_heads() == ["c9d8e7f6a501"]  # messenger channel migration
    command.upgrade(cfg, "head")
    inspector = inspect(create_engine(db_url))
    assert "sourcing_platform_copies" in inspector.get_table_names()
    command.downgrade(cfg, "4990e51b1e11")
    assert "sourcing_platform_copies" not in inspect(
        create_engine(db_url)
    ).get_table_names()
    command.upgrade(cfg, "head")
    assert "sourcing_platform_copies" in inspect(
        create_engine(db_url)
    ).get_table_names()
