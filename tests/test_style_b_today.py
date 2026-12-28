def test_today_b_blocks_and_all_modules(client):
    page = client.get("/today")
    assert page.status_code == 200
    for label in ("逾期任务", "今日到期任务", "待审核报价申请", "WhatsApp 待回复",
                  "新增商机趋势", "商机来源结构", "待办与协作", "商机漏斗",
                  "停滞商机", "7 天内到期报价", "样品待问反馈", "高意向待回复",
                  "询盘 SLA 超时", "WhatsApp", "经营洞察", "商机来源结构",
                  "一键生成跟进任务", "即将到期报价", "高分客户 Top 5",
                  "询盘 SLA 与高意向", "预计成交金额"):
        assert label in page.text, label
    assert "today-donut" in page.text and "conic-gradient" in page.text
    assert "today-funnel" in page.text

def test_insight_trend_and_donut_real_counts(client):
    from app.database import SessionLocal
    from app.models import Company, Opportunity
    from app.services.insights_today import today_insight
    db = SessionLocal()
    c = Company(name="Trend Co"); db.add(c); db.commit(); db.refresh(c)
    db.add(Opportunity(title="t1", company_id=c.id, source="website"))
    db.commit()
    ins = today_insight(db, whatsapp={})
    assert len(ins["trend"]) == 6 and ins["trend"][-1]["count"] == 1
    assert "#0f766e" in ins["donut_gradient"]
    assert all("height_pct" in f for f in ins["funnel"])
    db.close()

def test_sidebar_adaptive_fill_and_contrast(client):
    page = client.get("/today")
    assert "sidebar-panel" in page.text and "待处理概览" in page.text
    css = open("app/static/css/style.css", encoding="utf-8").read()
    assert ".sidebar-panel {" in css and "flex: 1 1 0" in css
    assert ".sidebar .nav-item { color: #cbd8e6" in css
    assert ".sidebar-foot { flex: none" in css
    assert "height: calc(100dvh - 60px)" in css
