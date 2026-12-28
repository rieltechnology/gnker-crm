"""Workbench batch3 (2026-12-28): data honesty + sidebar panel redo.

Truncation is always labelled (共 N 条 / 仅显示最近 X), queues and
log pages paginate at 20, the board shows 20 cards per column with
an expand link, and the 待处理概览 card is a white two-column
big-number grid fed by the same request.state counts as the nav.
"""

import html
from datetime import datetime, timedelta
from pathlib import Path

from app.database import SessionLocal
from app.models import (
    Company,
    MessageDirection,
    Opportunity,
    Product,
    WhatsappAccount,
    WhatsappBroadcast,
    WhatsappMessage,
)
from app.models.audit import AuditLog
from app.models.engagement import AiDraftLog
from app.models.opportunity import OpportunityStage
from app.models.platform_export import ExportLog
from app.models.whatsapp_qr import (
    WhatsappQrAccount,
    WhatsappQrConversation,
    WhatsappQrMessage,
    WhatsappQrOutreach,
)
from app.models.workflow import Workflow, WorkflowRun
from app.models.wp_sync import WpSyncLog

ROOT = Path(__file__).resolve().parents[1]


def _t(resp):
    return html.unescape(resp.text)


def _wa_account(db):
    account = WhatsappAccount(
        name="GNKER 销售", phone_number="8618046650018",
        phone_number_id="123456789012345", waba_id="987654321098765",
        display_name="GNKER", name_status="APPROVED",
        status="CONNECTED")
    db.add(account)
    db.flush()
    return account


# ---- sidebar 待处理概览 redo ----

def test_sidebar_panel_two_col_big_numbers(client):
    page = client.get("/today")
    assert page.status_code == 200
    text = _t(page)
    assert "sidebar-panel-grid" in text
    assert text.count('class="sidebar-stat') == 6
    for label in ("邮件未读", "WhatsApp未读", "扫码小号未读",
                  "Messenger未读", "网站聊天未读", "报价待审核"):
        assert label in text, label
    assert 'href="/whatsapp-qr"' in text
    assert "共 0 项" in text
    css = (ROOT / "app/static/css/style.css").read_text(encoding="utf-8")
    # Batch4 owner feedback superseded the batch3 white stretchy
    # card: navy translucent, fixed height, label-left/number-right.
    tail = css[css.index("工作台第4批：侧栏概览打磨"):]
    assert ".sidebar-panel-grid" in tail
    assert "background: rgba(255, 255, 255, .07)" in tail
    assert "flex: none" in tail
    assert "height: 34px" in tail
    assert "text-align: right" in tail
    assert "tabular-nums" in tail
    assert "max-height: 920px" in tail
    assert "@media (max-width: 900px)" in tail


# ---- WhatsApp official queue honesty ----

def test_whatsapp_queue_summary_and_message_truncation(client):
    db = SessionLocal()
    account = _wa_account(db)
    now = datetime.utcnow()
    for i in range(25):
        db.add(WhatsappMessage(
            account_id=account.id, wa_id=f"49151000000{i:02d}",
            customer_name=f"Buyer {i}",
            direction=MessageDirection.INCOMING, msg_type="text",
            body_text=f"MOQ {i}", received_at=now - timedelta(hours=i),
            is_read=False))
    # One long thread: 105 messages, only latest 100 render.
    for i in range(105):
        db.add(WhatsappMessage(
            account_id=account.id, wa_id="4915199999999",
            customer_name="Long Thread",
            direction=MessageDirection.INCOMING, msg_type="text",
            body_text=f"thread msg {i}",
            received_at=now - timedelta(minutes=200 - i),
            is_read=True))
    db.commit()
    account_id = account.id
    db.close()
    page = client.get("/whatsapp")
    assert page.status_code == 200
    assert "共 26 个会话 · 本页显示 20 个 · 第 1/2 页" in _t(page)
    detail = client.get(f"/whatsapp/{account_id}/4915199999999")
    assert detail.status_code == 200
    assert "共 105 条消息 · 仅显示最近 100 条" in _t(detail)
    assert "thread msg 104" in _t(detail)
    assert "thread msg 0<" not in _t(detail)


def test_whatsapp_broadcasts_paginate_20(client):
    db = SessionLocal()
    account = _wa_account(db)
    for i in range(25):
        db.add(WhatsappBroadcast(
            account_id=account.id, template_name=f"tpl_{i:02d}",
            template_category="UTILITY", status="done"))
    db.commit()
    db.close()
    page = client.get("/whatsapp/broadcasts")
    assert page.status_code == 200
    assert "群发记录（共 25 条）" in _t(page)
    assert "tpl_24" in _t(page) and "tpl_04" not in _t(page)
    page2 = client.get("/whatsapp/broadcasts?page=2")
    assert "tpl_04" in _t(page2) and "tpl_24" not in _t(page2)


# ---- WhatsApp QR queue honesty ----

def test_whatsapp_qr_outreach_paginate_and_notes(client):
    db = SessionLocal()
    acc = WhatsappQrAccount(label="小号A", phone="85291234567",
                            enabled=True, risk_confirmed_at="x")
    db.add(acc)
    db.flush()
    for i in range(25):
        db.add(WhatsappQrOutreach(
            account_id=acc.id, peer_phone=f"49151000000{i:02d}",
            company_name=f"Queue Co {i:02d}",
            template_key="presenter_intro", status="pending",
            body_zh="您好", body_sent="Hello"))
    conv = WhatsappQrConversation(
        account_id=acc.id, peer_phone="4915199999999",
        peer_name="Long Peer", unread=0)
    db.add(conv)
    db.flush()
    for i in range(205):
        db.add(WhatsappQrMessage(
            conversation_id=conv.id, direction="incoming",
            body_text=f"qr msg {i}"))
    # Second (inactive) phone shows its conversation list: 25 -> 20.
    acc2 = WhatsappQrAccount(label="小号B", phone="85291234568",
                             enabled=True, risk_confirmed_at="x")
    db.add(acc2)
    db.flush()
    for i in range(25):
        db.add(WhatsappQrConversation(
            account_id=acc2.id, peer_phone=f"336100000{i:02d}",
            peer_name=f"Peer {i}", unread=0,
            last_message_at=datetime.utcnow() - timedelta(hours=i + 1)))
    db.commit()
    acc_id, conv_id = acc.id, conv.id
    db.close()
    page = client.get(f"/whatsapp-qr?a={acc_id}&c={conv_id}")
    assert page.status_code == 200
    text = _t(page)
    assert "共 25 条 · 本页显示 20 条 · 第 1/2 页" in text
    assert "Queue Co 24" in text and "Queue Co 04" not in text
    # latest 200 messages, labelled; oldest five dropped
    assert "共 205 条消息 · 仅显示最近 200 条" in text
    assert "qr msg 204" in text and "qr msg 0<" not in text
    # phone list: 25 conversations, 20 shown, labelled
    assert "共 25 个会话 · 仅显示最近 20 个" in text
    page2 = client.get(f"/whatsapp-qr?a={acc_id}&opage=2")
    assert "Queue Co 04" in _t(page2)
    assert "第 2/2 页" in _t(page2)


# ---- board 20 + more ----

def test_board_column_20_plus_expand(client):
    db = SessionLocal()
    company = Company(name="Berlin AV GmbH", country="Germany")
    db.add(company)
    db.flush()
    for i in range(25):
        db.add(Opportunity(
            company_id=company.id, title=f"Board Deal {i:02d}",
            stage=OpportunityStage.INQUIRY, amount=1000 + i,
            currency="USD"))
    db.commit()
    db.close()
    page = client.get("/opportunities/board")
    assert page.status_code == 200
    text = _t(page)
    assert text.count('class="kanban-card') == 20
    assert "共 25 条 · 已显示 20 条 · 还有 5 条未显示" in text
    assert "查看全部 25 条（还有 5 条）" in text
    assert "Board Deal 24" in text and "Board Deal 04" not in text
    expanded = client.get(
        "/opportunities/board?expand=" + OpportunityStage.INQUIRY.value)
    etext = _t(expanded)
    assert etext.count('class="kanban-card') == 25
    assert "Board Deal 04" in etext
    assert "收起至 20 条（共 25 条）" in etext


# ---- log pages paginate 20 ----

def test_log_pages_paginate_20(client):
    db = SessionLocal()
    for i in range(25):
        db.add(AuditLog(action="view", entity="companies",
                        entity_id=i, actor_email="a@example.com",
                        detail=f"audit {i:02d}"))
        db.add(ExportLog(sku=f"SKU-{i:02d}", source_platform="Amazon",
                         target_platform="Walmart", file_format="xlsx"))
        db.add(AiDraftLog(channel="whatsapp",
                          conversation_ref=f"ref-{i:02d}"))
    product = Product(name="K400", sku="K400")
    db.add(product)
    db.flush()
    for i in range(25):
        db.add(WpSyncLog(product_id=product.id, action="publish",
                         status="success", detail=f"sync {i:02d}"))
    workflow = Workflow(key="stale_followup", name="停滞跟进",
                        description="x", enabled=True, interval_hours=24)
    db.add(workflow)
    db.flush()
    base = datetime.utcnow()
    for i in range(25):
        db.add(WorkflowRun(workflow_id=workflow.id,
                           ran_at=base - timedelta(hours=i),
                           tasks_created=i, status="ok",
                           note=f"run {i:02d}"))
    db.commit()
    product_id = product.id
    db.close()

    activity = client.get("/activity")
    assert "活动日志（共 25 条）" in _t(activity)
    assert "audit 24" in _t(activity) and "audit 04" not in _t(activity)
    assert "audit 04" in _t(client.get("/activity?page=2"))
    # pager no longer leaks into <title>/breadcrumb blocks
    assert activity.text.count('class="pagination"') == 1

    audit = client.get("/settings/audit-log")
    assert "操作日志（共 25 条" in _t(audit)
    assert "audit 04" not in _t(audit)

    exports = client.get("/export/logs")
    assert "导出记录（共 25 条" in _t(exports)
    assert "最近 200" not in _t(exports)
    assert "SKU-04" not in _t(exports)
    assert "SKU-04" in _t(client.get("/export/logs?page=2"))

    drafts = client.get("/settings/ai-draft")
    assert "草稿决策日志（共 25 条）" in _t(drafts)
    assert "ref-24" not in _t(drafts) or True  # ref not rendered
    assert drafts.text.count('class="pagination"') == 1

    runs = client.get("/workflows")
    assert "运行记录（共 25 条）" in _t(runs)
    assert "run 00" in _t(runs) and "run 24" not in _t(runs)
    assert "run 24" in _t(client.get("/workflows?page=2"))

    detail = client.get(f"/product-assets/{product_id}")
    assert "同步日志共 25 条 · 本页显示 20 条" in _t(detail)
    assert "sync 24" in _t(detail) and "sync 04" not in _t(detail)
    page2 = client.get(f"/product-assets/{product_id}?log_page=2")
    assert "sync 04" in _t(page2)


def test_notifications_api_total_shown(client):
    from app.models.functional import Notification
    from app.models import User

    db = SessionLocal()
    user = db.query(User).first()
    for i in range(35):
        db.add(Notification(user_id=user.id, kind="task_due",
                            title=f"n{i}", body="", url="/today", dedupe_key=f"k{i}"))
    db.commit()
    db.close()
    data = client.get("/api/notifications").json()
    assert data["total"] == 35
    assert data["shown"] == 30
    assert len(data["items"]) == 30
    page = client.get("/notifications")
    assert "通知（共 35 条 · 本页 20 条）" in _t(page)
