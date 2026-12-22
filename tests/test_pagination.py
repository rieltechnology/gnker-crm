"""Pagination — the shared helper and every list page (20/page default).

Covers the boundaries: first / middle / last page, out-of-range page
(clamped to the last page), empty list, single page (no pager), the
20-per-page default, and filter/search params surviving a page flip.
"""

from datetime import datetime, timedelta

from starlette.requests import Request

from app.database import SessionLocal
from app.models import (
    Company,
    MailAccount,
    MailProvider,
    Message,
    MessageDirection,
    Opportunity,
    Person,
    ProformaInvoice,
    Quote,
    Sample,
    SourcingItem,
    Task,
    WhatsappAccount,
    WhatsappMessage,
)
from app.models.document import Document, DocumentCategory
from app.models.opportunity import OpportunityStage
from app.models.task import TaskStatus
from app.routers.common import (
    Pagination,
    paginate_list,
    paginate_query,
    parse_page,
    parse_per_page,
)


def _request(path="/companies", query=""):
    scope = {
        "type": "http",
        "method": "GET",
        "scheme": "http",
        "server": ("testserver", 80),
        "path": path,
        "query_string": query.encode(),
        "headers": [],
    }
    return Request(scope)


def _seed_companies(db, n=25, prefix="Company"):
    for i in range(1, n + 1):
        db.add(Company(name=f"{prefix} {i:02d}"))
    db.commit()


def _seed_company(db, name="Acme"):
    company = Company(name=name)
    db.add(company)
    db.commit()
    db.refresh(company)
    return company


# ---- parse helpers ----


def test_parse_page():
    assert parse_page(None) == 1
    assert parse_page("") == 1
    assert parse_page("abc") == 1
    assert parse_page("0") == 1
    assert parse_page("-3") == 1
    assert parse_page(" 2 ") == 2
    assert parse_page("7") == 7


def test_parse_per_page():
    assert parse_per_page(None) == 20  # the default
    assert parse_per_page("") == 20
    assert parse_per_page("abc") == 20
    assert parse_per_page("5") == 5
    assert parse_per_page("0") == 1
    assert parse_per_page("500") == 100  # clamped


# ---- Pagination object ----


def test_page_window():
    def pages(total_pages, page):
        return Pagination([], (total_pages - 1) * 20 + 1, page, 20,
                          "/x", {}).pages

    assert pages(1, 1) == [1]
    assert pages(3, 2) == [1, 2, 3]
    assert pages(10, 1) == [1, 2, 3, 4, 5, 6, "…", 10]
    assert pages(10, 5) == [1, "…", 3, 4, 5, 6, 7, "…", 10]
    assert pages(10, 10) == [1, "…", 5, 6, 7, 8, 9, 10]


def test_pagination_flags_and_url():
    p = Pagination([], 45, 2, 20, "/companies", {"q": "Acme"})
    assert p.total == 45 and p.total_pages == 3
    assert p.has_prev and p.has_next
    assert p.prev_page == 1 and p.next_page == 3
    assert p.url(3) == "/companies?page=3&q=Acme"
    assert p.url(1) == "/companies?page=1&q=Acme"
    first = Pagination([], 45, 1, 20, "/companies", {})
    assert not first.has_prev and first.prev_page is None
    assert first.has_next and first.next_page == 2
    last = Pagination([], 45, 3, 20, "/companies", {})
    assert last.has_prev and not last.has_next and last.next_page is None


# ---- paginate_query / paginate_list ----


def test_paginate_query_boundaries():
    db = SessionLocal()
    _seed_companies(db, 45)
    base = db.query(Company).order_by(Company.id.asc())

    p1 = paginate_query(base, _request(query=""))
    assert p1.total == 45 and p1.total_pages == 3 and p1.page == 1
    assert len(p1.items) == 20 and p1.items[0].name == "Company 01"

    p2 = paginate_query(base, _request(query="page=2"))
    assert p2.page == 2 and len(p2.items) == 20
    assert p2.items[0].name == "Company 21"

    p3 = paginate_query(base, _request(query="page=3"))
    assert p3.page == 3 and len(p3.items) == 5
    assert p3.items[-1].name == "Company 45"

    # Out-of-range clamps to the last page; garbage falls back to 1.
    assert paginate_query(base, _request(query="page=99")).page == 3
    assert paginate_query(base, _request(query="page=99")).items[-1].name == "Company 45"
    assert paginate_query(base, _request(query="page=abc")).page == 1

    # per_page is honoured (and the default is 20).
    assert len(paginate_query(base, _request(query="per_page=5")).items) == 5
    assert paginate_query(base, _request(query="per_page=5")).total_pages == 9
    db.close()


def test_paginate_query_empty():
    db = SessionLocal()
    p = paginate_query(db.query(Company), _request())
    assert p.total == 0 and p.total_pages == 1 and p.items == []
    assert not p.has_prev and not p.has_next
    db.close()


def test_paginate_list():
    items = list(range(45))
    p = paginate_list(items, _request(query="page=2"))
    assert p.total == 45 and p.page == 2 and p.items == list(range(20, 40))
    assert paginate_list(items, _request(query="page=99")).items == list(range(40, 45))
    assert paginate_list([], _request()).items == []


# ---- List pages: companies / people / opportunities ----


def test_companies_pages(client):
    db = SessionLocal()
    _seed_companies(db, 25)
    db.close()

    p1 = client.get("/companies")
    assert p1.status_code == 200
    assert "Company 01" in p1.text and "Company 20" in p1.text
    assert "Company 21" not in p1.text
    assert "第 1/2 页" in p1.text and "共 25 条" in p1.text
    assert 'href="/companies?page=2"' in p1.text

    p2 = client.get("/companies", params={"page": 2})
    assert "Company 21" in p2.text and "Company 25" in p2.text
    assert "Company 20" not in p2.text
    assert "第 2/2 页" in p2.text

    # Out-of-range page lands on the last page, not an empty list.
    assert "Company 21" in client.get("/companies", params={"page": 99}).text
    assert "Company 01" in client.get("/companies", params={"page": "abc"}).text


def test_companies_filter_survives_page_flip(client):
    db = SessionLocal()
    _seed_companies(db, 25, prefix="Acme")
    db.close()
    page = client.get("/companies", params={"q": "Acme", "page": 2})
    assert "Acme 21" in page.text and "Acme 25" in page.text
    assert "Acme 20" not in page.text
    # The pager links still carry the search term.
    assert "q=Acme" in page.text


def test_people_and_opportunities_pages(client):
    db = SessionLocal()
    company = _seed_company(db)
    for i in range(1, 22):
        db.add(Person(company_id=company.id, name=f"Person {i:02d}"))
        db.add(Opportunity(company_id=company.id, title=f"Opp {i:02d}",
                           stage=OpportunityStage.INQUIRY))
    db.commit()
    db.close()

    people = client.get("/people")
    assert "Person 01" in people.text and "Person 20" in people.text
    assert "Person 21" not in people.text
    assert "Person 21" in client.get("/people", params={"page": 2}).text

    opps = client.get("/opportunities")
    assert "Opp 21" in opps.text and "Opp 02" in opps.text
    assert "Opp 01" not in opps.text  # newest first: page 1 is Opp 21..02
    assert "Opp 01" in client.get("/opportunities", params={"page": 2}).text


def test_single_page_and_empty_have_no_pager(client):
    db = SessionLocal()
    _seed_companies(db, 3)
    db.close()
    page = client.get("/companies")
    assert page.status_code == 200
    assert "上一页" not in page.text and "下一页" not in page.text
    assert "共 3 条" not in page.text  # no pager at all on one page

    db = SessionLocal()
    db.query(Company).delete()
    db.commit()
    db.close()
    empty = client.get("/companies")
    assert "上一页" not in empty.text


# ---- Quotes / samples / tasks / sourcing ----


def test_quotes_samples_tasks_sourcing_pages(client):
    db = SessionLocal()
    company = _seed_company(db)
    opp = Opportunity(company_id=company.id, title="Opp 1",
                      stage=OpportunityStage.INQUIRY)
    db.add(opp)
    db.commit()
    db.refresh(opp)
    for i in range(1, 22):
        db.add(Quote(quote_number=f"Q-2026-{i:03d}"))
        db.add(Sample(opportunity_id=opp.id, product_name=f"Sample {i:02d}"))
        db.add(Task(title=f"Task {i:02d}", status=TaskStatus.OPEN))
        db.add(SourcingItem(sku=f"SKU-{i:02d}", title=f"Item {i:02d}"))
    db.commit()
    db.close()

    quotes = client.get("/quotes")
    assert "Q-2026-021" in quotes.text and "Q-2026-002" in quotes.text
    assert "Q-2026-001" not in quotes.text
    assert "Q-2026-001" in client.get("/quotes", params={"page": 2}).text

    samples = client.get("/samples")
    assert "Sample 21" in samples.text and "Sample 01" not in samples.text
    assert "Sample 01" in client.get("/samples", params={"page": 2}).text

    tasks = client.get("/tasks")
    assert "Task 21" in tasks.text and "Task 01" not in tasks.text
    assert "Task 01" in client.get("/tasks", params={"page": 2}).text

    sourcing = client.get("/sourcing")
    assert "SKU-21" in sourcing.text and "SKU-01" not in sourcing.text
    assert "SKU-01" in client.get("/sourcing", params={"page": 2}).text


# ---- Mail ----


def _seed_mail(db, n=25):
    account = MailAccount(
        name="Sales", provider=MailProvider.IMAP_SMTP,
        email="sales@example.com", can_send=True,
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    base = datetime(2026, 11, 29, 10, 0, 0)
    for i in range(1, n + 1):
        db.add(Message(
            account_id=account.id,
            provider_id=f"INBOX:{i}",
            direction=MessageDirection.INCOMING,
            subject=f"Subject {i:02d}",
            sender="a@example.com",
            folder="INBOX",
            received_at=base + timedelta(minutes=i),
            is_read=False,
        ))
    db.commit()
    return account


def test_mail_pages(client):
    db = SessionLocal()
    _seed_mail(db, 25)
    db.close()

    p1 = client.get("/mail")
    assert p1.status_code == 200
    assert "Subject 25" in p1.text and "Subject 06" in p1.text
    assert "Subject 05" not in p1.text
    assert "第 1/2 页" in p1.text
    # Folder counts and the unread badge are computed separately —
    # paging must not shrink them.
    assert "全部标为已读（25 封未读）" in p1.text
    assert "25 封未读" in p1.text

    p2 = client.get("/mail", params={"page": 2})
    assert "Subject 05" in p2.text and "Subject 01" in p2.text
    assert "Subject 06" not in p2.text
    assert "全部标为已读（25 封未读）" in p2.text

    # The folder filter survives a page flip.
    assert "folder=INBOX" in p2.text


# ---- Document library ----


def _seed_doc(db, i):
    doc = Document(
        category=DocumentCategory.PRODUCTS,
        name=f"doc-{i:02d}.webp",
        filename=f"20261125085953_doc-{i:02d}.webp",
        path=f"products/20261125085953_doc-{i:02d}.webp",
        note="K400",
        size_bytes=100,
        uploaded_at=datetime(2026, 11, 25, 8, 59, 52) + timedelta(seconds=i),
    )
    db.add(doc)
    db.commit()
    return doc


def test_documents_pages(client):
    db = SessionLocal()
    for i in range(1, 26):
        _seed_doc(db, i)
    db.close()

    p1 = client.get("/documents")
    assert p1.status_code == 200
    assert "doc-25.webp" in p1.text and "doc-06.webp" in p1.text
    assert "doc-05.webp" not in p1.text
    assert "25 个文件" in p1.text  # total is the filtered total, not the page
    assert "第 1/2 页" in p1.text
    # The folder tree is untouched — only the file list pages.
    assert "文件夹" in p1.text

    p2 = client.get("/documents", params={"page": 2})
    assert "doc-05.webp" in p2.text and "doc-01.webp" in p2.text
    assert "doc-06.webp" not in p2.text
    assert "文件夹" in p2.text


# ---- WhatsApp ----


def test_whatsapp_pages(client):
    db = SessionLocal()
    account = WhatsappAccount(
        name="GNKER 销售", phone_number="8618046650018",
        phone_number_id="1382360731636757",
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    base = datetime(2026, 11, 29, 10, 0, 0)
    for i in range(1, 26):
        db.add(WhatsappMessage(
            account_id=account.id,
            provider_id=f"wamid-{i:02d}",
            direction=MessageDirection.INCOMING,
            wa_id=f"86138000000{i:02d}",
            body_text="你好",
            received_at=base + timedelta(minutes=i),
        ))
    db.commit()
    db.close()

    p1 = client.get("/whatsapp")
    assert p1.status_code == 200
    assert "8613800000025" in p1.text and "8613800000006" in p1.text
    assert "8613800000005" not in p1.text
    assert "第 1/2 页" in p1.text

    p2 = client.get("/whatsapp", params={"page": 2})
    assert "8613800000005" in p2.text and "8613800000001" in p2.text
    assert "8613800000006" not in p2.text


# ---- Sales docs (two lists, two page params) ----


def test_sales_docs_pages(client):
    db = SessionLocal()
    for i in range(1, 22):
        db.add(ProformaInvoice(pi_number=f"PI-2026-{i:03d}", snapshot="{}"))
    db.commit()
    db.close()

    p1 = client.get("/sales-docs")
    assert p1.status_code == 200
    assert "PI-2026-021" in p1.text and "PI-2026-002" in p1.text
    assert "PI-2026-001" not in p1.text
    assert "第 1/2 页" in p1.text

    p2 = client.get("/sales-docs", params={"pi_page": 2})
    assert "PI-2026-001" in p2.text
    assert "PI-2026-002" not in p2.text
    # The PI pager link keeps its own param name (not "page").
    assert "pi_page=1" in p2.text
