"""Mobile polish pass guards (owner 2026-12-22, ≤900px only).

Desktop must stay pixel-identical: every polish rule lives inside a
max-width media block appended at the end of style.css. These tests
pin the key rules so they cannot silently regress.
"""

from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


def _css():
    return (STATIC / "css" / "style.css").read_text(encoding="utf-8")


def _polish():
    css = _css()
    marker = "Mobile polish pass (all modules"
    assert marker in css
    section = css.split(marker, 1)[1]
    # The three-pane console section (batch A) is appended after the
    # polish pass and legitimately has desktop min-width rules; the
    # polish guard applies to the polish section only.
    return section.split("Three-pane conversation console", 1)[0]


def test_polish_is_mobile_only_and_last():
    css = _css()
    polish = _polish()
    # Polish section comes after the app-shell block and only opens
    # max-width media queries (no desktop rules).
    assert css.index("Mobile polish pass") > css.index("App shell (phones")
    assert "@media (max-width: 900px)" in polish
    assert "@media (min-width" not in polish


def test_no_page_horizontal_scroll_and_tabbar_padding():
    polish = _polish()
    assert "overflow-x: hidden" in polish
    assert "padding-bottom: calc(84px + env(safe-area-inset-bottom))" in polish


def test_inputs_16px_no_ios_zoom():
    polish = _polish()
    block = polish.split(".field input, .field select, .field textarea,", 1)[1]
    assert "font-size: 16px" in block.split("}", 1)[0]


def test_toolbar_wraps_and_kpi_two_columns():
    polish = _polish()
    assert ".toolbar .spacer { display: none; }" in polish
    assert ".toolbar .btn { flex: 1 1 auto" in polish
    assert ".kpi-row { grid-template-columns: repeat(2, minmax(0, 1fr))" in polish
    assert ".kpi-hero { grid-column: 1 / -1; }" in polish


def test_board_snap_scroll_and_pagination_centered():
    polish = _polish()
    assert "scroll-snap-type: x mandatory" in polish
    assert "flex: 0 0 85vw" in polish
    assert ".pagination { justify-content: center; }" in polish
    assert ".pagination-link { min-width: 40px; height: 40px; }" in polish


def test_form_submit_full_width():
    polish = _polish()
    assert ".form-actions .btn { flex: 1 1 100%" in polish
