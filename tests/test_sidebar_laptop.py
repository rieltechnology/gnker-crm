"""Laptop sidebar adaptive (owner screenshot 2026-12-27).

1366x768 / 1280x720: all nav items expanded squeezed the settings
group to a single visible row above the pending panel. Short screens
now show only the current module (top tabs switch), panel/foot compact;
tall screens keep all groups with click-to-collapse headers.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / "app/static/css/style.css").read_text(encoding="utf-8")
BASE = (ROOT / "app/templates/base.html").read_text(encoding="utf-8")
SECTION = CSS.split("笔记本侧栏自适应")[1]


def test_short_screen_current_module_only():
    assert "@media (min-width:901px) and (max-height:920px)" in SECTION
    for module in ["today", "reach", "customer", "deal",
                   "acquire", "product", "data", "settings"]:
        assert f'.shell[data-module="{module}"] .nav .nav-item:not([data-module="{module}"])' in SECTION
    assert "display:none !important" in SECTION
    assert ".sidebar .nav .nav-group { display:none !important; }" in SECTION


def test_short_screen_compact_panel_and_foot():
    assert "grid-template-columns:1fr 1fr" in SECTION  # panel + foot two-col
    assert ".sidebar-foot .foot-name { display:none; }" in SECTION
    assert "height:31px" in SECTION  # nav rows fit a laptop screen
    assert "顶部标签切换模块" in SECTION


def test_sidebar_height_accounts_topbar():
    assert ".sidebar { height:calc(100dvh - 60px); }" in SECTION


def test_group_collapse_toggle_and_scrollbar():
    assert "group-collapsed" in SECTION and "group-hidden" in SECTION
    assert "::-webkit-scrollbar-thumb" in SECTION
    assert "group-collapsed" in BASE and "点击折叠/展开" in BASE


def test_nav_entries_kept():
    # 49 + 待审候选/导入线索/客户分群 (orphans into nav) + 设置首页
    # (workbench batch 1, 2026-12-28).
    assert BASE.count('class="nav-item') == 53
    assert BASE.count('class="nav-group') == 8
    assert "/settings/company-atlas" in BASE
    for href in ["/acquisition/candidates", "/acquisition/import",
                 "/segments", "/settings"]:
        assert f'href="{href}"' in BASE
