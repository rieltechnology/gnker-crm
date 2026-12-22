"""Exact-model price matching （串价回归）.

AIO series share one page slug (Prime Slim 24/27 both prime-slim).
Price tiers must match the EXACT model only: a prime-slim-27 request
never matches a prime-slim-24 tier, and the series slug prime-slim
matches nothing. No real sends (mail mocked).
"""

import pytest

from app.database import SessionLocal
from app.models import ApiToken, MailAccount, Product, User
from app.models.mail import MailProvider
from app.models.platform_export import generate_api_token
from app.models.quote_request import ExactModel, PriceTier, QuoteRequest
from app.routers import quote_requests as qr_router
from app.services import quote_requests as qr_service

BASE = {
    "company": "Berlin AV GmbH", "country": "Germany",
    "name": "Carlos Rivera", "email": "carlos@berlin-av.example",
    "whatsapp": "+49 1511 2345678", "quantity": 100,
    "source_page": "https://www.gnker.com/prime-slim",
}


@pytest.fixture(autouse=True)
def _clear_rate():
    qr_router._rate_buckets.clear()
    yield
    qr_router._rate_buckets.clear()


@pytest.fixture()
def token(client):
    db = SessionLocal()
    user = db.query(User).filter(User.email == "admin@example.com").first()
    raw, digest = generate_api_token()
    db.add(ApiToken(user_id=user.id, name="website-quote-request",
                    token_hash=digest, prefix=raw[:8]))
    db.add(MailAccount(name="Sales", email="sales@gnker.com",
                       provider=MailProvider.IMAP_SMTP, can_send=True))
    db.commit()
    db.close()
    return raw


@pytest.fixture()
def sent_mail(monkeypatch):
    calls = []

    def fake(db, account, to, cc, subject, body, body_html=None,
             in_reply_to_msg=None, quote_pdf=None, attachments=None,
             track=True):
        calls.append({"subject": subject, "body": body,
                      "quote_pdf": quote_pdf})
        return None

    monkeypatch.setattr(qr_service, "send_mail", fake)
    return calls


def _post(client, token, **over):
    body = dict(BASE, **over)
    return client.post("/api/quote-requests", json=body,
                       headers={"X-Api-Token": token})


def _tier(slug, price, min_qty=10, product_id=None):
    db = SessionLocal()
    db.add(PriceTier(product_id=product_id, product_slug=slug,
                     product_name=slug, min_qty=min_qty,
                     unit_price=price, currency="USD", is_active=True))
    db.commit()
    db.close()


def _req(slug):
    db = SessionLocal()
    req = (db.query(QuoteRequest)
           .filter(QuoteRequest.product_slug == slug).one())
    db.expunge(req)
    db.close()
    return req


def test_registry_seeds_19_exact_models(client):
    db = SessionLocal()
    models = qr_service.list_exact_models(db)
    slugs = [m.exact_slug for m in models]
    assert len(models) == 19
    assert "prime-slim-24" in slugs and "prime-slim-27" in slugs
    assert "prime-slim" not in slugs  # series slug is not a model
    assert qr_service.series_slugs(db) >= {"prime-slim", "core-home"}
    db.close()


def test_27_never_matches_24_tier(client, token, sent_mail):
    _tier("prime-slim-24", 300)
    assert _post(client, token, product_slug="prime-slim-27",
                 product_name="Prime Slim 27").status_code == 201
    req = _req("prime-slim-27")
    db = SessionLocal()
    assert qr_service.find_price_tier(db, req) is None
    qr_service.approve_request(db, db.get(QuoteRequest, req.id), None)
    db.close()
    req = _req("prime-slim-27")
    assert req.status == "approved"  # 待定价， no auto price
    assert sent_mail and "being prepared" in sent_mail[0]["body"]
    assert "300" not in sent_mail[0]["body"]


def test_series_slug_matches_nothing(client, token, sent_mail):
    _tier("prime-slim-24", 300)
    _tier("prime-slim-27", 380)
    _tier("prime-slim", 999)  # legacy/bad row must never be used
    assert _post(client, token, product_slug="prime-slim",
                 product_name="Prime Slim").status_code == 201
    req = _req("prime-slim")
    assert any("型号未精确匹配" in h for h in req.hint_list)
    db = SessionLocal()
    assert qr_service.find_price_tier(db, req) is None
    qr_service.approve_request(db, db.get(QuoteRequest, req.id), None)
    db.close()
    assert _req("prime-slim").status == "approved"
    assert all("999" not in c["body"] for c in sent_mail)


def test_exact_model_matches_own_tier(client, token, sent_mail):
    _tier("prime-slim-24", 300)
    _tier("prime-slim-27", 380)
    assert _post(client, token, product_slug="prime-slim-27",
                 product_name="Prime Slim 27").status_code == 201
    req = _req("prime-slim-27")
    db = SessionLocal()
    tier = qr_service.find_price_tier(db, req)
    assert tier is not None and float(tier.unit_price) == 380
    qr_service.approve_request(db, db.get(QuoteRequest, req.id), None)
    db.close()
    assert _req("prime-slim-27").status == "quoted"


def test_product_id_never_prices(client, token):
    """Catalogue product shared by series must not carry a price."""
    db = SessionLocal()
    product = Product(name="Prime Slim", sku="PRIME-SLIM",
                      wp_slug="prime-slim", moq=10)
    db.add(product)
    db.commit()
    pid = product.id
    db.close()
    _tier("prime-slim-24", 300, product_id=pid)
    assert _post(client, token, product_slug="prime-slim-27",
                 product_name="Prime Slim 27").status_code == 201
    req = _req("prime-slim-27")
    assert req.product_id is None  # series product not linked
    db = SessionLocal()
    assert qr_service.find_price_tier(db, req) is None
    db.close()


def test_unknown_model_goes_to_pending_pricing(client, token, sent_mail):
    _tier("k400", 12)
    assert _post(client, token, product_slug="mystery-99",
                 product_name="Mystery 99").status_code == 201
    req = _req("mystery-99")
    assert any("型号未精确匹配" in h for h in req.hint_list)
    db = SessionLocal()
    qr_service.approve_request(db, db.get(QuoteRequest, req.id), None)
    db.close()
    assert _req("mystery-99").status == "approved"


def test_settings_reject_series_and_unknown(client):
    resp = client.post("/settings/price-tables/new", data={
        "product_slug": "prime-slim", "min_qty": "10",
        "unit_price": "300", "currency": "USD",
    }, follow_redirects=False)
    assert resp.status_code == 303
    resp = client.post("/settings/price-tables/import", data={
        "csv_text": (
            "product_slug,product_name,min_qty,unit_price,currency,oem_note\n"
            "prime-slim,Prime Slim,10,300,USD,\n"
            "prime-slim-27,Prime Slim 27,10,380,USD,\n"
            "unknown-1,Unknown,10,1,USD,\n"
        ),
    }, follow_redirects=False)
    assert resp.status_code == 303
    assert "prime-slim" in resp.headers["location"]
    db = SessionLocal()
    tiers = db.query(PriceTier).all()
    assert [t.product_slug for t in tiers] == ["prime-slim-27"]
    db.close()
    page = client.get("/settings/price-tables")
    assert page.status_code == 200
    assert "prime-slim-27" in page.text and "Exact 型号" in page.text


def test_owner_can_add_and_deactivate_model(client, token):
    resp = client.post("/settings/price-tables/models/new", data={
        "exact_slug": "prime-slim-32", "display_name": "Prime Slim 32",
        "series_slug": "prime-slim", "series_name": "Prime Slim",
    }, follow_redirects=False)
    assert resp.status_code == 303
    _tier("prime-slim-32", 450)
    assert _post(client, token, product_slug="prime-slim-32",
                 product_name="Prime Slim 32").status_code == 201
    db = SessionLocal()
    req = db.query(QuoteRequest).one()
    assert qr_service.find_price_tier(db, req) is not None
    model = db.query(ExactModel).filter(
        ExactModel.exact_slug == "prime-slim-32").one()
    mid = model.id
    db.close()
    # Series slug cannot be registered as an exact model.
    resp = client.post("/settings/price-tables/models/new", data={
        "exact_slug": "prime-slim", "display_name": "Prime Slim",
    }, follow_redirects=False)
    assert resp.status_code == 303
    db = SessionLocal()
    assert db.query(ExactModel).filter(
        ExactModel.exact_slug == "prime-slim").count() == 0
    db.close()
    # Deactivate stops matching.
    client.post(f"/settings/price-tables/models/{mid}/delete",
                follow_redirects=False)
    db = SessionLocal()
    req = db.query(QuoteRequest).one()
    assert qr_service.find_price_tier(db, req) is None
    db.close()


def test_template_download_and_roundtrip(client):
    _tier("prime-slim-27", 380)
    resp = client.get("/settings/price-tables/template.csv")
    assert resp.status_code == 200
    text = resp.text
    assert "prime-slim-27,Prime Slim 27,10,380.00,USD" in text
    assert "prime-slim-24,Prime Slim 24,10,,USD" in text
    assert "\nprime-slim," not in text  # no series slug row
    assert text.count(",10,") >= 18  # MOQ 10 prefilled
    # Owner fills a price and uploads the same file back.
    filled = text.replace("k400,K400,10,,USD", "k400,K400,10,12.50,USD")
    resp = client.post("/settings/price-tables/import",
                       data={"csv_text": filled}, follow_redirects=False)
    assert resp.status_code == 303
    db = SessionLocal()
    slugs = sorted(t.product_slug for t in db.query(PriceTier).all())
    assert slugs == ["k400", "prime-slim-27", "prime-slim-27"]
    db.close()


def test_registry_auto_sync_new_pending_delisted(client):
    from app.services.product_sync import sync_products

    items = [
        {"sku": "PRIME-SLIM-24", "name": "Prime Slim 24",
         "category": "All-in-One PC", "spec": "", "wp_slug": "prime-slim"},
        {"sku": "PRIME-SLIM-32", "name": "Prime Slim 32",
         "category": "All-in-One PC", "spec": "", "wp_slug": "prime-slim"},
        {"sku": "MYSTERY-BOX", "name": "Mystery Box",
         "category": "All-in-One PC", "spec": "", "wp_slug": "mystery"},
    ]
    stats = sync_products(SessionLocal(), fetch=lambda: items)
    assert stats["exact_models"]["added"] == 1  # prime-slim-32
    assert stats["exact_models"]["pending"] == 1  # mystery-box unsure
    db = SessionLocal()
    models = {m.exact_slug: m for m in db.query(ExactModel).all()}
    assert models["prime-slim-32"].is_active
    assert models["mystery-box"].source == "auto-pending"
    assert not models["mystery-box"].is_active
    pending_id = models["mystery-box"].id
    db.close()
    # New model is in template + public dropdown API automatically.
    assert "prime-slim-32" in client.get(
        "/settings/price-tables/template.csv").text
    groups = client.get("/api/quote-models").json()["groups"]
    slugs = [m["slug"] for g in groups for m in g["models"]]
    assert "prime-slim-32" in slugs and "mystery-box" not in slugs
    # Settings page shows pending; one-click confirm activates.
    page = client.get("/settings/price-tables")
    assert "待确认型号" in page.text and "mystery-box" in page.text
    client.post(f"/settings/price-tables/models/{pending_id}/confirm",
                follow_redirects=False)
    db = SessionLocal()
    assert db.get(ExactModel, pending_id).is_active
    db.close()
    # Delist prime-slim-32: deactivated, tier kept.
    _tier("prime-slim-32", 450)
    sync_products(SessionLocal(), fetch=lambda: items[:1])
    db = SessionLocal()
    row = db.query(ExactModel).filter(
        ExactModel.exact_slug == "prime-slim-32").one()
    assert not row.is_active and row.source == "auto-delisted"
    assert db.query(PriceTier).filter(
        PriceTier.product_slug == "prime-slim-32").count() == 1
    db.close()


def test_quote_number_rl_prefix(client):
    from datetime import datetime

    from app.models import Quote
    from app.services.pipeline import _next_quote_number

    db = SessionLocal()
    year = datetime.utcnow().year
    db.add(Quote(quote_number=f"Q-{year}-001"))  # legacy kept, not counted
    db.commit()
    assert _next_quote_number(db) == f"RL-{year}-001"
    db.add(Quote(quote_number=f"RL-{year}-001"))
    db.commit()
    assert _next_quote_number(db) == f"RL-{year}-002"
    db.close()
    page = client.get("/quotes/new")
    assert f"RL-{year}-002" in page.text


def test_real_logo_wordmark_bundled():
    import base64
    import io

    from PIL import Image

    from app.services.quote_pdf import LOGO_ASPECT, _LOGO_B64_PATH, _load_logo

    assert _LOGO_B64_PATH.name == "gnker-logo-header.png.b64"
    data = _load_logo()
    assert data
    im = Image.open(io.BytesIO(data))
    assert im.size == (900, 251)
    assert abs(im.size[1] / im.size[0] - LOGO_ASPECT) < 0.01
    assert base64.b64decode(
        _LOGO_B64_PATH.read_text(encoding="ascii")) == data
