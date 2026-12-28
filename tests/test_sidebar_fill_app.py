"""Sidebar bottom blank + WhatsApp QR APP layout (owner 2026-12-28).

Sidebar: nav sizes to content (scrolls when long), the 待处理概览
panel flex-fills the middle with evenly spaced rows, shortcuts pin
to the bottom — no blank under the nav at any module/height.
APP: QR entry in the 更多 drawer with unread badge, capsule account
switcher on mobile, active account full-screen native chat.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "app/static/css/style.css").read_text(encoding="utf-8")
BASE = (ROOT / "app/templates/base.html").read_text(encoding="utf-8")
QR = (ROOT / "app/templates/whatsapp_qr/index.html").read_text(encoding="utf-8")
MAIN = (ROOT / "app/main.py").read_text(encoding="utf-8")


def _fill_section() -> str:
    marker = "侧栏底部空白再修"
    assert marker in CSS
    return CSS[CSS.index(marker):]


def test_panel_flex_fills_middle_nav_content_height():
    section = _fill_section()
    assert ".sidebar .nav { flex: 0 1 auto;" in section
    assert "flex: 1 1 0; min-height: 120px;" in section
    assert "justify-content: space-evenly;" in section
    assert ".sidebar-foot { flex: none; }" in section


def test_short_screen_and_mobile_panel_restored():
    section = _fill_section()
    assert "max-height: 920px" in section
    assert "align-content: space-evenly;" in section
    mobile = section[section.index("@media (max-width: 900px)"):]
    assert ".sidebar-panel {" in mobile
    assert "display: grid;" in mobile
    assert "safe-area-inset-bottom" in mobile


def test_drawer_entry_unread_badge():
    assert "whatsapp_qr_unread_total" in BASE
    assert "WhatsApp扫码·小号" in BASE
    assert "request.state.whatsapp_qr_unread_total" in MAIN


def test_app_capsule_switcher_and_fullscreen():
    assert "waqr-capsules" in QR
    assert "waqr-capsule" in QR and "waqr-dot" in QR
    assert "@media (max-width: 820px)" in QR
    assert ".waqr-phone { display:none;" in QR
    assert ".waqr-phone.active { display:flex;" in QR
    assert "100dvh" in QR
    # management + risk fold on mobile, open on desktop
    assert 'class="card waqr-manage" open' in QR
    assert 'class="card waqr-risk" open' in QR
    assert 'removeAttribute("open")' in QR
