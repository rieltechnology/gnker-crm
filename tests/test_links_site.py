"""External link platforms split by site (CSOMALL vs GNKER).

Twenty kept the site as a structured enum (suoShuZhanDian); the
gnker-crm migration folded it into the notes text, so the /links
page could not tell the two sites apart. These tests cover the
structured `site` column, the site filter on the page + API, and
the site field on the create/edit forms.
"""

import re

from app.models.external_link import ExternalLinkPlatform, LinkSite


def _create(client, name, site=None, status="排队中"):
    payload = {"name": name, "url": f"https://example.com/{name}",
               "status": status, "value": "中"}
    if site is not None:
        payload["site"] = site
    resp = client.post("/api/links", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _site_stat(page_text, label):
    m = re.search(
        r'class="cand-stat-num">(\d+)</span>\s*<span class="cand-stat-label">'
        + re.escape(label) + r"</span>",
        page_text,
    )
    assert m, label
    return int(m.group(1))


def test_link_site_enum_values_and_default():
    assert LinkSite.CSOMALL.value == "csomall.com"
    assert LinkSite.GNKER.value == "gnker.com"
    # The column default is an insert default: it applies on flush,
    # like the existing status/value defaults.
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        row = ExternalLinkPlatform(name="X")
        db.add(row)
        db.flush()
        assert row.site == LinkSite.CSOMALL
    finally:
        db.rollback()
        db.close()


def test_create_without_site_defaults_to_csomall(client):
    platform = _create(client, "Dir A")
    assert platform["site"] == "csomall.com"


def test_create_with_gnker_site_and_filter_by_site(client):
    gnker = _create(client, "GNKER Dir", site="gnker.com")
    assert gnker["site"] == "gnker.com"
    _create(client, "CSOMALL Dir", site="csomall.com")

    only_gnker = client.get("/api/links?site=gnker.com")
    assert only_gnker.status_code == 200
    assert [p["id"] for p in only_gnker.json()] == [gnker["id"]]

    only_csomall = client.get("/api/links?site=csomall.com")
    assert all(p["id"] != gnker["id"] for p in only_csomall.json())
    assert any(p["name"] == "CSOMALL Dir" for p in only_csomall.json())

    # An unknown site value is ignored, not an error: everything lists.
    all_rows = client.get("/api/links?site=bogus")
    assert all_rows.status_code == 200
    assert len(all_rows.json()) == 2


def test_update_site_via_api(client):
    platform = _create(client, "Dir B")
    updated = client.put(
        f"/api/links/{platform['id']}", json={"site": "gnker.com"}
    )
    assert updated.status_code == 200
    assert updated.json()["site"] == "gnker.com"

    # An invalid site on update leaves the stored site untouched.
    kept = client.put(
        f"/api/links/{platform['id']}", json={"site": "bogus"}
    )
    assert kept.status_code == 200
    assert kept.json()["site"] == "gnker.com"


def test_links_page_site_counts_chips_and_filter(client):
    _create(client, "Live CSOMALL", site="csomall.com", status="已上线")
    _create(client, "Queued GNKER", site="gnker.com", status="排队中")

    page = client.get("/links")
    assert page.status_code == 200
    # Default view (no site filter) shows both sites, unchanged.
    assert "Live CSOMALL" in page.text
    assert "Queued GNKER" in page.text
    # Site stat cards show global per-site counts.
    assert _site_stat(page.text, "CSOMALL · csomall.com") == 1
    assert _site_stat(page.text, "GNKER · gnker.com") == 1
    # Every card carries its site chip.
    assert "站点：csomall.com" in page.text
    assert "站点：gnker.com" in page.text

    filtered = client.get("/links?site=gnker.com")
    assert filtered.status_code == 200
    assert "Queued GNKER" in filtered.text
    assert "Live CSOMALL" not in filtered.text
    # The site counts stay global when filtered, like the status counts.
    assert _site_stat(filtered.text, "CSOMALL · csomall.com") == 1
    assert _site_stat(filtered.text, "GNKER · gnker.com") == 1


def test_create_and_edit_site_via_html_form(client):
    resp = client.post(
        "/links/new",
        data={"name": "Form GNKER", "url": "https://example.com/g",
              "status": "排队中", "value": "中", "site": "gnker.com",
              "notes": ""},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    listed = client.get("/api/links?site=gnker.com").json()
    assert [p["name"] for p in listed] == ["Form GNKER"]
    platform_id = listed[0]["id"]

    # The edit form shows the stored site selected.
    form = client.get(f"/links/{platform_id}/edit")
    assert form.status_code == 200
    assert 'value="gnker.com" selected' in form.text

    moved = client.post(
        f"/links/{platform_id}/edit",
        data={"name": "Form GNKER", "url": "https://example.com/g",
              "status": "排队中", "value": "中", "site": "csomall.com",
              "notes": ""},
        follow_redirects=False,
    )
    assert moved.status_code == 303, moved.text
    assert client.get("/api/links?site=gnker.com").json() == []
    assert len(client.get("/api/links?site=csomall.com").json()) == 1


# Migration: single head is b8e4f2a6c913, site column round-trip
# ---------------------------------------------------------------------------


def test_migration_links_site_column_round_trip(tmp_path, monkeypatch):
    """The d2f7a91c4b03 migration: upgrade to head, single head, and a
    downgrade/upgrade round trip on a throwaway SQLite file. The data
    step is covered by the same upgrade on a seeded DB in the manual
    verification (48 CSOMALL / 3 GNKER); here the round trip only
    needs the column to appear and disappear cleanly."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect

    db_url = f"sqlite:///{tmp_path}/links-site-mig.sqlite3"
    monkeypatch.setenv("DATABASE_URL", db_url)
    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    assert ScriptDirectory.from_config(cfg).get_heads() == ["c9d8e7f6a501"]  # messenger channel migration
    command.upgrade(cfg, "head")
    cols = {
        c["name"]
        for c in inspect(create_engine(db_url)).get_columns("external_link_platforms")
    }
    assert "site" in cols
    command.downgrade(cfg, "abcd486cbf97")
    cols = {
        c["name"]
        for c in inspect(create_engine(db_url)).get_columns("external_link_platforms")
    }
    assert "site" not in cols
    command.upgrade(cfg, "head")
    cols = {
        c["name"]
        for c in inspect(create_engine(db_url)).get_columns("external_link_platforms")
    }
    assert "site" in cols
