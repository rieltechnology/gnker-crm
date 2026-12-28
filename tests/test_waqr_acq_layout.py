"""WhatsApp 获客页正规排版（2026-12-28）：顶部数据条（真实数据）+
状态筛选标签 + 左队列右详情/话术 + 状态徽章；手机端队列隐藏不变；
生态入口（入队表单/商机链路）与红线文案不丢。"""

from datetime import datetime

from app.database import SessionLocal
from app.models.whatsapp_qr import WhatsappQrAccount, WhatsappQrOutreach


def _seed():
    db = SessionLocal()
    acc = WhatsappQrAccount(label="小号A", phone="85291234567",
                            enabled=True, risk_confirmed_at="x")
    db.add(acc); db.flush()
    rows = [
        WhatsappQrOutreach(
            account_id=acc.id, peer_phone="4915112345678",
            company_name="Berlin AV GmbH", peer_name="Carlos",
            template_key="presenter_intro", variant="A", language="de",
            body_zh="您好，我们是演示器厂家。", body_sent="Hallo, wir sind…",
            status="pending", number_check="valid",
            buyer_timezone="Europe/Berlin"),
        WhatsappQrOutreach(
            account_id=acc.id, peer_phone="33612345678",
            company_name="Paris AV", template_key="presenter_intro",
            variant="B", language="fr", body_zh="您好", body_sent="Bonjour…",
            status="sent", sent_at=datetime.utcnow()),
        WhatsappQrOutreach(
            account_id=acc.id, peer_phone="447911123456",
            company_name="London Display Ltd", language="en",
            body_zh="您好", body_sent="Hello…", status="replied",
            intent_level="high", replied_at=datetime.utcnow()),
        WhatsappQrOutreach(
            account_id=acc.id, peer_phone="34612345678",
            company_name="Madrid AV", language="es",
            body_zh="您好", body_sent="Hola…", status="optout"),
    ]
    db.add_all(rows); db.commit()
    ids = [r.id for r in rows]
    db.close()
    return ids


def test_acq_layout_stats_tabs_badges(client):
    _seed()
    resp = client.get("/whatsapp-qr")
    assert resp.status_code == 200
    html = resp.text
    # 顶部数据条：真实数据（待确认1/已发2含回复/回复1/回复率50%）
    assert "waqr-acq-stats" in html
    for label in ("待确认", "已发", "回复", "回复率", "高意向", "无效 / 退订"):
        assert label in html
    assert "50.0%" in html
    # 状态筛选标签 + 计数
    assert "waqr-acq-tabs" in html and "oq=pending" in html
    assert "oq=replied" in html and "oq=optout" in html
    # 左列表右详情 + 状态徽章
    assert "waqr-acq-list" in html and "waqr-acq-detail" in html
    assert "waqr-badge pending" in html and "waqr-badge replied" in html
    assert "Berlin AV GmbH" in html and "Hallo, wir sind" in html
    # 缺省选中首条待确认 -> 确认发送在详情区
    assert "确认发送" in html and "话术译文" in html
    # 红线文案 + 生态入口不丢
    for rule in ("人工确认才发", "无群发", "主号 180/188 硬拦",
                 "opt-out 自动停发", "限流养号"):
        assert rule in html
    assert "/whatsapp-qr/outreach/enqueue" in html
    assert "小号WhatsApp" in html and "自动建公司+商机" in html
    # 手机端队列隐藏规则不变（老板已定）
    assert ".waqr-risk, .waqr-outreach { display:none !important; }" in html


def test_acq_status_filter_and_selection(client):
    ids = _seed()
    resp = client.get("/whatsapp-qr?oq=replied")
    assert resp.status_code == 200
    assert "London Display Ltd" in resp.text
    assert "waqr-acq-tab active" in resp.text
    # 筛选后左列表不含待确认条目（详情缺省为筛选内首条）
    assert "Hallo, wir sind" not in resp.text
    # oid 选中指定条目看话术
    resp = client.get(f"/whatsapp-qr?oid={ids[1]}")
    assert "Bonjour" in resp.text
    # 非法筛选回退全部
    resp = client.get("/whatsapp-qr?oq=bogus")
    assert resp.status_code == 200 and "Hallo, wir sind" in resp.text
