"""Inquiry intake tests — POST /api/inquiries (plan A).

Covers the plan's checklist (auth, required fields, honeypot, happy
path with all four records, email dedup, OPTIONS preflight) plus the
form-encoded body, the AIO customization[] array fix, and rate limiting.
"""

import pytest

from app.database import SessionLocal
from app.models import (
    ApiToken,
    Company,
    Note,
    Opportunity,
    Person,
    User,
)
from app.models.opportunity import OpportunityStage
from app.models.platform_export import generate_api_token
from app.routers import inquiries as inquiries_router
from app.services.api_tokens import hash_token


@pytest.fixture(autouse=True)
def _clear_rate_limit_buckets():
    """The rate-limit buckets are module-level and shared by every test
    in this process (all TestClient calls come from one IP). Clear them
    per test so each test measures its own behaviour, not the file's
    running total. Production behaviour is unchanged."""
    inquiries_router._rate_buckets.clear()
    yield
    inquiries_router._rate_buckets.clear()

BASE_BODY = {
    "name": "Test Buyer",
    "company": "Test Imports Ltd",
    "email": "buyer@test-imports.example",
    "country": "Germany",
    "category": "Presentation remotes",
    "model": "K400",
    "quantity": "100",
    "configuration": "Black",
    "customization": "Laser engraved logo",
    "customization_details": "Logo on the receiver",
    "message": "Please quote 100x K400 with our logo.",
    "sourceWebsite": "https://www.gnker.com/k400",
}


@pytest.fixture()
def website_token(client):
    """A live API token (any live token can post inquiries, like collect)."""
    db = SessionLocal()
    user = db.query(User).filter(User.email == "admin@example.com").first()
    raw, digest = generate_api_token()
    token = ApiToken(
        user_id=user.id, name="website-inquiry", token_hash=digest,
        prefix=raw[:8],
    )
    db.add(token)
    db.commit()
    db.close()
    return raw


def _post(client, token, body=None, headers=None):
    hdrs = {"X-Api-Token": token} if token else {}
    if headers:
        hdrs.update(headers)
    return client.post("/api/inquiries", json=body or BASE_BODY, headers=hdrs)


def test_no_token_401(client):
    resp = client.post("/api/inquiries", json=BASE_BODY)
    assert resp.status_code == 401


def test_bad_token_401(client):
    resp = _post(client, "gnker_bogus", BASE_BODY)
    assert resp.status_code == 401


def test_missing_fields_400_lists_them(client, website_token):
    body = dict(BASE_BODY)
    del body["message"]
    del body["country"]
    resp = _post(client, website_token, body)
    assert resp.status_code == 400
    assert set(resp.json()["fields"]) == {"message", "country"}


def test_bad_email_400(client, website_token):
    body = dict(BASE_BODY, email="not-an-email")
    resp = _post(client, website_token, body)
    assert resp.status_code == 400
    assert resp.json()["fields"] == ["email"]


def test_honeypot_400_writes_nothing(client, website_token):
    body = dict(BASE_BODY, _honey="http://spam.example")
    resp = _post(client, website_token, body)
    assert resp.status_code == 400
    db = SessionLocal()
    assert db.query(Company).count() == 0
    assert db.query(Opportunity).count() == 0
    db.close()


def test_happy_path_creates_four_records(client, website_token):
    resp = _post(client, website_token)
    assert resp.status_code == 201
    body = resp.json()
    assert body["companyName"] == "Test Imports Ltd"
    db = SessionLocal()
    company = db.get(Company, body["companyId"])
    person = db.get(Person, body["personId"])
    opp = db.get(Opportunity, body["opportunityId"])
    assert company.country == "Germany"
    assert company.source == "网站"
    assert company.website == "https://www.gnker.com/k400"
    assert person.name == "Test Buyer"
    assert person.email == "buyer@test-imports.example"
    assert opp.title == "询盘 - Test Imports Ltd"
    assert opp.stage == OpportunityStage.INQUIRY
    assert "Presentation remotes" in opp.notes
    assert "K400" in opp.notes
    assert "Black" in opp.notes
    assert "100" in opp.notes
    assert "Laser engraved logo" in opp.notes
    notes = db.query(Note).filter(Note.opportunity_id == opp.id).all()
    assert len(notes) == 1
    assert "Please quote 100x K400 with our logo." in notes[0].content
    assert "configuration" in notes[0].content.lower() or "Black" in notes[0].content
    assert notes[0].company_id == company.id
    assert notes[0].person_id == person.id
    db.close()


def test_company_defaults_to_contact_name(client, website_token):
    body = dict(BASE_BODY, company="")
    resp = _post(client, website_token, body)
    assert resp.status_code == 201
    assert resp.json()["companyName"] == "Test Buyer"
    db = SessionLocal()
    assert db.query(Company).count() == 1
    db.close()


def test_same_email_reuses_company_and_person(client, website_token):
    first = _post(client, website_token)
    assert first.status_code == 201
    second = _post(client, website_token, dict(BASE_BODY, model="K500"))
    assert second.status_code == 201
    assert second.json()["companyId"] == first.json()["companyId"]
    assert second.json()["personId"] == first.json()["personId"]
    assert second.json()["opportunityId"] != first.json()["opportunityId"]
    db = SessionLocal()
    assert db.query(Company).count() == 1
    assert db.query(Person).count() == 1
    assert db.query(Opportunity).count() == 2
    db.close()


def test_same_company_name_reuses_company(client, website_token):
    _post(client, website_token)
    resp = _post(
        client, website_token,
        dict(BASE_BODY, email="other@test-imports.example", name="Second Buyer"),
    )
    assert resp.status_code == 201
    db = SessionLocal()
    assert db.query(Company).count() == 1
    assert db.query(Person).count() == 2
    db.close()


def test_form_encoded_body_and_customization_array(client, website_token):
    form = {
        "name": "Form Buyer",
        "email": "form@test-imports.example",
        "country": "France",
        "category": "All-in-one PCs",
        "message": "Need 20x Core 24.",
        "sourceWebsite": "https://www.gnker.com/core-24",
    }
    # NOTE: httpx sends data=[(k, v), ...] as a chunked raw body with no
    # Content-Type, so the endpoint (correctly) cannot parse it as a
    # form. A real browser form post always carries
    # application/x-www-form-urlencoded; send a dict (list values become
    # repeated fields) so the test exercises the real form path.
    resp = client.post(
        "/api/inquiries",
        data={**form, "customization[]": ["VESA mount", "Touch screen", "White color"]},
        headers={"X-Api-Token": website_token},
    )
    assert resp.status_code == 201
    db = SessionLocal()
    opp = db.get(Opportunity, resp.json()["opportunityId"])
    # All three checkboxes survive (the old fromEntries bug kept one).
    assert "VESA mount" in opp.notes
    assert "Touch screen" in opp.notes
    assert "White color" in opp.notes
    db.close()


def test_options_preflight_allowed_origin(client):
    resp = client.options(
        "/api/inquiries",
        headers={
            "Origin": "https://www.gnker.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "X-Api-Token, Content-Type",
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "https://www.gnker.com"


def test_options_preflight_other_origin_gets_no_cors(client):
    resp = client.options(
        "/api/inquiries",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert "access-control-allow-origin" not in resp.headers


def test_blocked_origin_post_403(client, website_token):
    resp = _post(
        client, website_token, headers={"Origin": "https://evil.example"}
    )
    assert resp.status_code == 403
    db = SessionLocal()
    assert db.query(Company).count() == 0
    db.close()


def test_rate_limit_429(client, website_token):
    for i in range(10):
        resp = _post(
            client, website_token,
            dict(BASE_BODY, email=f"buyer{i}@test-imports.example"),
        )
        assert resp.status_code == 201, resp.status_code
    resp = _post(
        client, website_token,
        dict(BASE_BODY, email="buyer10@test-imports.example"),
    )
    assert resp.status_code == 429
    db = SessionLocal()
    assert db.query(Opportunity).count() == 10
    db.close()


def test_overlong_fields_truncated_not_500(client, website_token):
    body = dict(BASE_BODY, name="x" * 500, message="y" * 20000)
    resp = _post(client, website_token, body)
    assert resp.status_code == 201
    db = SessionLocal()
    person = db.query(Person).first()
    assert len(person.name) == 255
    note = db.query(Note).first()
    assert len(note.content) <= 11000
    db.close()


def test_numeric_quantity_does_not_500(client, website_token):
    """Regression: a JSON client sending quantity as a number (5, not
    "5") used to 500 with AttributeError in _short — the live
    verification hit it. Numbers are coerced to strings."""
    body = dict(BASE_BODY, quantity=5)
    resp = _post(client, website_token, body)
    assert resp.status_code == 201, resp.text
    db = SessionLocal()
    opp = db.query(Opportunity).first()
    assert "数量：5" in (opp.notes or "")
    db.close()
