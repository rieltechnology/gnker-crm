"""Layout borrow (2026-12-23): top module bar + light sub-nav."""

from pathlib import Path

CSS = (
    Path(__file__).resolve().parent.parent
    / "app" / "static" / "css" / "style.css"
).read_text(encoding="utf-8")


def test_module_bar_and_subnav(client):
    resp = client.get("/reports")
    assert resp.status_code == 200
    assert 'class="topbar module-bar"' in resp.text
    assert 'class="module-tabs"' in resp.text
    for label in ("今日", "触达", "客户", "商机", "获客", "产品", "数据", "设置"):
        assert label in resp.text
    assert 'data-module="data"' in resp.text
    assert "breadcrumb" in resp.text
    # Stage two-card view.
    assert "阶段配置" in resp.text
    assert "阶段客户分布" in resp.text
    assert "平均停留" in resp.text


def test_reply_templates_kpi_layout(client):
    resp = client.get("/reply-templates")
    assert resp.status_code == 200
    assert "销冠话术模板库" in resp.text
    assert "模板总数" in resp.text
    assert 'id="tpl-filter"' in resp.text


def test_layout_css_rules():
    assert ".module-tabs" in CSS
    assert '--module-tint' in CSS
    assert '.shell[data-module="reach"] .nav-item:not([data-module="reach"])' in CSS
    assert ".main:has(.console) .page-head { display: none; }" in CSS
    # Mobile: module tabs hidden, drawer keeps every entry.
    mobile = CSS.split("Layout borrow refinements", 1)[1]
    assert "#palette-open" in mobile
