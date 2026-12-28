from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / "app/static/css/style.css").read_text()
TODAY = (ROOT / "app/templates/workbench/today.html").read_text()
BASE = (ROOT / "app/templates/base.html").read_text()

def test_reactbits_commercial_css():
    rb = CSS.split("ReactBits 商用组")[1]
    for token in ["rb-rise", "rb-grow", "rb-spot", "radial-gradient(320px",
                  "translateY(-4px)", "translateX(3px)", "var(--h"]:
        assert token in rb, token
    # reduced-motion 关闭动画与位移
    assert "prefers-reduced-motion: reduce" in rb
    assert "animation: none !important" in rb

def test_countup_real_values_no_flash():
    # 真实值在 HTML 里，JS 只做动画；金额/中位标签不滚动
    assert TODAY.count("data-count=") >= 10  # batch2 dedup: strip only
    assert 'data-count="{{ quote_requests_pending }}">{{ quote_requests_pending }}' in TODAY
    assert "prefers-reduced-motion" in TODAY
    assert "requestAnimationFrame" in TODAY
    assert "pointer: fine" in TODAY  # 聚光仅精细指针

def test_funnel_grow_var():
    assert 'style="--h:{{ step.height_pct }}%"' in TODAY
    assert 'style="height:{{ step.height_pct }}%"' not in TODAY

def test_today_modules_kept():
    for heading in ["新增商机趋势", "商机来源结构", "待办与协作", "商机漏斗",
                    "停滞商机", "WhatsApp", "经营洞察", "一键生成跟进任务",
                    "即将到期报价", "高分客户 Top 5", "询盘 SLA 与高意向"]:
        assert heading in TODAY, heading
    assert BASE.count('class="nav-item') == 53  # +候选/导入/分群/设置首页 (batch1)
    assert "{% block content %}" in TODAY and "{% block scripts %}" in TODAY
    assert TODAY.count("{% endblock %}") >= 4
