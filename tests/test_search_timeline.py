"""Global search + company timeline mail matching.

Search covers companies, people, opportunities, quotes, samples,
and mail (warmup excluded). The company timeline merges mail
matched at sync time with read-time matches by contact email and
company domain, deduped, warmup excluded.
"""

from datetime import datetime

from app.database import SessionLocal
from app.models import Company, MailAccount, Message, Opportunity, Person, Quote
from app.models.mail import MailProvider, MessageDirection
from app.routers.companies import _company_mail_events, _timeline
from app.routers.search import search_all


def _fixtures(db):
    company = Company(name="Acme Trading", website="https://www.acme.test")
    db.add(company)
    db.commit()
    db.refresh(company)
    person = Person(company_id=company.id, name="Daniel Buyer", email="daniel@acme.test")
    db.add(person)
    opp = Opportunity(company_id=company.id, title="K500 wholesale inquiry")
    db.add(opp)
    db.commit()
    db.refresh(opp)
    quote = Quote(opportunity_id=opp.id, quote_number="Q-2026-777", amount=500.0)
    db.add(quote)
    account = MailAccount(name="sales", provider=MailProvider.IMAP_SMTP, email="sales@gnker.com")
    db.add(account)
    db.commit()
    db.refresh(account)
    return company, person, opp, quote, account


def _message(db, account, subject, sender, recipients="sales@gnker.com", company_id=None, folder="INBOX"):
    msg = Message(
        account_id=account.id,
        subject=subject,
        sender=sender,
        recipients=recipients,
        folder=folder,
        direction=MessageDirection.INCOMING,
        company_id=company_id,
        received_at=datetime.utcnow(),
    )
    db.add(msg)
    db.commit()
    db.refresh(msg)
    return msg


def test_search_finds_each_group():
    db = SessionLocal()
    company, person, opp, quote, account = _fixtures(db)
    _message(db, account, "K500 pricing question", "daniel@acme.test")

    groups = search_all(db, "acme")
    assert [c["label"] for c in groups["companies"]] == ["Acme Trading"]
    assert groups["people"][0]["label"] == "Daniel Buyer"

    groups = search_all(db, "K500")
    assert groups["opportunities"][0]["url"] == f"/opportunities/{opp.id}"
    assert groups["messages"][0]["label"] == "K500 pricing question"

    groups = search_all(db, "Q-2026-777")
    assert groups["quotes"][0]["url"] == f"/quotes/{quote.id}"
    db.close()


def test_search_excludes_warmup_and_short_queries():
    db = SessionLocal()
    company, person, opp, quote, account = _fixtures(db)
    _message(db, account, "K500 warmup seed", "seed@warm-up.online", folder="E-Warmup")
    groups = search_all(db, "K500")
    assert groups["messages"] == []
    assert search_all(db, "K")["companies"] == []
    db.close()


def test_timeline_mail_matching_by_email_and_domain():
    db = SessionLocal()
    company, person, opp, quote, account = _fixtures(db)
    by_email = _message(db, account, "Re: K500", "daniel@acme.test")
    by_domain = _message(db, account, "Catalog request", "Purchasing <buy@acme.test>")
    by_sync = _message(db, account, "Synced match", "other@elsewhere.test", company_id=company.id)
    _message(db, account, "Unrelated", "someone@random.test")
    _message(db, account, "Warmup noise", "daniel@acme.test", folder="E-Warmup")

    events = _company_mail_events(db, company)
    urls = {e["url"] for e in events}
    assert urls == {f"/mail/{by_email.id}", f"/mail/{by_domain.id}", f"/mail/{by_sync.id}"}
    assert all(e["kind"] == "邮件" for e in events)

    timeline = _timeline(db, company, [opp], [quote], [])
    kinds = [e["kind"] for e in timeline]
    assert "邮件" in kinds and "商机新建" in kinds and "报价" in kinds
    db.close()


def test_search_page_renders(client):
    db = SessionLocal()
    _fixtures(db)
    db.close()
    resp = client.get("/search?q=acme")
    assert resp.status_code == 200
    assert "Acme Trading" in resp.text
    assert "Daniel Buyer" in resp.text
