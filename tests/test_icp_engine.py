"""ICP acquisition engine: query generation, scoring, pipeline,
outreach guardrails, MX fallback, bulk review actions."""

from datetime import datetime, timedelta

from app.database import SessionLocal
from app.models import (
    AcquisitionCandidate,
    AcquisitionLead,
    CandidateStatus,
    OutreachSend,
    OutreachSequence,
    SequenceStatus,
)
from app.services import acquisition as acq
from app.services import icp


def _candidate(**kw):
    defaults = dict(
        company_name="Acme AV",
        website="https://acme-av.example",
        country="United States",
        city="",
        source_query="test",
        snippet="Wholesale distributor of presentation clickers",
        score=5,
        status=CandidateStatus.PENDING,
        discovered_at=datetime.utcnow(),
        notes="",
    )
    defaults.update(kw)
    return AcquisitionCandidate(**defaults)


def test_generate_queries_tier1_first_with_local_variants():
    queries = icp.generate_queries(icp.DEFAULT_ICP)
    countries = [c for c, _ in queries]
    assert countries[0] == "United States"
    texts = " ".join(q for _, q in queries)
    assert "Großhandel" in texts  # German local variant
    assert "télécommande" in texts  # French local variant
    # Tier-2 countries come after all tier-1 rounds.
    first_tier2 = countries.index("Spain")
    assert all(
        c in icp.DEFAULT_ICP["tier1_countries"] for c in countries[:first_tier2]
    )


def test_tier_of_aliases():
    assert icp.tier_of("USA", icp.DEFAULT_ICP) == 1
    assert icp.tier_of("UK", icp.DEFAULT_ICP) == 1
    assert icp.tier_of("Spain", icp.DEFAULT_ICP) == 2
    assert icp.tier_of("Norway", icp.DEFAULT_ICP) == 0


def test_scoring_orders_evidence():
    strong = _candidate(
        ai_fit="likely_distributor", ai_score=90,
        ai_screened_at=datetime.utcnow(), ai_pages_checked=4,
        ai_analysis='{"products_found": [{"model": "R400"}], "b2b_signals": ["trade pricing"]}',
        enrich_status="verified", enrich_email="buyer@acme-av.example",
        enrich_source="site",
        notes="ImportYeti import record 8471.60",
    )
    weak = _candidate(country="Norway", snippet="some blog")
    s_strong, bd = icp.score_candidate(strong, icp.DEFAULT_ICP)
    s_weak, _ = icp.score_candidate(weak, icp.DEFAULT_ICP)
    assert s_strong > 80
    assert s_weak < 20
    assert bd["email"]["value"] == 5.0
    assert bd["_tier"]["tier"] == 1


def test_scoring_email_ladder():
    base = dict(ai_fit="likely_distributor", ai_screened_at=datetime.utcnow())
    verified_named = _candidate(enrich_status="verified",
                                enrich_email="anna@x.example", **base)
    mx_generic = _candidate(enrich_status="mx_ok",
                            enrich_email="info@x.example", **base)
    none = _candidate(**base)
    s1, _ = icp.score_candidate(verified_named, icp.DEFAULT_ICP)
    s2, _ = icp.score_candidate(mx_generic, icp.DEFAULT_ICP)
    s3, _ = icp.score_candidate(none, icp.DEFAULT_ICP)
    assert s1 > s2 > s3


def test_mx_accepts_mail():
    from app.services.enrichment import mx_accepts_mail

    class FakeResolver:
        def resolve(self, name, rdtype):
            if rdtype == "MX":
                class R:
                    exchange = "mail.example.com."
                return [R()]
            raise Exception("nope")

    out = mx_accepts_mail("a@example.com", resolver=FakeResolver())
    assert out["mx"] is True

    class DeadResolver:
        def resolve(self, name, rdtype):
            raise Exception("nxdomain")

    out = mx_accepts_mail("a@nope.invalid", resolver=DeadResolver())
    assert out["mx"] is False
    assert mx_accepts_mail("bad")["mx"] is False


def test_sequence_starts_paused_and_outreach_gate():
    db = SessionLocal()
    lead = AcquisitionLead(company_name="Gate Co", contact_email="a@gate.example",
                           status="new")
    db.add(lead)
    db.commit()
    seq = acq.start_sequence(db, lead)
    assert seq.status == SequenceStatus.PAUSED
    assert seq.next_send_at is None
    # Switch off by default: nothing sends even if active+due.
    seq.status = SequenceStatus.ACTIVE
    seq.next_send_at = datetime.utcnow() - timedelta(hours=1)
    db.add(seq)
    db.commit()
    sent = []
    stats = acq.run_outreach(
        db, send_fn=lambda *a, **k: sent.append(1) or type("M", (), {"id": 1})()
    )
    assert stats.get("disabled") == 1
    assert sent == []
    db.close()


def test_outreach_daily_cap_and_stagger():
    db = SessionLocal()
    from app.services import app_settings

    app_settings.set_setting(db, "outreach_enabled", "true")
    app_settings.set_setting(db, "outreach_daily_cap", "2")
    from app.models import MailAccount
    from app.models.mail import MailProvider

    db.add(MailAccount(name="Outreach", provider=MailProvider.IMAP_SMTP,
                       email="sales@mail.gnker.com", can_send=True,
                       credentials_encrypted="x"))
    db.commit()
    leads = []
    for i in range(5):
        lead = AcquisitionLead(company_name=f"Cap {i}",
                               contact_email=f"a{i}@cap.example", status="new")
        db.add(lead)
        db.commit()
        acq.start_sequence(db, lead)
        leads.append(lead)
    out = acq.start_sequences(db)
    assert out["started"] == 5
    seqs = db.query(OutreachSequence).order_by(OutreachSequence.id).all()
    days = [s.next_send_at.date() for s in seqs]
    assert days[0] == days[1] < days[2] == days[3] < days[4]
    # Make all due now: cap must stop after 2 sends.
    for s in seqs:
        s.next_send_at = datetime.utcnow() - timedelta(minutes=5)
        db.add(s)
    db.commit()
    sent = []
    stats = acq.run_outreach(
        db, send_fn=lambda *a, **k: sent.append(1) or type("M", (), {"id": 1})()
    )
    assert stats["sent"] == 2
    assert len(sent) == 2
    assert db.query(OutreachSend).filter(OutreachSend.status == "sent").count() == 2
    db.close()


def test_pipeline_auto_rejects_misfits_and_rescores():
    db = SessionLocal()
    bad = _candidate(
        country="Norway", ai_fit="not_fit", ai_score=5,
        ai_screened_at=datetime.utcnow(), snippet="unrelated blog",
    )
    good = _candidate(
        ai_fit="likely_distributor", ai_score=85,
        ai_screened_at=datetime.utcnow(),
        enrich_status="verified", enrich_email="buyer@acme-av.example",
        enrich_source="site",
    )
    db.add_all([bad, good])
    db.commit()
    stats = icp.run_pipeline(db)
    db.refresh(bad)
    db.refresh(good)
    assert bad.status == CandidateStatus.REJECTED
    assert "ICP 自动驳回" in bad.notes
    assert good.status == CandidateStatus.PENDING
    assert good.icp_score > bad.icp_score
    assert stats["auto_rejected"] == 1
    db.close()


def test_bulk_restore_and_approve_high(client):
    db = SessionLocal()
    rejected = _candidate(status=CandidateStatus.REJECTED)
    high = _candidate(icp_score=85, ai_fit="likely_distributor",
                      ai_screened_at=datetime.utcnow())
    db.add_all([rejected, high])
    db.commit()
    rid, hid = rejected.id, high.id
    db.close()
    r = client.post(
        "/acquisition/candidates/bulk",
        data={"action": "restore", "ids": str(rid)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    db = SessionLocal()
    assert db.get(AcquisitionCandidate, rid).status == CandidateStatus.PENDING
    db.close()
    r = client.post(
        "/acquisition/candidates/bulk",
        data={"rule": "approve_high"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    db = SessionLocal()
    assert db.get(AcquisitionCandidate, hid).status == CandidateStatus.IMPORTED
    lead = db.query(AcquisitionLead).filter(
        AcquisitionLead.company_name == "Acme AV"
    ).first()
    assert lead is not None
    db.close()


def test_legacy_template_refresh():
    db = SessionLocal()
    from app.models import OutreachTemplate

    db.add(OutreachTemplate(
        key="step1", step=1,
        subject="Wireless presentation remotes & all-in-one PCs — OEM/ODM supply from GNKER",
        body="old body", delay_days=0, is_active=True,
    ))
    db.add(OutreachTemplate(
        key="step2", step=2, subject="My own subject", body="edited",
        delay_days=4, is_active=True,
    ))
    db.commit()
    rows = {t.key: t for t in acq.ensure_templates(db)}
    assert rows["step1"].subject.startswith("Wholesale inquiry:")
    assert "Anna Yan" in rows["step1"].body
    assert rows["step2"].subject == "My own subject"  # edited row untouched
    db.close()
