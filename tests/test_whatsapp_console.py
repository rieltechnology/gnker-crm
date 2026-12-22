"""Three-pane conversation console (batch A): list / chat / profile.

Server-rendered console: /whatsapp shows the list + empty state,
/whatsapp/{account}/{wa_id} renders the same console with that
conversation selected (center chat + right profile). Existing flows
(filters, status/assign/note, send box, AI draft, templates) must
all still be present in the markup.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path

from app.database import SessionLocal
from app.models import (
    Company,
    MessageDirection,
    Opportunity,
    Person,
    WhatsappAccount,
    WhatsappMessage,
)
from app.models.opportunity import OpportunityStage
from app.services.crypto import encrypt_str

WA_ID = "4915112345678"  # German number -> market label check


def _seed(db):
    account = WhatsappAccount(
        name="GNKER 销售",
        phone_number="8618046650018",
        phone_number_id="123456789012345",
        waba_id="987654321098765",
        display_name="GNKER",
        name_status="APPROVED",
        status="CONNECTED",
    )
    db.add(account)
    db.flush()
    account.credentials_encrypted = encrypt_str(
        json.dumps({"access_token": "test-system-user-token"})
    )
    company = Company(name="Berlin AV GmbH", country="Germany", type="distributor")
    db.add(company)
    db.flush()
    person = Person(
        company_id=company.id,
        name="Carlos Rivera",
        email="carlos@example.com",
        phone="+" + WA_ID,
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
    db.add(
        WhatsappMessage(
            account_id=account.id,
            wa_id=WA_ID,
            customer_name="Carlos Rivera",
            direction=MessageDirection.INCOMING,
            msg_type="text",
            body_text="Hi, what is your MOQ for the K400?",
            company_id=company.id,
            person_id=person.id,
            received_at=now - timedelta(hours=1),
            is_read=False,
        )
    )
    db.add(
        WhatsappMessage(
            account_id=account.id,
            wa_id="8613900000000",
            customer_name="小李",
            direction=MessageDirection.INCOMING,
            msg_type="text",
            body_text="你好，想了解一体机",
            received_at=now - timedelta(hours=2),
            is_read=True,
        )
    )
    db.commit()
    ids = (account.id, company.id, person.id, opp.id)
    db.refresh(account)
    return account, ids


def test_console_list_empty_state_and_rows(client):
    db = SessionLocal()
    account, _ids = _seed(db)
    db.close()

    resp = client.get("/whatsapp")
    assert resp.status_code == 200
    # Three-pane shell + empty center state.
    assert 'class="console"' in resp.text
    assert "选择左侧对话开始回复" in resp.text
    # Left rows: avatar initial, name, snippet, status, unread badge.
    assert "console-row" in resp.text
    assert "Carlos Rivera" in resp.text
    assert "what is your MOQ" in resp.text
    assert "console-unread" in resp.text
    assert "待回复 (2)" in resp.text
    # Module links preserved.
    for href in (
        "/whatsapp/new",
        "/whatsapp/broadcasts",
        "/whatsapp/automation",
        "/whatsapp/stats",
        "/whatsapp/accounts",
        "/whatsapp/templates",
    ):
        assert href in resp.text
    # Search narrows the list.
    resp = client.get("/whatsapp?q=Carlos")
    assert "Carlos Rivera" in resp.text
    assert "8613900000000" not in resp.text
    resp = client.get("/whatsapp?q=1390000")
    assert "8613900000000" in resp.text
    assert "Carlos Rivera" not in resp.text


def test_console_selected_chat_and_profile(client):
    db = SessionLocal()
    account, (_acct_id, company_id, person_id, _opp_id) = _seed(db)
    db.close()

    resp = client.get(f"/whatsapp/{account.id}/{WA_ID}")
    assert resp.status_code == 200
    assert "console--selected" in resp.text
    # Center: thread + composer + AI draft + template box + back link.
    assert "what is your MOQ" in resp.text
    assert 'id="msg-body"' in resp.text
    assert "AI 起草回复" in resp.text
    assert 'id="template-select"' in resp.text
    assert "console-back" in resp.text
    assert "窗口开启" in resp.text
    # Right profile: company/person/opportunity stage/market/recent.
    assert "console-profile" in resp.text
    assert "Berlin AV GmbH" in resp.text
    assert f"/companies/{company_id}" in resp.text
    assert f"/people/{person_id}/edit" in resp.text
    assert "K400 OEM 500pcs" in resp.text
    assert "报价已发" in resp.text
    assert "+49" in resp.text
    assert "跨渠道时间线" in resp.text  # profile rail replaces 最近沟通
    # Management card moved into profile: status/assign/note forms.
    assert f"/whatsapp/{account.id}/{WA_ID}/status" in resp.text
    assert f"/whatsapp/{account.id}/{WA_ID}/assign" in resp.text
    assert f"/whatsapp/{account.id}/{WA_ID}/note" in resp.text
    # Mobile profile toggle present.
    assert "console-profile-toggle" in resp.text
    # Opening marked the incoming message read (unread badge gone for it).
    db = SessionLocal()
    msg = (
        db.query(WhatsappMessage)
        .filter(WhatsappMessage.wa_id == WA_ID)
        .first()
    )
    assert msg.is_read is True
    db.close()


def test_console_css_breakpoints():
    css = (
        Path(__file__).resolve().parent.parent
        / "app" / "static" / "css" / "style.css"
    ).read_text(encoding="utf-8")
    assert ".console {" in css
    assert "grid-template-columns: 340px minmax(0, 1fr) 320px" in css
    assert "@media (min-width: 1101px)" in css
    assert "@media (max-width: 1100px) and (min-width: 901px)" in css
    # Mobile single-pane flow + profile sheet.
    assert ".console--selected .console-list { display: none; }" in css
    assert ".console--profile-open .console-profile { display: flex; }" in css
