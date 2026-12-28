"""WhatsApp QR mobile foolproof guide (owner 2026-12-28: APP端不知道如何使用).

390 flow: 更多入口 -> 添加小号 -> 扫码 -> 发消息. Empty state must not
bury the add form in a collapsed card; three-step guide shows progress;
big buttons; QR large with steps; status pill clear; outreach explained
and collapsed on mobile so fullscreen chat keeps its height.
Ecosystem bridging: guide step 3 + outreach explain one-click entry
from opportunities / acquisition candidates / contacts, reply -> opp.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
QR = (ROOT / "app/templates/whatsapp_qr/index.html").read_text(encoding="utf-8")
MOBILE = QR[QR.index("@media (max-width: 820px)"):]
BASE = (ROOT / "app/templates/base.html").read_text(encoding="utf-8")


def test_entry_in_more_drawer_labelled():
    assert "WhatsApp扫码·小号" in BASE
    assert 'href="/whatsapp-qr"' in BASE


def test_three_step_guide_states():
    assert "第一次用小号？照这 3 步来" in QR
    assert "添加小号" in QR and "扫码登录" in QR and "发消息 / 获客" in QR
    assert "已连接，可以发消息了" in QR
    assert "还差一步：扫码登录小号" in QR
    assert "不要用主号 180 / 188" in QR


def test_empty_state_add_form_not_collapsed_mobile():
    # manage only collapses when accounts exist (stage present)
    assert 'if (document.querySelector(".waqr-stage"))' in QR
    assert "还没有小号。</strong>在下面填名称和号码" in QR
    assert "① 确认风险，添加这个小号" in QR
    assert ".waqr-addform input" in QR
    assert "min-height:52px" in QR  # big tap targets / inputs


def test_scan_cta_and_qr_steps_large():
    assert QR.count("② 开始扫码登录") >= 2  # manage card + in-phone CTA
    assert "这个小号还没登录" in QR
    assert 'width="290" height="290"' in QR
    assert "已关联的设备 → 关联设备" in QR
    assert "二维码过期就刷新本页" in QR


def test_status_pill_clear():
    assert "🟢 已连接" in QR
    assert "waqr-statuspill" in QR


def test_outreach_explained_collapsed_mobile_ecosystem():
    assert "商机详情 / 海外获客候选 / 联系人列表" in QR
    assert "回复自动建商机" in QR
    # owner 2026-12-28: 获客队列只网页端、风险横幅此页不需要，
    # 手机端两者整卡去掉腾给聊天/二维码，桌面保留
    assert ".waqr-risk, .waqr-outreach { display:none !important; }" in MOBILE
    assert "WhatsApp 获客队列" in QR  # desktop markup kept
    assert "风险提示（非官方协议" in QR  # desktop markup kept
    # guide step 3 bridges candidates/opportunities/contacts -> chat -> opp
    assert "从商机、海外获客候选、联系人点「小号WhatsApp」一键跳过来" in QR


def test_guide_collapsible_auto_collapse_on_qr():
    # owner 2026-12-28: 码被遮住了，引导可以设置成折叠
    assert '<details class="card waqr-guide"{% if gw.state != \'qr\' %} open{% endif %}>' in QR
    assert "展开引导" in QR and "收起" in QR
    # mobile: with accounts (stage present) guide auto-collapses too;
    # empty state (no stage) stays expanded
    assert '".waqr-manage, .waqr-guide"' in QR


def test_qr_fully_visible_mobile():
    assert "waqr-qr-mode" in QR
    assert ".waqr-phone.waqr-qr-mode .waqr-inputbar" in MOBILE
    assert ".waqr-phone.waqr-qr-mode .waqr-chatrow" in MOBILE
    assert "width:min(290px,86vw,42dvh)" in MOBILE
    assert ".waqr-phone.waqr-qr-mode .waqr-screen { overflow:hidden;" in MOBILE
