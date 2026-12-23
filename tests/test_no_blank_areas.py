"""No-large-blank-areas layout guards (owner 2026-12-23, audit-shots17)."""
from pathlib import Path

CSS = Path("app/static/css/style.css").read_text(encoding="utf-8")
BASE = Path("app/templates/base.html").read_text(encoding="utf-8")


def test_content_uses_full_main_column():
    assert ".page-head, .content { max-width: 1760px; }" in CSS


def test_short_pages_fill_viewport():
    assert ".content:not(:has(.console)) > .card:last-child { flex: 1 0 auto; }" in CSS


def test_board_columns_flex_fill():
    assert ".board-col { flex: 1 1 250px; max-width: none; min-width: 250px; }" in CSS
    assert ".board-col { flex-basis: 218px; min-width: 218px; }" in CSS


def test_form_cards_span_row():
    assert ".form-card { max-width: none; }" in CSS


def test_empty_states_compact():
    assert ".empty, .empty-state { padding: 22px 20px; }" in CSS


def test_sidebar_foot_shortcuts(client):
    html = client.get("/today").text
    for label in ("今日行动中心", "通知中心", "我的任务", "使用手册"):
        assert label in html
    assert "sidebar-foot" in BASE
