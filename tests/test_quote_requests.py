"""Reviewed auto-quote tests （审核报价）.

Covers API auth/rate/honeypot/dedup/hints, approve with and without a
price tier (mail mocked — no real sends), reject, quote validity,
queue/today rendering, price-table admin + CSV import.
"""

from datetime import date, timedelta

import pytest

from app.database import SessionLocal
from app.models import (
    ApiToken,
    Company,
    MailAccount,
    Opportunity,
    Person,
    Product,
    Quote,
    Task,
    User,
    WhatsappAccount,
    WhatsappMessage,
)
from app.models.mail import MessageDirection
from app.models.opportunity import OpportunityStage
from app.models.platform_export import generate_api_token
from app.models.quote_request import PriceTier, QuoteRequest
from app.routers import quote_requests as qr_router
from app.services import quote_requests as qr_service
from app.services.api_tokens import hash_token

BASE_BODY = {
    "company": "Berlin AV GmbH",
    "country": "Germany",
    "name": "Carlos Rivera",
    "email": "carlos@berlin-av.example",
    "whatsapp": "+49 1511 2345678",
    "product_slug": "k400",
    "product_name": "K400 Wireless Presenter",
    "quantity": 500,
    "customization": "Laser engraved logo",
    "source_page": "https://www.gnker.com/k400",
}


@pytest.fixture(autouse=True)
def _clear_rate_limit_buckets():
    qr_router._rate_buckets.clear()
    yield
    qr_router._rate_buckets.clear()


@pytest.fixture()
def website_token(client):
    db = SessionLocal()
    user = db.query(User).filter(User.email == "admin@example.com").first()
    raw, digest = generate_api_token()
    db.add(ApiToken(
        user_id=user.id, name="website-quote-request",
        token_hash=digest, prefix=raw[:8],
    ))
    db.commit()
    db.close()
    return raw


@pytest.fixture()
def sent_mail(monkeypatch):
    calls = []

    def fake_send_mail(db, account, to_addrs, cc, subject, body,
                       body_html=None, in_reply_to_msg=None,
                       quote_pdf=None, attachments=None, track=True):
        calls.append({
            "from": account.email, "to": to_addrs, "subject": subject,
            "body": body, "quote_pdf": quote_pdf,
        })
        return None

    monkeypatch.setattr(qr_service, "send_mail", fake_send_mail)
    return calls


def _seed_sales_account():
    db = SessionLocal()
    from app.models.mail import MailProvider

    db.add(MailAccount(
        name="Sales", email="sales@gnker.com",
        provider=MailProvider.IMAP_SMTP, can_send=True,
    ))
    db.commit()
    db.close()


def _seed_product():
    db = SessionLocal()
    product = Product(
        name="K400 Wireless Presenter", sku="K400", wp_slug="k400",
        category="Remote", moq=10, unit="pc",
        default_price=99.99,  # must NEVER be used as an auto price
    )
    db.add(product)
    db.commit()
    db.refresh(product)
    pid = product.id
    db.close()
    return pid


def _post(client, token, body=None, headers=None):
    hdrs = {"X-Api-Token": token} if token else {}
    if headers:
        hdrs.update(headers)
    return client.post(
        "/api/quote-requests", json=body or BASE_BODY, headers=hdrs
    )


def _only_request():
    db = SessionLocal()
    req = db.query(QuoteRequest).one()
    db.expunge(req)
    db.close()
    return req


# ---- API intake ----

def test_no_token_401(client):
    assert client.post("/api/quote-requests", json=BASE_BODY).status_code == 401


def test_bad_token_401(client):
    assert _post(client, "gnker_bogus").status_code == 401


def test_honeypot_rejected(client, website_token):
    body = dict(BASE_BODY, _honey="http://spam.example")
    assert _post(client, website_token, body).status_code == 400
    db = SessionLocal()
    assert db.query(QuoteRequest).count() == 0
    db.close()


def test_missing_fields_400(client, website_token):
    resp = _post(client, website_token, {"name": "X"})
    assert resp.status_code == 400
    assert "email" in resp.json()["fields"]


def test_rate_limited(client, website_token):
    for i in range(qr_router.RATE_LIMIT_MAX):
        body = dict(BASE_BODY, email=f"buyer{i}@example.com")
        assert _post(client, website_token, body).status_code == 201
    resp = _post(client, website_token, dict(BASE_BODY, email="x@example.com"))
    assert resp.status_code == 429


def test_create_links_company_person_opportunity(client, website_token):
    _seed_product()
    resp = _post(client, website_token)
    assert resp.status_code == 201
    assert resp.json()["duplicate"] is False
    req = _only_request()
    assert req.status == "pending"
    assert req.company_id and req.person_id and req.opportunity_id
    assert req.product_id is not None
    db = SessionLocal()
    opp = db.get(Opportunity, req.opportunity_id)
    assert opp.stage == OpportunityStage.INQUIRY
    assert db.query(Company).count() == 1
    assert db.query(Person).count() == 1
    db.close()


def test_dedup_same_email_product_7_days(client, website_token):
    assert _post(client, website_token).status_code == 201
    resp = _post(client, website_token)
    assert resp.status_code == 201
    assert resp.json()["duplicate"] is True
    db = SessionLocal()
    assert db.query(QuoteRequest).count() == 1
    assert db.query(Opportunity).count() == 1
    db.close()
    # Different product is a new request.
    resp = _post(
        client, website_token,
        dict(BASE_BODY, product_slug="prime-slim",
             product_name="Prime Slim"),
    )
    assert resp.json()["duplicate"] is False


def test_hints_free_mail_and_repeat(client, website_token):
    body = dict(BASE_BODY, email="someone@gmail.com", whatsapp="")
    assert _post(client, website_token, body).status_code == 201
    req = _only_request()
    assert any("免费邮箱" in h for h in req.hint_list)
    assert any("WhatsApp" in h for h in req.hint_list)
    # Second product from same email -> repeat hint, still not rejected.
    _post(client, website_token,
          dict(body, product_slug="k500", product_name="K500"))
    db = SessionLocal()
    req2 = db.query(QuoteRequest).order_by(QuoteRequest.id.desc()).first()
    assert any("此前提交" in h for h in req2.hint_list)
    assert req2.status == "pending"
    db.close()


# ---- Approve / reject ----

def test_approve_without_price_table_never_sends_price(
    client, website_token, sent_mail
):
    _seed_product()  # default_price exists but must not be used
    _seed_sales_account()
    _post(client, website_token)
    req = _only_request()
    resp = client.post(
        f"/quote-requests/{req.id}/approve",
        data={"review_note": "ok"}, follow_redirects=False,
    )
    assert resp.status_code == 303
    db = SessionLocal()
    req = db.get(QuoteRequest, req.id)
    assert req.status == "approved"
    assert req.quote_id is not None
    quote = db.get(Quote, req.quote_id)
    # Draft: no invented price anywhere (Quote.total sums empty
    # lines to 0.0 by existing model behaviour; the line itself
    # carries no price and nothing priced is sent).
    assert quote.amount is None
    assert quote.lines[0].unit_price is None
    assert quote.lines[0].amount is None
    assert db.query(Task).filter(
        Task.title.like("%待定价%")
    ).count() == 1
    db.close()
    assert len(sent_mail) == 1
    assert sent_mail[0]["from"] == "sales@gnker.com"
    assert "approved" in sent_mail[0]["subject"].lower()
    assert "99.99" not in sent_mail[0]["body"]
    assert sent_mail[0]["quote_pdf"] is None


def test_approve_with_price_tier_generates_and_emails_quote(
    client, website_token, sent_mail
):
    pid = _seed_product()
    _seed_sales_account()
    db = SessionLocal()
    db.add_all([
        PriceTier(product_id=pid, product_slug="k400", min_qty=100,
                  unit_price="12.50", currency="USD"),
        PriceTier(product_id=pid, product_slug="k400", min_qty=500,
                  unit_price="10.00", currency="USD",
                  oem_note="Logo printing included"),
        PriceTier(product_id=pid, product_slug="k400", min_qty=1000,
                  unit_price="8.00", currency="USD"),
    ])
    db.commit()
    db.close()
    _post(client, website_token)  # quantity 500 -> 10.00 tier
    req = _only_request()
    client.post(f"/quote-requests/{req.id}/approve", data={})
    db = SessionLocal()
    req = db.get(QuoteRequest, req.id)
    assert req.status == "quoted"
    quote = db.get(Quote, req.quote_id)
    assert float(quote.total) == 5000.00
    assert quote.valid_until == date.today() + timedelta(days=15)
    assert "Logo printing included" in quote.remarks
    opp = db.get(Opportunity, req.opportunity_id)
    assert opp.stage == OpportunityStage.QUOTE_SENT
    db.close()
    assert len(sent_mail) == 1
    assert sent_mail[0]["quote_pdf"] is not None
    assert sent_mail[0]["quote_pdf"][1][:4] == b"%PDF"
    assert "5,000.00" in sent_mail[0]["body"]


def test_approve_whatsapp_notice_only_inside_window(
    client, website_token, sent_mail, monkeypatch
):
    pid = _seed_product()
    _seed_sales_account()
    db = SessionLocal()
    db.add(PriceTier(product_id=pid, product_slug="k400", min_qty=100,
                     unit_price="10.00", currency="USD"))
    account = WhatsappAccount(
        name="GNKER 销售", phone_number="8618046650018",
        phone_number_id="123", waba_id="456", is_active=True,
        credentials_encrypted="",
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    account_id = account.id
    db.close()

    sent_wa = []
    monkeypatch.setattr(
        qr_service.whatsapp_api, "send_text",
        lambda pnid, token, wa_id, text: sent_wa.append((wa_id, text)) or "wamid.1",
    )
    monkeypatch.setattr(qr_service, "access_token", lambda account: "tok")

    # Window closed (no incoming message): notice skipped + logged.
    _post(client, website_token)
    req = _only_request()
    client.post(f"/quote-requests/{req.id}/approve", data={})
    db = SessionLocal()
    req = db.get(QuoteRequest, req.id)
    assert req.whatsapp_status == "skipped: 24h window closed"
    assert sent_wa == []
    # Open the window, second request gets the notice.
    db.add(WhatsappMessage(
        account_id=account_id, direction=MessageDirection.INCOMING,
        wa_id="4915112345678", body_text="hi", status="received",
        received_at=__import__("datetime").datetime.utcnow(),
    ))
    db.commit()
    db.close()
    _post(client, website_token,
          dict(BASE_BODY, email="other@berlin-av.example"))
    db = SessionLocal()
    req2 = db.query(QuoteRequest).order_by(QuoteRequest.id.desc()).first()
    req2_id = req2.id
    db.close()
    client.post(f"/quote-requests/{req2_id}/approve", data={})
    assert len(sent_wa) == 1
    assert sent_wa[0][0] == "4915112345678"
    db = SessionLocal()
    assert db.get(QuoteRequest, req2_id).whatsapp_status == "sent"
    db.close()


def test_reject_default_no_email_and_optional_decline(
    client, website_token, sent_mail
):
    _seed_sales_account()
    _post(client, website_token)
    req = _only_request()
    client.post(f"/quote-requests/{req.id}/reject",
                data={"review_note": "同行"})
    db = SessionLocal()
    req = db.get(QuoteRequest, req.id)
    assert req.status == "rejected"
    assert "skipped" in req.email_status
    db.close()
    assert sent_mail == []

    _post(client, website_token,
          dict(BASE_BODY, email="two@berlin-av.example"))
    db = SessionLocal()
    req2 = db.query(QuoteRequest).order_by(QuoteRequest.id.desc()).first()
    req2_id = req2.id
    db.close()
    client.post(f"/quote-requests/{req2_id}/reject",
                data={"send_decline": "on"})
    assert len(sent_mail) == 1
    assert "unable to provide a quotation" in sent_mail[0]["body"]


def test_approve_twice_is_noop(client, website_token, sent_mail):
    _seed_sales_account()
    _post(client, website_token)
    req = _only_request()
    client.post(f"/quote-requests/{req.id}/approve", data={})
    client.post(f"/quote-requests/{req.id}/approve", data={})
    db = SessionLocal()
    assert db.query(Quote).count() == 1
    db.close()
    assert len(sent_mail) == 1


# ---- Queue / today / price tables ----

def test_queue_detail_and_today_card(client, website_token):
    _post(client, website_token)
    req = _only_request()
    resp = client.get("/quote-requests")
    assert resp.status_code == 200
    assert "Berlin AV GmbH" in resp.text
    assert "待审核" in resp.text
    resp = client.get(f"/quote-requests/{req.id}")
    assert resp.status_code == 200
    assert "价格表无对应档位" in resp.text
    assert "客户档案" in resp.text
    resp = client.get("/today")
    assert resp.status_code == 200
    assert "待审核报价申请" in resp.text


def test_price_table_add_csv_import_and_admin_only(client):
    resp = client.post("/settings/price-tables/new", data={
        "product_slug": "k400", "product_name": "K400",
        "min_qty": "100", "unit_price": "12.50", "currency": "USD",
        "oem_note": "Logo extra",
    }, follow_redirects=False)
    assert resp.status_code == 303
    resp = client.post("/settings/price-tables/import", data={
        "csv_text": (
            "product_slug,product_name,min_qty,unit_price,currency,oem_note\n"
            "k400,K400,500,10.00,USD,Logo included\n"
            "bad,row,xx,yy,USD,\n"
        ),
    }, follow_redirects=False)
    assert resp.status_code == 303
    db = SessionLocal()
    tiers = db.query(PriceTier).order_by(PriceTier.min_qty).all()
    assert [t.min_qty for t in tiers] == [100, 500]
    db.close()
    resp = client.get("/settings/price-tables")
    assert resp.status_code == 200
    assert "12.50" in resp.text

    # Non-admin member is refused.
    from app.models import UserRole
    from app.services.passwords import hash_password
    from app.services.sessions import COOKIE_NAME, make_session_cookie
    from fastapi.testclient import TestClient
    from app.main import app

    db = SessionLocal()
    member = User(
        email="member@example.com",
        password_hash=hash_password("member-password"),
        display_name="Member", role=UserRole.MEMBER, is_active=True,
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    member_id = member.id
    db.close()
    c = TestClient(app, raise_server_exceptions=False)
    c.cookies.set(COOKIE_NAME, make_session_cookie(member_id))
    assert c.get("/settings/price-tables").status_code == 403
