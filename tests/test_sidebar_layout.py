"""Sidebar blank-gap regression (owner bug 2026-12-22).

Desktop mail console scrolled past the shell leaving light blank
below the dark sidebar: console panes overflowed the fixed-height
grid (body 3326px vs shell 900px at 1280x900). Fix constrains panes
to console height with internal scroll and hardens the sidebar
(sticky + 100dvh + align-self flex-start). Mobile drawer/tabbar
rules must stay intact. Screenshot-verified locally:
console-shots/mail-sidebar-scroll-1280.png (body height back to
exactly the viewport, sidebar fills it top to bottom).
"""

from pathlib import Path

CSS = (
    Path(__file__).resolve().parent.parent
    / "app" / "static" / "css" / "style.css"
).read_text(encoding="utf-8")


def _fix_section() -> str:
    marker = "Sidebar blank-gap fix"
    assert marker in CSS
    return CSS[CSS.index(marker):]


def test_sidebar_sticky_full_viewport_desktop():
    section = _fix_section()
    assert "@media (min-width: 901px)" in section
    assert "position: sticky" in section
    assert "height: 100dvh" in section
    assert "align-self: flex-start" in section
    assert "overflow-y: auto" in section  # nav scrolls internally


def test_console_panes_constrained_to_console_height():
    section = _fix_section()
    assert "@media (min-width: 1101px)" in section
    assert ".console > .console-list" in section
    assert "height: 100%" in section
    assert "min-height: 0" in section


def test_mobile_drawer_and_tabbar_unchanged():
    # Drawer: hidden sidebar, fixed slide-over when nav-open.
    assert "body.nav-open .sidebar { display: flex; }" in CSS
    assert "position: fixed; left: 0; top: 0; bottom: 0" in CSS
    # Bottom tab bar rules still present in the mobile polish block.
    assert ".tabbar" in CSS
