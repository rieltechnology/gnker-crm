"""Mobile drawer stuck-open regression (owner screenshot 2026-12-28).

The Ydisks bottom-fill rule `.sidebar{display:flex;height:100dvh}`
was unscoped and appended after the mobile `display:none`, so on
phones the drawer was always open over the content and tapping a
module never closed it. The fix is a final CSS block (drawer
translated out + invisible + unclickable by default, slides in only
under body.nav-open, scrim for tap-to-close) plus base.html JS:
closed on load/pageshow, closes on nav link, tabbar switch, scrim,
close button, Esc, and resize past the mobile breakpoint.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "app" / "static" / "css" / "style.css").read_text(encoding="utf-8")
BASE = (ROOT / "app" / "templates" / "base.html").read_text(encoding="utf-8")


def _fix_section() -> str:
    marker = "手机抽屉遮挡修复"
    assert marker in CSS
    return CSS[CSS.index(marker):]


def test_drawer_fix_is_last_sidebar_word():
    # Nothing after the fix may re-show the sidebar unconditionally.
    section = _fix_section()
    assert ".sidebar { display:flex" not in section.replace(" ", "")
    assert "transform: translateX(-105%)" in section
    assert "visibility: hidden" in section
    assert "pointer-events: none" in section


def test_drawer_opens_only_with_nav_open_and_scrim():
    section = _fix_section()
    assert "body.nav-open .sidebar" in section
    assert "visibility: visible" in section
    assert ".nav-scrim" in section
    assert "body.nav-open .nav-scrim" in section
    assert "body.nav-open { overflow: hidden; }" in section
    # Tabbar stays tappable above the scrim so switching closes.
    assert ".tabbar { z-index: 70; }" in section


def test_base_has_scrim_and_close_button():
    assert 'id="nav-scrim"' in BASE
    assert 'id="nav-close"' in BASE


def test_js_closes_drawer_on_every_exit_path():
    assert "function closeNav()" in BASE
    assert 'window.addEventListener("pageshow", closeNav)' in BASE
    assert 'scrim.addEventListener("click", closeNav)' in BASE
    assert 'closeBtn.addEventListener("click", closeNav)' in BASE
    assert '".sidebar a[href], .tabbar a[href]"' in BASE
    assert 'e.key === "Escape"' in BASE
    assert "window.innerWidth > 900" in BASE
    assert "aria-expanded" in BASE


def test_today_page_renders_scrim(client):
    r = client.get("/today")
    assert r.status_code == 200
    assert 'id="nav-scrim"' in r.text
    assert 'id="nav-close"' in r.text
    assert "nav-open" not in r.text.split("<body", 1)[1].split(">", 1)[0]
