"""Funnel batch: built-in templates, acquisition + inquiry-to-deal."""

from datetime import datetime, timedelta

from app.database import SessionLocal
from app.models import (
    AcquisitionCandidate,
    AcquisitionLead,
    Company,
    LeadStatus,
    Message,
    Opportunity,
    OutreachSend,
    OutreachSequence,
    OutreachTemplate,
    Quote,
    ReplyTemplate,
    Sample,
    Task,
)
from app.models.mail import MailAccount, MessageDirection
from app.models.opportunity import OpportunityStage
from app.services import funnel


def _db():
    return SessionLocal()


def test_builtin_templates_seed_idempotent_and_no_price_claims(client):
    db = _db()
    created = funnel.ensure_builtin_templates(db)
    assert created == len(funnel.BUILTIN_TEMPLATES) >= 20
    assert funnel.ensure_builtin_templates(db) == 0
    rows = db.query(ReplyTemplate).all()
    assert len(rows) == created
    assert all(r.is_builtin and r.seed_key for r in rows)
    cats = {r.category for r in rows}
    assert {"询盘", "报价跟进", "样品", "订单", "WhatsApp"} <= cats
    for r in rows:
        body = r.body.lower()
        assert "$" not in r.body
        assert "ce certified" not in body and "fcc certified" not in body
        assert "discount" not in body
    # Deleted built-in does not resurrect; force restore re-adds it.
    victim = rows[0]
    db.delete(victim)
    db.commit()
    assert funnel.ensure_builtin_templates(db) == 0
    assert funnel.ensure_builtin_templates(db, force=True) == 1
    db.close()


def test_reply_templates_page_seeds(client):
    resp = client.get("/reply-templates")
    assert resp.status_code == 200
    assert "首次回复询盘" in resp.text
    assert "恢复内置模板" in resp.text
    api = client.get("/api/reply-templates?channel=whatsapp")
    names = [i["name"] for i in api.json()["items"]]
    assert any("WhatsApp" in n for n in names)


def test_candidate_flags_dup_and_contacted(client):
    db = _db()
    db.add_all([
        AcquisitionCandidate(company_name="A", website="https://acme.com"),
        AcquisitionCandidate(company_name="A2", website="www.acme.com/about"),
        AcquisitionCandidate(company_name="B", website="https://beta.de"),
        AcquisitionLead(company_name="Beta", website="beta.de"),
        Company(name="Gamma", website="https://gamma.io"),
        AcquisitionCandidate(company_name="G", website="gamma.io"),
    ])
    db.commit()
    cands = db.query(AcquisitionCandidate).all()
    flags = funnel.candidate_flags(db, cands)
    by_name = {c.company_name: flags.get(c.id, []) for c in cands}
    assert "重复域名" in by_name["A"]
    assert "已联系" in by_name["B"]
    assert "已有客户" in by_name["G"]
    db.close()


def test_lead_temperature_from_opens_and_reply(client):
    db = _db()
    acct = MailAccount(name="cold", email="sales@mail.gnker.com", provider="imap")
    db.add(acct)
    db.flush()
    lead = AcquisitionLead(company_name="Hot Co", country="Germany",
                           status=LeadStatus.CONTACTED,
                           contact_email="a@hot.example")
    db.add(lead)
    db.flush()
    seq = OutreachSequence(lead_id=lead.id, status="active")
    db.add(seq)
    db.flush()
    msg = Message(account_id=acct.id, direction=MessageDirection.OUTGOING,
                  subject="hi", open_count=3,
                  last_opened_at=datetime.utcnow())
    db.add(msg)
    db.flush()
    db.add(OutreachSend(sequence_id=seq.id, step=1, status="sent",
                        message_id=msg.id, sent_at=datetime.utcnow()))
    db.commit()
    db.refresh(lead)
    temp, score, _last = funnel.compute_temperature(db, lead)
    assert temp == "hot" and score >= 30
    lead.status = LeadStatus.DEAD
    assert funnel.compute_temperature(db, lead)[0] == "cold"
    db.close()


def test_ab_variant_and_send_window(client):
    lead = AcquisitionLead(id=3, company_name="X", country="Germany")
    tmpl = OutreachTemplate(step=1, subject="A", subject_b="B", body="x")
    assert funnel.ab_variant_for(lead, tmpl) == "b"
    lead.id = 4
    assert funnel.ab_variant_for(lead, tmpl) == "a"
    tmpl.subject_b = ""
    assert funnel.ab_variant_for(lead, tmpl) == "a"
    # Sunday 03:00 UTC = Sunday 04:00 Berlin -> defer to Monday 09:00 Berlin.
    sunday = datetime(2026, 12, 27, 3, 0)
    window = funnel.next_send_window("Germany", sunday)
    assert window == datetime(2026, 12, 28, 8, 0)
    # Tuesday 10:00 UTC = 11:00 Berlin, inside window.
    assert funnel.next_send_window("Germany", datetime(2026, 12, 29, 10)) is None
    assert funnel.next_send_window("Atlantis", sunday) is None


def test_acquisition_funnel_and_dup_suggestions(client):
    db = _db()
    db.add_all([
        AcquisitionCandidate(company_name="C1", status="imported",
                             ai_screened_at=datetime.utcnow()),
        AcquisitionLead(company_name="L1", source="customs",
                        status=LeadStatus.REPLIED, opportunity_id=None),
        Company(name="Acme Trading Ltd", website="acme.example"),
        Company(name="Acme Trading Limited", website="https://acme.example"),
    ])
    db.commit()
    data = funnel.acquisition_funnel(db)
    labels = [s["label"] for s in data["stages"]]
    assert labels == ["挖掘候选", "AI 已筛选", "导入线索", "已联系", "已回复", "转商机"]
    assert data["by_source"][0]["reply_rate"] == 100.0
    dups = funnel.duplicate_company_suggestions(db)
    assert dups and "同一域名" in dups[0]["reason"]
    db.close()


def _opp(db, stage=OpportunityStage.INQUIRY, **kw):
    company = Company(name=kw.pop("company", "Buyer Co"))
    db.add(company)
    db.flush()
    opp = Opportunity(company_id=company.id, title="Deal", stage=stage, **kw)
    db.add(opp)
    db.commit()
    db.refresh(opp)
    return opp


def test_lost_reason_required_and_stats(client):
    db = _db()
    opp = _opp(db)
    err = funnel.record_stage_change(opp, OpportunityStage.LOST)
    assert "输单原因" in err
    assert opp.stage == OpportunityStage.INQUIRY
    assert funnel.record_stage_change(
        opp, OpportunityStage.LOST, "价格太高") == ""
    db.commit()
    stats = funnel.lost_reason_stats(db)
    assert stats[0]["reason"] == "价格" and stats[0]["count"] == 1
    db.close()
    # HTTP: board json move to 丢单 without reason -> 400 need flag.
    db = _db()
    opp2 = _opp(db, company="Buyer2")
    oid = opp2.id
    db.close()
    resp = client.post(f"/opportunities/{oid}/stage",
                       data={"stage": "丢单", "format": "json"})
    assert resp.status_code == 400
    assert resp.json()["need_lost_reason"] is True
    resp = client.post(f"/opportunities/{oid}/stage",
                       data={"stage": "丢单", "format": "json",
                             "lost_reason": "无回复"})
    assert resp.status_code == 200


def test_predicted_probability_and_weighted(client):
    db = _db()
    opp = _opp(db, stage=OpportunityStage.QUOTE_SENT, amount=10000,
               stage_changed_at=datetime.utcnow())
    assert funnel.predicted_probability(db, opp) == 40
    opp.stage_changed_at = datetime.utcnow() - timedelta(days=20)
    assert funnel.predicted_probability(db, opp) == 10
    opp.stage_changed_at = datetime.utcnow()
    db.add(Quote(opportunity_id=opp.id, quote_number="RL-T-1",
                 view_count=2))
    db.commit()
    db.refresh(opp)
    assert funnel.predicted_probability(db, opp) == 50
    weighted = funnel.weighted_pipeline(db)
    assert weighted["weighted"]["USD"] == 5000
    db.close()


def test_sla_and_automation_tasks_idempotent(client):
    db = _db()
    old = _opp(db, company="Slow Co")
    old.created_at = datetime.utcnow() - timedelta(hours=30)
    old.owner_user_id = 1
    quoted = _opp(db, stage=OpportunityStage.QUOTE_SENT, company="Quote Co")
    quoted.stage_changed_at = datetime.utcnow() - timedelta(days=5)
    won = _opp(db, stage=OpportunityStage.WON, company="Won Co")
    won.won_at = datetime.utcnow() - timedelta(days=65)
    db.flush()
    sample = Sample(opportunity_id=quoted.id, product_name="K400",
                    delivered_date=(datetime.utcnow()
                                    - timedelta(days=9)).date())
    db.add(sample)
    db.commit()
    sla = funnel.sla_overdue(db)
    assert sla and sla[0]["escalated"] is True
    stats = funnel.run_funnel_automation(db)
    assert stats["tasks"] >= 3 and stats["escalated"] >= 1
    titles = [t.title for t in db.query(Task).all()]
    assert any("报价跟进" in t for t in titles)
    assert any("样品反馈" in t for t in titles)
    assert any("复购关怀" in t for t in titles)
    again = funnel.run_funnel_automation(db)
    assert again["tasks"] == 0
    db.close()


def test_quote_view_tracking_public(client):
    db = _db()
    opp = _opp(db)
    quote = Quote(opportunity_id=opp.id, quote_number="RL-T-9",
                  amount=1234, currency="USD")
    db.add(quote)
    db.commit()
    token = funnel.ensure_quote_view_token(db, quote)
    assert token and len(token) > 16
    db.close()
    resp = client.get(f"/q/{token}")
    assert resp.status_code == 200
    assert "RL-T-9" in resp.text
    assert client.get("/q/nope").status_code == 404
    db = _db()
    row = db.query(Quote).filter_by(quote_number="RL-T-9").one()
    assert row.view_count == 1 and row.last_viewed_at is not None
    db.close()


def test_pages_render_funnel_cards(client):
    for path, needle in [
        ("/today", "询盘 SLA"),
        ("/acquisition", "获客漏斗"),
        ("/acquisition/candidates", "批量 AI 筛查"),
        ("/reports", "获客漏斗与输单分析"),
    ]:
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert needle in resp.text, path
