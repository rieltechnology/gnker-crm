"""Commercial polish batch 2 guards, incl. console row overlap fix."""
from pathlib import Path

CSS = (Path(__file__).parent.parent / "app/static/css/style.css").read_text()
BASE = (Path(__file__).parent.parent / "app/templates/base.html").read_text()


def test_console_rows_never_shrink_no_overlap():
    assert ".console-row { flex: none; line-height: 1.45; }" in CSS
    assert ".console-thread > * { flex: none; }" in CSS


def test_progress_toast_busy_present():
    assert 'id="page-progress"' in BASE
    assert 'id="toast-wrap"' in BASE
    assert "aria-busy" in BASE and "showToast" in BASE


def test_company_name_default():
    from app.config import settings
    assert "My Company" not in settings.company_name


def test_mobile_touch_and_table_scroll():
    assert "@media (max-width: 900px)" in CSS
    assert ".table-wrap table { min-width: 560px; }" in CSS
