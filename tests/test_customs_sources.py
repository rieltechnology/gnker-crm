"""Free customs source registry batch 1 (2026-12-25 plan):
14 source cards, pull bookkeeping, import source refinement."""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import AcquisitionCandidate, CandidateStatus, Company
from app.services import acquisition as acq
from app.services import customs_sources as cs

_SESSIONS = []


@pytest.fixture(autouse=True)
def _close():
    yield
    while _SESSIONS:
        _SESSIONS.pop().close()


def _db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    _SESSIONS.append(s)
    return s


def test_registry_fourteen_sources_no_shipscout():
    db = _db()
    cards = cs.registry(db)
    assert len(cards) == 14
    names = [c["name"] for c in cards]
    assert "ImportYeti" in names and "TED 欧盟招标" in names
    assert not any("ShipScout" in n for n in names)
    assert not any("Volza" in n for n in names)
    for c in cards:
        assert "8471.60" in c["presenter_query"]
        assert "8471.41" in c["aio_query"]
        assert c["blind_spot"] and c["quota"] and c["url"].startswith("https://")


def test_due_and_mark_pulled():
    db = _db()
    now = datetime(2026, 12, 25)
    cards = {c["key"]: c for c in cs.registry(db, now=now)}
    assert cards["customs-importyeti"]["due"] is True   # never pulled
    assert cards["customs-ted-eu"]["due"] is False      # auto weekly
    cs.mark_pulled(db, "customs-importyeti", 4, now=now)
    cards = {c["key"]: c for c in cs.registry(db, now=now)}
    c = cards["customs-importyeti"]
    assert c["due"] is False and c["last_output_count"] == 4
    assert c["next_due_at"] == now + timedelta(days=30)
    later = {x["key"]: x for x in cs.registry(db, now=now + timedelta(days=31))}
    assert later["customs-importyeti"]["due"] is True
    with pytest.raises(ValueError):
        cs.mark_pulled(db, "customs-shipscout", 1)


def test_account_status_label_only():
    db = _db()
    cs.set_account_status(db, "customs-importdoor", "已注册（密码在保险库）")
    card = next(c for c in cs.registry(db) if c["key"] == "customs-importdoor")
    assert card["account_status"] == "已注册（密码在保险库）"


def test_import_source_refined_and_dedup():
    db = _db()
    rows = acq.parse_customs_payload(
        "Acme Distributors Inc | United States | https://acme.example\n"
        "Beta Trading LLC | United States | https://beta.example"
    )
    result = acq.confirm_customs_import(db, rows, source="customs-importyeti")
    assert result["created"] == 2
    cands = db.query(AcquisitionCandidate).all()
    assert all(c.source == "customs-importyeti" for c in cands)
    assert all(c.status == CandidateStatus.PENDING and c.score == 0 for c in cands)
    assert all("ImportYeti" in c.notes for c in cands)
    # re-import same domain/name from another source: dedup, no new rows
    again = acq.confirm_customs_import(db, rows, source="customs-zauba")
    assert again["created"] == 0 and again["skipped_candidate"] == 2
    # unknown source falls back to generic, never stamped raw
    rows2 = acq.parse_customs_payload("Gamma Co | Peru")
    acq.confirm_customs_import(db, rows2, source="evil-source")
    gamma = db.query(AcquisitionCandidate).filter_by(company_name="Gamma Co").one()
    assert gamma.source == "customs-data"


def test_import_dedup_against_company():
    db = _db()
    db.add(Company(name="Acme Distributors Inc", website="https://acme.example"))
    db.commit()
    rows = acq.parse_customs_payload(
        "Other Name Ltd | United States | https://www.acme.example/about")
    result = acq.confirm_customs_import(db, rows, source="customs-importdoor")
    assert result["created"] == 0 and result["skipped_company"] == 1


def test_normalize_source():
    assert cs.normalize_source("customs-sunat-pe") == "customs-sunat-pe"
    assert cs.normalize_source("") == "customs-data"
    assert cs.normalize_source("customs-shipscout-trial") == "customs-data"


def test_expanded_sources_and_keys():
    db = _db()
    cards = {c["key"]: c for c in cs.registry(db)}
    for key in ("customs-hmrc-uk", "customs-cid-ca", "customs-arca-ar",
                "customs-dna-uy", "customs-company-atlas", "customs-export-genius"):
        assert key in cards
        assert cs.normalize_source(key) == key
    assert "/settings/company-atlas" in cards["customs-company-atlas"]["notes"]
    assert "24/50 credits" in cards["customs-company-atlas"]["notes"]
    assert cards["customs-company-atlas"]["auto"] is True
    assert "未核实" not in cards["customs-company-atlas"]["name"]
    assert "人工" in cards["customs-export-genius"]["notes"]
    assert "50 credits" in cards["customs-company-atlas"]["quota"]
    rows = acq.parse_customs_payload("Thames AV Ltd | United Kingdom")
    acq.confirm_customs_import(db, rows, source="customs-hmrc-uk")
    cand = db.query(AcquisitionCandidate).filter_by(company_name="Thames AV Ltd").one()
    assert cand.source == "customs-hmrc-uk"


def test_auto_sources_labelled():
    db = _db()
    cards = {c["key"]: c for c in cs.registry(db)}
    assert cs.AUTO_SOURCE_KEYS == {
        "customs-hmrc-uk", "customs-cid-ca", "customs-ted-eu",
        "customs-sunat-pe", "customs-comext-eu", "customs-arca-ar",
        "customs-dna-uy", "customs-dian-co", "customs-company-atlas"}
    assert cards["customs-hmrc-uk"]["cadence_label"] == "每月（已自动月拉）"
    assert cards["customs-cid-ca"]["cadence_label"] == "每季（已自动季拉）"
    auto = [k for k, c in cards.items() if c["auto"]]
    assert sorted(auto) == sorted(cs.AUTO_SOURCE_KEYS)
    assert all(not c["auto"] for k, c in cards.items()
               if k not in cs.AUTO_SOURCE_KEYS)
