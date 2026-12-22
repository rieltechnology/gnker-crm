"""Sidebar stays put: sticky layout + scroll-position memory.

Regression guard for the "nav jumps back to top" complaint: the
sidebar must be sticky with its own scroll area, and every page
must ship the script that restores the nav scroll position and
keeps the active module in view.
"""

from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


def test_sidebar_is_sticky_with_own_scroll():
    css = (STATIC / "css" / "style.css").read_text(encoding="utf-8")
    sidebar = css.split(".sidebar {", 1)[1].split("}", 1)[0]
    assert "position: sticky" in sidebar
    assert "height: 100vh" in sidebar
    nav = css.split(".nav {", 1)[1].split("}", 1)[0]
    assert "overflow-y: auto" in nav
    topbar = css.split(".topbar {", 1)[1].split("}", 1)[0]
    assert "position: sticky" in topbar
    # Phone/app: header must NOT be fixed (owner 2026-12-22 — pages
    # showed too little); the mobile block overrides to static.
    mobile = css.split("@media (max-width: 900px)", 1)[1]
    assert ".topbar { position: static" in mobile


def test_pages_ship_nav_scroll_memory(client):
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    assert "crm-nav-scroll" in resp.text
    assert "scrollIntoView" in resp.text
