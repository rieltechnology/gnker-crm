"""Leads workbench + auto-approve + ICP broadening + signature
redesign (2026-12-18).

Covers: queue classification (bounce/replied-task/active/done),
filter+sort queries, bulk start cap behavior, wave setting, CSV
export content, auto-approve gates (threshold boundary,
verified-only, dedupe skip, daily cap, toggle off), retailer
category/size scoring, retailer mining queries, and the
signature block in all three templates (verbatim refresh,
admin edits untouched, exactly one URL).
"""

from __future__ import annotations

from datetime import datetime, timedelta

from app.models import (
    AcquisitionCandidate,
    AcquisitionLead,
    CandidateStatus,
    LeadStatus,
    OutreachSequence,
    OutreachSend,
    OutreachTemplate,
    SequenceStatus,
    Task,
)
from app.models.task import TaskStatus
from app.services import acquisition as acq
from app.services import candidate_mining as mining
from app.services import icp
from app.services import leads_workbench as wb


def _db():
    from app.database import SessionLocal

    return SessionLocal()


def _lead(db, name, email="", score=50, status=LeadStatus.NEW, **kw):
    lead = AcquisitionLead(
        company_name=name, contact_email=email, lead_score=score,
        status=status, country=kw.pop("country", "Germany"),
        wave=kw.pop("wave", "待定"), **kw,
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    return lead


def _seq(db, lead, status=SequenceStatus.PAUSED, step=1, reason=""):
    seq = OutreachSequence(
        lead_id=lead.id, status=status, current_step=step,
        pause_reason=reason,
    )
    db.add(seq)
    db.commit()
    db.refresh(seq)
    return seq


def _candidate(db, name, score, status="verified", email="a@b.example"):
    cand = AcquisitionCandidate(
        company_name=name, website=f"https://{name.lower().replace(' ', '')}.example",
        country="Germany", icp_score=score, enrich_status=status,
        enrich_email=email, status=CandidateStatus.PENDING,
    )
    db.add(cand)
    db.commit()
    db.refresh(cand)
    return cand


# ---------------------------------------------------------------------
# Queue classification
# ---------------------------------------------------------------------

def test_queue_classification():
    db = _db()
    waiting = _lead(db, "Wait Co", "a@wait.example")
    _seq(db, waiting)
    bounced = _lead(db, "Bounce Co", "b@bounce.example", email_invalid=True)
    _seq(db, bounced, reason="bounce")
    active = _lead(db, "Active Co", "c@active.example")
    _seq(db, active, status=SequenceStatus.ACTIVE, step=2)
    mid_paused = _lead(db, "Mid Co", "d@mid.example")
    _seq(db, mid_paused, step=2)
    replied = _lead(db, "Reply Co", "e@reply.example", status=LeadStatus.REPLIED)
    _seq(db, replied, status=SequenceStatus.REPLIED, step=2)
    done = _lead(db, "Done Co", "f@done.example")
    _seq(db, done, status=SequenceStatus.COMPLETED, step=3)
    dead = _lead(db, "Dead Co", "g@dead.example", status=LeadStatus.DEAD)

    counts = wb.queue_counts(db)
    assert counts == {
        "needs_action": 1, "waiting": 1, "active": 2,
        "replied": 1, "done": 2,
    }
    rows = {r["lead"].company_name: r["queue"] for r in wb.list_leads(db)}
    assert rows["Bounce Co"] == "needs_action"
    assert rows["Mid Co"] == "active"
    assert rows["Dead Co"] == "done"


def test_replied_with_open_task_needs_action():
    db = _db()
    lead = _lead(db, "Task Co", "t@task.example", status=LeadStatus.REPLIED,
                 opportunity_id=99)
    _seq(db, lead, status=SequenceStatus.REPLIED, step=1)
    assert wb.list_leads(db)[0]["queue"] == "replied"
    db.add(Task(
        title="回复开发信：Task Co", status=TaskStatus.OPEN,
        related_type="opportunity", related_id=99,
    ))
    db.commit()
    assert wb.list_leads(db)[0]["queue"] == "needs_action"


# ---------------------------------------------------------------------
# Filters / sort / CSV
# ---------------------------------------------------------------------

def test_filters_and_sort():
    db = _db()
    _lead(db, "Alpha GmbH", "a@alpha.example", score=80, country="Germany",
          lead_type="小零售商")
    _lead(db, "Beta SARL", "b@beta.example", score=55, country="France",
          lead_type="分销商/批发")
    _lead(db, "Gamma Ltd", "", score=30, country="Germany")

    assert [r["lead"].company_name for r in wb.list_leads(db)] == [
        "Alpha GmbH", "Beta SARL", "Gamma Ltd",
    ]
    assert len(wb.list_leads(db, country="Germany")) == 2
    assert len(wb.list_leads(db, tier="70+")) == 1
    assert len(wb.list_leads(db, buyer_type="小零售商")) == 1
    assert len(wb.list_leads(db, email_status="none")) == 1
    assert len(wb.list_leads(db, q="beta")) == 1
    assert len(wb.list_leads(db, q="alpha.example")) == 1


def test_csv_export_content():
    db = _db()
    lead = _lead(db, "Csv Co", "c@csv.example", score=72, wave="首波")
    _seq(db, lead)
    csv_text = wb.export_csv(wb.list_leads(db))
    lines = csv_text.strip().splitlines()
    assert lines[0] == "公司,国家,联系邮箱,ICP分,线索状态,序列状态,波次,批次"
    assert "Csv Co" in lines[1] and "待启动" in lines[1] and "首波" in lines[1]
    assert "$" not in csv_text and "USD" not in csv_text


# ---------------------------------------------------------------------
# Bulk actions
# ---------------------------------------------------------------------

def test_bulk_start_respects_cap_and_skips_invalid():
    db = _db()
    acq.ensure_templates(db)
    ids = []
    for i in range(5):
        lead = _lead(db, f"Bulk {i}", f"b{i}@bulk.example")
        _seq(db, lead)
        ids.append(lead.id)
    bad = _lead(db, "Bad Mail", "bad@bulk.example", email_invalid=True)
    _seq(db, bad, reason="bounce")
    ids.append(bad.id)

    result = wb.bulk_start(db, ids)
    assert result["started"] == 5
    assert result["skipped"] == 1
    seqs = db.query(OutreachSequence).all()
    active = [s for s in seqs if s.status == SequenceStatus.ACTIVE]
    assert len(active) == 5
    slots = sorted(s.next_send_at for s in active)
    assert slots[0].date() == slots[-1].date()
    gaps = {(b - a).total_seconds() for a, b in zip(slots, slots[1:])}
    assert gaps == {45 * 60}
    bad_seq = db.query(OutreachSequence).filter_by(lead_id=bad.id).first()
    assert bad_seq.status == SequenceStatus.PAUSED


def test_bulk_pause_and_wave():
    db = _db()
    lead = _lead(db, "Pause Co", "p@pause.example")
    _seq(db, lead, status=SequenceStatus.ACTIVE, step=1)
    assert wb.bulk_pause(db, [lead.id])["paused"] == 1
    assert wb.set_wave(db, [lead.id], "第二波")["updated"] == 1
    db.refresh(lead)
    assert lead.wave == "第二波"
    assert wb.set_wave(db, [lead.id], "不存在的波次")["updated"] == 0
    assert wb.wave_counts(db)["第二波"] == 1


def test_step_states_and_last_activity():
    db = _db()
    lead = _lead(db, "Steps Co", "s@steps.example")
    seq = _seq(db, lead, status=SequenceStatus.ACTIVE, step=2)
    sent_at = datetime.utcnow() - timedelta(days=2)
    db.add(OutreachSend(sequence_id=seq.id, step=1, status="sent",
                        sent_at=sent_at))
    db.commit()
    row = wb.list_leads(db)[0]
    assert row["steps"] == {1: "sent"}
    assert row["last_activity"] == sent_at


# ---------------------------------------------------------------------
# Auto-approve
# ---------------------------------------------------------------------

def test_auto_approve_threshold_boundary():
    db = _db()
    _candidate(db, "Sixty Nine", 69)
    _candidate(db, "Seventy", 70)
    result = mining.run_auto_approve(db)
    assert result["approved"] == 1
    leads = db.query(AcquisitionLead).all()
    assert [l.company_name for l in leads] == ["Seventy"]
    assert mining.AUTO_APPROVE_MARKER in leads[0].notes
    assert leads[0].wave == "待定"
    seq = db.query(OutreachSequence).filter_by(lead_id=leads[0].id).first()
    assert seq is not None and seq.status == SequenceStatus.PAUSED


def test_auto_approve_verified_only():
    db = _db()
    _candidate(db, "Mx Ok Co", 90, status="mx_ok")
    _candidate(db, "Accept All Co", 95, status="accept_all")
    _candidate(db, "No Mail Co", 99, email="")
    result = mining.run_auto_approve(db)
    assert result["approved"] == 0
    assert db.query(AcquisitionLead).count() == 0


def test_auto_approve_dedupe_skip():
    db = _db()
    _lead(db, "Dupe Co", "d@dupe.example")
    cand = _candidate(db, "Dupe Co", 85)
    result = mining.run_auto_approve(db)
    assert result["approved"] == 0
    assert result["skipped_duplicate"] == 1
    db.refresh(cand)
    assert cand.status == CandidateStatus.REJECTED
    assert "已存在于 CRM" in cand.notes


def test_auto_approve_daily_cap():
    db = _db()
    from app.services import app_settings

    app_settings.set_setting(db, mining.AUTO_APPROVE_DAILY_CAP_KEY, "2")
    for i in range(4):
        _candidate(db, f"Cap Co {i}", 80 + i)
    result = mining.run_auto_approve(db)
    assert result["approved"] == 2
    assert result["remaining_cap"] == 0
    assert mining.run_auto_approve(db)["approved"] == 0


def test_auto_approve_toggle_off():
    db = _db()
    from app.services import app_settings

    app_settings.set_setting(db, mining.AUTO_APPROVE_ENABLED_KEY, "0")
    _candidate(db, "Off Co", 90)
    result = mining.run_auto_approve(db)
    assert result["enabled"] is False
    assert result["approved"] == 0


def test_auto_approve_carries_buyer_type():
    db = _db()
    cand = _candidate(db, "Retail Co", 75)
    cand.buyer_type = "小零售商"
    db.add(cand)
    db.commit()
    mining.run_auto_approve(db)
    lead = db.query(AcquisitionLead).first()
    assert lead.lead_type == "小零售商"


# ---------------------------------------------------------------------
# ICP broadening: retailer scoring + queries
# ---------------------------------------------------------------------

def test_retailer_category_and_size_scoring():
    db = _db()
    cand = _candidate(db, "Tiny AV Shop", 0, status="", email="")
    cand.ai_fit = "likely_retailer"
    cand.ai_analysis = (
        '{"buyer_type": "retailer", "products_found": '
        '[{"model": "Logitech R500"}], "risks": ["tiny shop, sole trader"], '
        '"b2b_signals": []}'
    )
    db.add(cand)
    db.commit()
    score, breakdown = icp.score_candidate(cand, icp.DEFAULT_ICP)
    assert breakdown["category"]["value"] == 4.5
    assert breakdown["size"]["value"] == 2.5
    assert score >= 40
    assert icp.buyer_type_of_candidate(cand) == "小零售商"


def test_retailer_queries_present():
    queries = [q for _, q in icp.generate_queries(icp.DEFAULT_ICP)]
    assert any("presentation clicker shop" in q for q in queries)
    assert any("buy presentation remote store" in q for q in queries)
    assert any("kaufen Shop" in q for q in queries)
    assert any("boutique" in q for q in queries)
    assert any("distributor" in q for q in queries)


def test_align_broadens_buyer_types():
    db = _db()
    from app.services import app_settings
    import json

    old = dict(icp.DEFAULT_ICP)
    old["buyer_types"] = "不做终端零售小店"
    app_settings.set_setting(db, icp.ICP_SETTING_KEY, json.dumps(old, ensure_ascii=False))
    result = icp.align_stored_icp(db)
    assert result["changed"] is True
    assert "小零售商" in result["after"]["buyer_types"]
    assert "1-200" in result["after"]["profile"]


# ---------------------------------------------------------------------
# Signature redesign
# ---------------------------------------------------------------------

SIGNATURE = (
    "Best regards,\nAnna Yan\nSales Manager | GNKER\n"
    "RIEL TECHNOLOGY CO., LIMITED\n"
    "www.gnker.com | sales@gnker.com\nWhatsApp: +86 188 2376 3418"
)


def test_signature_in_all_templates_one_url():
    for d in acq.TEMPLATE_DEFINITIONS:
        assert d["body"].endswith(SIGNATURE), d["key"]
        assert d["body"].count("gnker.com") == 2  # site + email, one URL
        assert "http" not in d["body"]


def test_signature_verbatim_refresh_and_admin_edit_kept():
    db = _db()
    acq.ensure_templates(db)
    rows = {t.key: t for t in db.query(OutreachTemplate).all()}
    # Simulate the phase-1 live rows (previous shipped text).
    for key, prev in acq._PREVIOUS_TEMPLATE_TEXT.items():
        rows[key].body = prev["body"]
        rows[key].subject = prev["subject"]
    db.commit()
    acq.ensure_templates(db)
    for key, t in rows.items():
        db.refresh(t)
        assert t.body.endswith(SIGNATURE), key
    # An admin-edited row is never overwritten.
    rows["step1"].body = "Admin edited body"
    db.commit()
    acq.ensure_templates(db)
    db.refresh(rows["step1"])
    assert rows["step1"].body == "Admin edited body"
