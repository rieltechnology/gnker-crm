from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / "app/static/css/style.css").read_text()
TODAY = (ROOT / "app/templates/workbench/today.html").read_text()
BASE = (ROOT / "app/templates/base.html").read_text()

def test_stale_grouped_fold_scroll():
    assert 'class="card today-stale"' in TODAY
    assert "停滞 ≥14 天" in TODAY and "停滞 &lt;14 天" in TODAY
    assert TODAY.count('class="todo-group"') >= 4  # 待办2 + 停滞2
    assert ".today-stale { display:flex; flex-direction:column; max-height:392px;" in CSS
    assert ".stale-row { display:flex; align-items:center; gap:8px; padding:5px 2px;" in CSS
    # 旧长表已去掉（停滞主卡不再 table 15 行）
    assert "overview.rotting[:15]" not in TODAY

def test_stale_actions_kept():
    assert 'href="/opportunities/{{ r.opportunity.id }}"' in TODAY
    assert "跟进" in TODAY and "/opportunities/board" in TODAY
    assert "stage-pill" in TODAY and "stale-days" in TODAY
    # 洞察明细折叠保留
    assert "停滞商机明细" in TODAY and "stale-detail-scroll" in TODAY

def test_today_whole_page_relayout():
    assert ".today-grid3 { grid-template-columns:1.5fr .82fr 1.18fr; align-items:stretch; }" in CSS
    assert ".today-grid2 { grid-template-columns:1.55fr 1.45fr; align-items:stretch; }" in CSS
    assert ".today-grid3 { height:392px; }" in CSS
    assert ".today-grid2 { height:340px; }" in CSS
    for cls in ["today-wa", "today-insight", "today-cadence", "today-grid2b", "today-sla"]:
        assert cls in TODAY and cls in CSS

def test_modules_zero_loss():
    for heading in ["新增商机趋势", "商机来源结构", "待办与协作", "商机漏斗",
                    "停滞商机", "WhatsApp", "经营洞察", "一键生成跟进任务",
                    "即将到期报价", "高分客户 Top 5", "询盘 SLA 与高意向"]:
        assert heading in TODAY, heading
    assert BASE.count('class="nav-item') == 53  # +候选/导入/分群/设置首页 (batch1)
    assert "rb-rise" in CSS and "prefers-reduced-motion" in CSS
