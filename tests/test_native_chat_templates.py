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


def test_template_drawer_items_never_crush():
    # Owner screenshots 2026-12-23: drawer items crushed to title-only
    # strips in WhatsApp/Messenger. Items/groups/head/search flex:none,
    # preview two-line clamp, category tabs scrollbar hidden.
    assert ".tpl-drawer .tpl-item, .tpl-slash-pop .tpl-item" in CSS
    assert "flex: none;\n}" in CSS
    assert "-webkit-line-clamp: 2" in CSS
    assert ".tpl-tabs::-webkit-scrollbar { display: none; }" in CSS
    assert "slice(0, 140)" in JS


def test_chat_heads_have_avatar():
    for ch in ("whatsapp", "messenger", "web_chat"):
        html = (ROOT / f"app/templates/{ch}/_console_chat.html").read_text()
        assert "chat-avatar" in html


def test_webchat_quick_chips_one_strip_and_console_fits():
    # Owner screenshot 2026-12-23: greeting/moq/... chips wrapped over
    # two rows, reply box bottom clipped. Chips = one scrollable strip
    # above the input; console has no min-height floor and the thread
    # (not the composer) shrinks, so 发送 stays fully visible.
    for page in ("_console_chat.html", "detail.html"):
        html = (ROOT / f"app/templates/web_chat/{page}").read_text()
        assert 'class="quick-strip"' in html
        assert "quick-chip webchat-shortcut" in html
        assert "快捷回复（点选插入，可改后再发）：" not in html
    assert ".quick-strip {" in CSS and "overflow-x: auto" in CSS
    assert ".quick-chip {" in CSS and "flex: none" in CSS
    assert ".console { min-height: 0; }" in CSS
    assert ".console-thread, .console-rows { min-height: 0; }" in CSS


def test_list_rows_never_crush_laptop_fit():
    """Owner 2026-12-23: mail list vanished on laptop (24" fine).
    Rows flex:none, rows box floor, compact tools, fluid heights."""
    css = Path("app/static/css/style.css").read_text(encoding="utf-8")
    assert ".console-rows > .console-row { flex: none; }" in css
    assert ".console-rows { flex: 1 1 auto; min-height: 240px;" in css
    assert "@media (min-width: 901px) and (max-height: 820px)" in css
    assert ".sidebar { height: calc(100dvh - 60px); top: 60px; }" in css


def test_composer_pinned_thread_shrinks_laptop():
    """Owner 2026-12-23 22:28: laptop mail reply input/发送/模板
    below screen. Thread is the only flexible child (min-height:0),
    composer flex:none pinned, mail head meta one line on laptop."""
    assert "grid-template-rows: minmax(0, 1fr);" in CSS
    assert ".console-chat > *:not(.console-thread) { flex: none; }" in CSS
    assert "flex: 1 1 0; min-height: 0; overflow-y: auto;" in CSS
    assert ".mail-head-meta br { display: none; }" in CSS
    assert "@media (min-width: 901px) and (max-height: 920px)" in CSS
