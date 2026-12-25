"""Layout guards: forms and tables must not overflow the page.

Regression cover for the quote-form overflow (a long <option> blew
the form grid wider than the card) and the mobile table blowout.
The real proof is the Playwright audit; these pin the CSS rules
that fixed it so they cannot silently regress.
"""

from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "templates"


def _css():
    return (STATIC / "css" / "style.css").read_text(encoding="utf-8")


def test_form_controls_shrink():
    css = _css()
    field = css.split(".field {", 1)[1].split("}", 1)[0]
    assert "min-width: 0" in field
    # Several rules share this selector (base + touch sizing); the
    # base one must carry the shrink rules.
    blocks = [
        part.split("}", 1)[0]
        for part in css.split(".field input, .field select, .field textarea {")[1:]
    ]
    assert any("width: 100%" in b and "min-width: 0" in b for b in blocks)
    grids = [part.split("}", 1)[0] for part in css.split(".form-grid {")[1:]]
    assert any(g.count("minmax(0, 1fr)") == 2 for g in grids)


def test_cards_and_tables_contain_overflow():
    css = _css()
    card = css.split(".card {", 1)[1].split("}", 1)[0]
    assert "min-width: 0" in card
    assert ".table-wrap { overflow-x: auto" in css
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert "table-wrap" in base  # JS wraps tables at runtime


def test_responsive_overrides_come_last():
    css = _css()
    # The mobile single-column form rule must appear after the base
    # two-column rule, or the cascade silently keeps two columns.
    base_at = css.index(".form-grid {")
    mobile_at = css.rindex(".form-grid { grid-template-columns: minmax(0, 1fr); }")
    assert mobile_at > base_at


def test_quote_lines_have_no_fixed_inline_widths():
    form = (TEMPLATES / "quotes" / "form.html").read_text(encoding="utf-8")
    assert 'style="width:90px"' not in form
    assert 'style="width:52px"' not in form
    assert "line-desc-wrap" in form


def test_console_list_buttons_wrap_not_clip():
    # Owner 2026-12-25: WhatsApp button row cut off with hidden
    # scrollbar. The wrap override must be the last word on both
    # selectors so no earlier nowrap rule can clip buttons again.
    css = _css()
    override = ".console-tabs, .console-list-links {\n  flex-wrap: wrap;"
    assert override in css
    assert css.rindex(override) > css.rindex("flex-wrap: nowrap; overflow-x: auto; scrollbar-width: none; }\n  .console-list-links")


def test_console_splitters_draggable():
    # Owner 2026-12-25: panes must pull wider/narrower, remember
    # width, double-click reset, drag-to-min collapses.
    css = _css()
    assert ".console-splitter" in css
    assert "var(--clw, 300px)" in css and "var(--cpw, 290px)" in css
    assert ".console:not(.console--selected)" in css.split("Draggable console splitters")[1]
    js = (STATIC / "js" / "functional.js").read_text(encoding="utf-8")
    assert "console-widths:" in js and "localStorage" in js
    assert "dblclick" in js and "COLLAPSE_BELOW" in js
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert "functional.js?v=2" in base
