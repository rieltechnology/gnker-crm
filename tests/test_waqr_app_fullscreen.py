"""WhatsApp QR APP fullscreen chat (owner option A, 2026-12-28).

<=820px: page locked to one screen between topbar and bottom tab bar,
capsule account switcher compressed, bubble area flex-fills the rest,
composer pinned above the tab bar with a >=44px auto-growing textarea,
risk/manage collapsed to one compact row. Desktop multi-phone frames
must not regress.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
QR = (ROOT / "app/templates/whatsapp_qr/index.html").read_text(encoding="utf-8")
MOBILE = QR[QR.index("@media (max-width: 820px)"):]
DESKTOP = QR[: QR.index("@media (max-width: 820px)")]


def test_page_locked_one_screen_top_bottom_bars_clear():
    assert "body:has(.waqr-stage) { display:flex; flex-direction:column; height:100dvh; overflow:hidden; }" in MOBILE
    assert ".main:has(.waqr-stage) .page-head { display:none; }" in MOBILE
    # bottom padding clears the fixed tab bar + safe area
    assert "padding:6px 8px calc(58px + env(safe-area-inset-bottom));" in MOBILE
    assert 'class="card waqr-stage"' in QR


def test_bubble_area_fills_remaining_height():
    assert ".waqr-stage { flex:1 1 auto; min-height:0;" in MOBILE
    assert ".waqr-phones { flex:1 1 auto; min-height:0; display:flex; flex-direction:column; }" in MOBILE
    assert ".waqr-phone.active { display:flex; flex:1 1 auto; min-height:0; }" in MOBILE
    assert ".waqr-screen { flex:1 1 auto; min-height:0; max-height:none;" in MOBILE
    assert "overscroll-behavior:contain" in MOBILE
    # old arbitrary fixed deduction is gone
    assert "100dvh - 300px" not in QR


def test_capsules_compressed_and_stage_head_hidden():
    assert ".waqr-stage-head { display:none; }" in MOBILE
    assert "min-height:34px" in MOBILE
    assert "padding:5px 11px" in MOBILE
    assert ".waqr-capsules { flex:none;" in MOBILE


def test_risk_hidden_mobile_manage_compact_collapsed():
    # owner 2026-12-28: risk banner removed on mobile, kept on desktop;
    # risk checkbox in manage form still gates adding/enabling accounts
    assert ".waqr-risk, .waqr-outreach { display:none !important; }" in MOBILE
    assert "display:none !important" not in DESKTOP
    assert ".waqr-manage { flex:none; padding:0 12px;" in MOBILE
    assert "min-height:36px" in MOBILE
    assert "display:flex; flex-direction:row; align-items:center;" in MOBILE
    assert ".waqr-manage[open] { max-height:44dvh; overflow-y:auto;" in MOBILE
    # desktop stays open; mobile JS closes manage by default
    assert 'class="card waqr-manage" open' in QR
    assert 'class="card waqr-risk" open' in QR
    assert 'removeAttribute("open")' in QR
    assert 'name="risk_confirmed"' in QR


def test_composer_large_autogrow_min44():
    assert ".waqr-inputbar textarea { flex:1; min-width:0; min-height:44px; max-height:120px;" in DESKTOP
    assert ".waqr-inputbar textarea { min-height:46px; max-height:120px;" in MOBILE
    assert "font-size:16px" in MOBILE  # no iOS focus zoom
    assert ".waqr-sendbtn { width:46px; height:46px; }" in MOBILE
    # recipient input moved to phone top bar (owner 2026-12-28)
    assert 'class="waqr-tobar"' in QR
    assert ".waqr-tobar input { min-height:40px; font-size:16px; }" in MOBILE
    # auto-grow + scroll-to-latest script
    assert 'ta.addEventListener("input", grow)' in QR
    assert "Math.min(ta.scrollHeight, 120)" in QR
    assert "waqrScreen.scrollTop = waqrScreen.scrollHeight" in QR


def test_desktop_multi_phone_frames_unchanged():
    assert ".waqr-phones { display:flex; flex-wrap:wrap; gap:20px;" in DESKTOP
    assert ".waqr-phone { width:360px;" in DESKTOP
    assert "border:3px solid #1f2937; border-radius:38px;" in DESKTOP
    assert ".waqr-screen { padding:10px; min-height:420px; max-height:640px;" in DESKTOP
    assert ".waqr-capsules { display:none; }" in DESKTOP
    assert ".waqr-notch { height:22px;" in DESKTOP
