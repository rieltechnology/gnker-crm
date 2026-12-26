"""Mail three-pane console + desktop topbar cleanup (2026-12-22).

/mail shows list + empty center; /mail/{id} renders the same console
with that message selected (center body + right customer profile).
Reply/AI-draft still go through /mail/compose; send logic untouched.
Topbar: search + voice stay, SKU/site/user move into dropdown menus,
mobile topbar does not regress (menus hidden <=900px).
"""

from datetime import datetime, timedelta
from pathlib import Path

from app.database import SessionLocal
from app.models import (
    Company,
    MailAccount,
    MailProvider,
    Message,
    MessageDirection,
    Opportunity,
    Person,
)
from app.models.opportunity import OpportunityStage


def _seed(db):
    account = MailAccount(
        name="Sales",
        provider=MailProvider.IMAP_SMTP,
        email="sales@gnker.com",
        can_send=True,
    )
    db.add(account)
    db.flush()
    company = Company(name="Berlin AV GmbH", country="Germany", type="distributor")
    db.add(company)
    db.flush()
    person = Person(
        company_id=company.id,
        name="Carlos Rivera",
        email="carlos@example.com",
        title="Purchasing Manager",
    )
    db.add(person)
    db.flush()
    opp = Opportunity(
        company_id=company.id,
        person_id=person.id,
        title="K400 OEM 500pcs",
        stage=OpportunityStage.QUOTE_SENT,
        source="网站询盘",
    )
    db.add(opp)
    now = datetime.utcnow()
    msg = Message(
        account_id=account.id,
        provider_id="INBOX:1",
        folder="INBOX",
        direction=MessageDirection.INCOMING,
        subject="MOQ for K400?",
        sender="Carlos Rivera <carlos@example.com>",
        recipients="sales@gnker.com",
        body_text="Hi, what is your MOQ for the K400 presenter?",
        thread_id="thread-1",
        company_id=company.id,
        person_id=person.id,
        is_read=False,
        is_deleted=False,
        received_at=now - timedelta(hours=1),
    )
    db.add(msg)
    db.add(
        Message(
            account_id=account.id,
            provider_id="Sent:1",
            folder="Sent",
            direction=MessageDirection.OUTGOING,
            subject="Re: MOQ for K400?",
            sender="sales@gnker.com",
            recipients="carlos@example.com",
            body_text="Hi Carlos, MOQ is 10 pcs.",
            thread_id="thread-1",
            company_id=company.id,
            person_id=person.id,
            is_read=True,
            is_deleted=False,
            received_at=now - timedelta(minutes=30),
            tracking_token="tok123",
            open_count=2,
        )
    )
    db.add(
        Message(
            account_id=account.id,
            provider_id="INBOX:2",
            folder="INBOX",
            direction=MessageDirection.INCOMING,
            subject="Catalog request",
            sender="emma@example.co.uk",
            recipients="sales@gnker.com",
            body_text="Please send the catalog.",
            is_read=True,
            is_deleted=False,
            received_at=now - timedelta(hours=3),
        )
    )
    db.commit()
    return account, company, person, msg


def test_mail_console_list_empty_state_and_rows(client):
    db = SessionLocal()
    _seed(db)
    db.close()

    resp = client.get("/mail")
    assert resp.status_code == 200
    assert 'class="console"' in resp.text
    assert "选择左侧邮件查看" in resp.text
    # Rows: sender, subject, snippet, account badge, thread count, unread.
    assert "console-row" in resp.text
    assert "MOQ for K400?" in resp.text
    assert "what is your MOQ" in resp.text
    assert "sales@gnker.com" in resp.text
    assert "同主题 2 封" in resp.text
    assert "badge-unread" in resp.text
    assert "1 封未读" in resp.text
    # Folder tabs + module links preserved.
    for text in ("收件箱", "已发送", "/mail/compose", "/mail/accounts",
                 "立即同步", "全部标为已读"):
        assert text in resp.text
    # Search narrows the list.
    resp = client.get("/mail?q=Catalog")
    assert "Catalog request" in resp.text
    assert "MOQ for K400?" not in resp.text


def test_mail_console_selected_message_and_profile(client):
    db = SessionLocal()
    _account, company, person, msg = _seed(db)
    msg_id, company_id, person_id = msg.id, company.id, person.id
    db.close()

    resp = client.get(f"/mail/{msg_id}")
    assert resp.status_code == 200
    assert "console--selected" in resp.text
    # Center: headers, body, reply/AI flows, back + profile toggle.
    assert "what is your MOQ for the K400 presenter?" in resp.text
    assert "mail-inline-reply" in resp.text  # inline reply, no compose jump
    assert "AI 起草回复" in resp.text
    assert "console-back" in resp.text
    assert "console-profile-toggle" in resp.text
    assert "同主题往来（2 封）" in resp.text
    # Right profile: company/person/opportunity/recent/actions.
    assert "console-profile" in resp.text
    assert "Berlin AV GmbH" in resp.text
    assert f"/companies/{company_id}" in resp.text
    assert f"/people/{person_id}/edit" in resp.text
    assert "K400 OEM 500pcs" in resp.text
    assert "报价已发" in resp.text
    assert "跨渠道时间线" in resp.text  # profile rail replaces 最近往来邮件
    assert "Re: MOQ for K400?" in resp.text
    assert "/opportunities/new" in resp.text
    assert "/quotes/new" in resp.text
    # Opening marked it read.
    db = SessionLocal()
    assert db.get(Message, msg_id).is_read is True
    db.close()


def test_topbar_cleanup_structure(client):
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    # Search + voice stay visible; hint moved into the tooltip.
    assert "全局搜索" in resp.text
    assert "voice-alerts-toggle" in resp.text
    assert "点击页面后生效" in resp.text  # in title attr, not a hint span
    assert 'style="font-size:12px">点击页面后生效' not in resp.text
    # SKU quick-check + site link live in the tools menu.
    assert "topbar-tools" in resp.text
    assert "SKU 快查" in resp.text
    assert "打开 gnker.com 官网" in resp.text
    # User/company grouped into one menu with password/logout.
    assert "topbar-user-group" in resp.text
    assert "/account/password" in resp.text
    assert "/logout" in resp.text
    # Sidebar icon count unchanged.
    assert resp.text.count('class="nav-icon"') == 41  # +海关数据源 (2026-12-25), Ydisks 计数核对 2026-12-26


def test_mail_console_and_topbar_css():
    css = (
        Path(__file__).resolve().parent.parent
        / "app" / "static" / "css" / "style.css"
    ).read_text(encoding="utf-8")
    # Console breakpoints reused (WhatsApp batch A).
    assert "@media (min-width: 1101px)" in css
    assert ".console--selected .console-list { display: none; }" in css
    # Topbar menus hidden on mobile; desktop topbar never wraps.
    assert ".topbar-tools, .topbar-user-group { display: none; }" in css
    assert ".topbar { flex-wrap: nowrap" in css
    assert ".topbar-menu-panel" in css


def test_translate_button_in_mail_head_always_visible(client):
    """Owner 2026-12-23: translate button 'gone' — it was buried in the
    reply actions below the attach box and hidden entirely when no AI
    key was configured. It now sits in the mail head action area and
    always renders (disabled with a hint when AI is unconfigured)."""
    db = SessionLocal()
    _seed(db)
    msg_id = db.query(Message).first().id
    db.close()
    resp = client.get(f"/mail/{msg_id}")
    assert resp.status_code == 200, resp.text
    head = resp.text.split("mail-head-meta")[0]
    assert 'id="mail-translate-btn"' in head
    assert "翻译成中文" in head or "显示中文译文" in head
    # Exactly one translate button (not duplicated in reply actions).
    assert resp.text.count('id="mail-translate-btn"') == 1


def test_mobile_mail_reply_big_input_collapsed_attach(client):
    """Owner 2026-12-23: phone mail reply input too small; mobile mail
    need not mirror desktop. Attach collapses, fullscreen edit exists,
    mobile textarea min-height is large."""
    db = SessionLocal()
    _seed(db)
    msg_id = db.query(Message).first().id
    db.close()
    resp = client.get(f"/mail/{msg_id}")
    assert resp.status_code == 200, resp.text
    assert 'class="mail-reply-toolbar"' in resp.text
    assert "选择文件" in resp.text and "附报价单 PDF" in resp.text
    assert 'id="mail-expand-btn"' in resp.text
    css = (
        Path(__file__).resolve().parent.parent
        / "app" / "static" / "css" / "style.css"
    ).read_text(encoding="utf-8")
    assert ".mail-inline-reply textarea {\n    height: auto; min-height: 132px" in css
    assert ".console-chat.mail-editing" in css


def test_mail_accounts_button_visible_in_list_links(client):
    """Owner 2026-12-24: 邮箱设置 entry not found — it sat after the long
    tracking toggle in the nowrap/scrollable links row, off-screen on a
    laptop. It must be third, right after 写邮件/立即同步."""
    db = SessionLocal()
    _seed(db)
    db.close()
    resp = client.get("/mail")
    assert resp.status_code == 200
    links = resp.text.split('class="console-list-links"')[1].split("</div>")[0]
    assert links.index("写邮件") < links.index("立即同步") < links.index("邮箱设置")
    assert 'href="/mail/accounts">邮箱设置</a>' in links
    assert links.index("邮箱设置") < links.index("邮件打开追踪")
