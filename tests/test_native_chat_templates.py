"""Mobile native chat + template slash/drawer (owner 2026-12-23)."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "app/static/css/style.css").read_text()
JS = (ROOT / "app/static/js/functional.js").read_text()


def test_native_chat_css():
    assert "body:has(#wa-console.console--selected) .topbar" in CSS
    assert ".chat-plus-btn" in CSS and ".tpl-drawer-sheet" in CSS
    assert ".tpl-drawer-side" in CSS and ".tpl-slash-pop" in CSS
    assert "env(safe-area-inset-bottom)" in CSS


def test_template_slash_and_drawer_js():
    assert "slashPopup" in JS and "openDrawer" in JS
    assert "crm-tpl-freq" in JS  # frequent-first
    assert "{name}" in JS and "setSelectionRange" in JS


def test_chat_heads_have_avatar():
    for ch in ("whatsapp", "messenger", "web_chat"):
        html = (ROOT / f"app/templates/{ch}/_console_chat.html").read_text()
        assert "chat-avatar" in html
