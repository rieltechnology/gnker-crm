"""Commercial-audit fixes (batch C): unsubscribe terminal state, fee
admin gate, manager gates, SSRF, URL scheme, formula injection,
session expiry / login throttle, atomic claim, segments stage,
reports bounds, import size cap, inquiry idempotency.
"""

import hashlib
import hmac
import io
import time
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.database import SessionLocal
from app.main import app
from app.models import (
    AcquisitionLead,
    ApiToken,
    AuditLog,
    Company,
    ExternalLinkPlatform,
    FeeRate,
    LeadStatus,
    MailAccount,
    Opportunity,
    OutreachSequence,
    Quote,
    SequenceStatus,
    SourcingItem,
    Task,
    User,
    UserRole,
)
from app.models.engagement import Segment
from app.models.mail import MailProvider
from app.models.opportunity import OpportunityStage
from app.models.platform_export import generate_api_token
from app.routers import inquiries as inquiries_router
from app.services import acquisition as acq
from app.services.api_tokens import hash_token
from app.services.passwords import hash_password, verify_password
from app.services.sessions import (
    COOKIE_NAME,
    MAX_AGE,
    make_session_cookie,
    parse_session_cookie,
)


def _user(email, role):
    db = SessionLocal()
    u = User(email=email, password_hash=hash_password("password-123"),
             display_name=email.split("@")[0], role=role, is_active=True)
    db.add(u)
    db.commit()
    db.refresh(u)
    db.close()
    return u


def _client_for(user):
    c = TestClient(app, raise_server_exceptions=False)
    c.cookies.set(COOKIE_NAME, make_session_cookie(user.id))
    return c


def _sales_client(email="sales-c@example.com"):
    return _client_for(_user(email, UserRole.SALES))


# ---------------------------------------------------------------- 1. DEAD

def _dead_lead(db, seq_status=SequenceStatus.PAUSED, next_send_at=None):
    lead = AcquisitionLead(
        company_name="Dead Buyer", status=LeadStatus.DEAD,
        contact_email="dead@buyer.example",
    )
    db.add(lead)
    db.commit()
    db.refresh(lead)
    seq = OutreachSequence(
        lead_id=lead.id, status=seq_status, current_step=1,
        next_send_at=next_send_at,
    )
    db.add(seq)
    db.commit()
    db.refresh(seq)
    return lead, seq


def test_dead_lead_never_started_or_resumed(client):
    db = SessionLocal()
    lead, seq = _dead_lead(db)
    assert acq.start_sequences(db)["started"] == 0
    db.refresh(seq)
    assert seq.status == SequenceStatus.PAUSED
    db.close()
    resp = client.post(f"/acquisition/{lead.id}/resume", follow_redirects=False)
    assert resp.status_code == 303
    db = SessionLocal()
    seq = db.query(OutreachSequence).one()
    assert seq.status == SequenceStatus.PAUSED
    db.close()


def test_dead_lead_never_sent_by_run_outreach(client):
    from app.services import app_settings

    db = SessionLocal()
    now = datetime.utcnow()
    lead, seq = _dead_lead(db, SequenceStatus.ACTIVE, now - timedelta(hours=1))
    db.add(MailAccount(
        name="Outreach", provider=MailProvider.IMAP_SMTP,
        email="sales@mail.gnker.com", can_send=True,
        credentials_encrypted="x",
    ))
    db.commit()
    app_settings.set_setting(db, "outreach_enabled", "true")
    calls = []
    stats = acq.run_outreach(
        db, now=now,
        send_fn=lambda *a: calls.append(a) or SimpleNamespace(id=1),
    )
    assert calls == []
    assert stats["sent"] == 0
    db.refresh(seq)
    assert seq.status == SequenceStatus.PAUSED
    assert seq.pause_reason == "unsubscribed"
    assert seq.next_send_at is None
    db.close()


# ---------------------------------------------------------------- 2. fees

def test_fees_admin_only_validated_and_audited(client):
    sales = _sales_client()
    manager = _client_for(_user("mgr-c@example.com", UserRole.MANAGER))
    assert sales.get("/settings/fees").status_code == 403
    assert manager.get("/settings/fees").status_code == 403
    assert sales.post("/settings/fees/new", data={"platform": "X"}).status_code == 403
    # Out-of-range percent rejected, nothing stored.
    resp = client.post(
        "/settings/fees/new",
        data={"platform": "Etsy", "commission_pct": "101"},
        follow_redirects=False,
    )
    assert resp.status_code == 400
    resp = client.post(
        "/settings/fees/new",
        data={"platform": "Etsy", "fixed_fee": "-1"},
        follow_redirects=False,
    )
    assert resp.status_code == 400
    db = SessionLocal()
    assert db.query(FeeRate).count() == 0
    db.close()
    resp = client.post(
        "/settings/fees/new",
        data={"platform": "Etsy", "commission_pct": "6.5"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    db = SessionLocal()
    rate = db.query(FeeRate).one()
    rate_id = rate.id
    assert db.query(AuditLog).filter_by(action="fee_rate_create").count() == 1
    db.close()
    resp = client.post(
        f"/settings/fees/{rate_id}/edit",
        data={"platform": "Etsy", "commission_pct": "200"},
        follow_redirects=False,
    )
    assert resp.status_code == 400
    resp = client.post(
        f"/settings/fees/{rate_id}/edit",
        data={"platform": "Etsy", "commission_pct": "7"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    resp = client.post(f"/settings/fees/{rate_id}/delete", follow_redirects=False)
    assert resp.status_code == 303
    db = SessionLocal()
    assert db.query(FeeRate).count() == 0
    actions = {r.action for r in db.query(AuditLog).all()}
    assert {"fee_rate_create", "fee_rate_edit", "fee_rate_delete"} <= actions
    db.close()


# ---------------------------------------------------------------- 3. gates

def test_manager_gates_block_sales(client):
    sales = _sales_client()
    db = SessionLocal()
    item = SourcingItem(sku="GATE-1", title="x")
    link = ExternalLinkPlatform(name="Dir", url="https://example.com")
    db.add_all([item, link])
    db.commit()
    item_id, link_id = item.id, link.id
    db.close()
    blocked = [
        ("post", f"/sourcing/{item_id}/delete"),
        ("post", f"/sourcing/{item_id}/ai-copy/generate"),
        ("post", f"/sourcing/{item_id}/ai-copy/Amazon/approve"),
        ("delete", f"/api/sourcing/{item_id}"),
        ("post", f"/links/{link_id}/delete"),
        ("delete", f"/api/links/{link_id}"),
        ("post", "/workflows/stale-opportunity-7d/toggle"),
        ("post", "/workflows/stale-opportunity-7d/run"),
        ("post", "/acquisition/candidates/bulk"),
        ("post", "/acquisition/sequences/start"),
        ("post", "/acquisition/import/preview"),
        ("post", "/acquisition/import/confirm"),
        ("post", "/acquisition/import/customs/preview"),
        ("post", "/acquisition/import/customs/confirm"),
        ("post", "/acquisition/candidates/999/enrich"),
        ("get", "/acquisition/leads/export.csv"),
        ("get", "/trends/test"),
        ("get", "/trends?keywords=x&refresh=1"),
    ]
    for method, url in blocked:
        resp = getattr(sales, method)(url, follow_redirects=False)
        assert resp.status_code == 403, (method, url, resp.status_code)
    # Leads bulk start is manager-only too (pause/wave are not gated).
    resp = sales.post(
        "/acquisition/leads/bulk", data={"action": "start", "ids": ["1"]},
        follow_redirects=False,
    )
    assert resp.status_code == 403
    # Nothing was deleted.
    db = SessionLocal()
    assert db.get(SourcingItem, item_id) is not None
    assert db.get(ExternalLinkPlatform, link_id) is not None
    db.close()


def test_segment_delete_creator_or_manager_only(client):
    owner = _user("seg-owner@example.com", UserRole.SALES)
    other = _sales_client("seg-other@example.com")
    manager = _client_for(_user("seg-mgr@example.com", UserRole.MANAGER))
    db = SessionLocal()
    seg = Segment(name="mine", filters_json="{}", created_by=owner.id)
    db.add(seg)
    db.commit()
    seg_id = seg.id
    db.close()
    assert other.post(f"/segments/{seg_id}/delete",
                      follow_redirects=False).status_code == 403
    assert _client_for(owner).post(
        f"/segments/{seg_id}/delete", follow_redirects=False
    ).status_code == 303
    db = SessionLocal()
    seg = Segment(name="legacy", filters_json="{}", created_by=None)
    db.add(seg)
    db.commit()
    seg_id = seg.id
    db.close()
    assert other.post(f"/segments/{seg_id}/delete",
                      follow_redirects=False).status_code == 403
    assert manager.post(f"/segments/{seg_id}/delete",
                        follow_redirects=False).status_code == 303


# ---------------------------------------------------------------- 4. SSRF

def test_ssrf_blocks_private_targets():
    from app.services.og_fetch import fetch_og
    from app.services.security_guards import validate_public_http_url

    for url in (
        "http://127.0.0.1/admin",
        "http://10.0.0.5/",
        "http://172.16.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://100.64.0.1/",
        "file:///etc/passwd",
        "gopher://example.com/",
    ):
        with pytest.raises(ValueError):
            validate_public_http_url(url)
        assert fetch_og(url) == {}
    # Public literal passes validation (no fetch performed here).
    assert validate_public_http_url("https://93.184.216.34/x")


def test_ssrf_hostname_resolving_private_blocked(monkeypatch):
    import socket

    from app.services import security_guards

    monkeypatch.setattr(
        security_guards.socket, "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                          ("10.1.2.3", 443))],
    )
    with pytest.raises(ValueError):
        security_guards.validate_public_http_url("https://evil.example/x")


def test_ssrf_redirect_to_private_blocked(monkeypatch):
    import httpx

    from app.services import image_store

    class _Resp:
        status_code = 302
        headers = {"location": "http://127.0.0.1/admin"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        def iter_bytes(self, n=65536):
            yield b""

    monkeypatch.setattr(httpx, "stream", lambda *a, **k: _Resp())
    with pytest.raises(ValueError):
        image_store._download_bytes("https://93.184.216.34/img.png")


# ---------------------------------------------------------------- 5. URL scheme

def test_javascript_and_data_urls_rejected(client):
    for bad in ("javascript:alert(1)", "data:text/html;base64,PHNjcmlwdD4=",
                "//evil.example/x", "vbscript:x"):
        resp = client.post("/api/links", json={"name": "x", "url": bad})
        assert resp.status_code == 400, bad
        resp = client.post(
            "/api/sourcing",
            json={"sku": f"BAD-{abs(hash(bad)) % 9999}", "supplier_url": bad},
        )
        assert resp.status_code == 400, bad
    resp = client.post("/api/links",
                       json={"name": "ok", "url": "https://example.com/dir"})
    assert resp.status_code == 201
    resp = client.post(
        "/api/sourcing",
        json={"sku": "OK-1", "source_url": "https://example.com/p",
              "supplier_url": "https://1688.example/offer",
              "image_urls": ["javascript:alert(1)", "https://example.com/a.jpg"]},
    )
    assert resp.status_code == 201
    assert resp.json()["image_urls"] == ["https://example.com/a.jpg"]
    item_id = resp.json()["id"]
    resp = client.post(f"/api/sourcing/{item_id}/candidates",
                       json={"platform": "1688", "url": "data:text/plain,x"})
    assert resp.status_code == 400


# ---------------------------------------------------------------- 6. formula

def test_formula_injection_escaped_everywhere():
    from openpyxl import load_workbook

    from app.services import excel as excel_service
    from app.services import platform_export, trends as trends_svc

    company = SimpleNamespace(
        name="=2+2", type="+cmd", country="-x", website="@y", notes="=HYPERLINK(1)"
    )
    data = excel_service.companies_workbook([(company, None)])
    ws = load_workbook(io.BytesIO(data)).active
    values = [c.value for c in list(ws.iter_rows())[1]]
    assert values[0] == "'=2+2"
    assert all(not str(v).startswith(("=", "+", "-", "@")) for v in values if v)

    template = {"columns": [{"header": "Title"}, {"header": "Price"}],
                "sheet": "T", "platform": "Test"}
    rows = [{"Title": "=SUM(A1:A9)", "Price": 9.99},
            {"Title": "@import", "Price": "-5"}]
    csv_text = platform_export.write_csv(template, rows).decode()
    assert "'=SUM(A1:A9)" in csv_text and "'@import" in csv_text
    assert "'-5" in csv_text
    ws = load_workbook(io.BytesIO(
        platform_export.write_xlsx(template, rows))).active
    assert ws.cell(row=2, column=1).value == "'=SUM(A1:A9)"
    assert ws.cell(row=2, column=2).value == 9.99  # numbers untouched

    csv_text = trends_svc.build_csv({
        "keywords": ["=evil"], "timeline": [{"label": "2026-01", "values": [1]}],
        "related_top": [{"query": "+evil", "value": 1}],
        "related_rising": [], "regions": [],
    })
    assert "'=evil" in csv_text and "'+evil" in csv_text


# ---------------------------------------------------------------- 7. session/auth

def test_session_cookie_expiry_and_old_format():
    now = int(time.time())
    assert parse_session_cookie(make_session_cookie(7, issued_at=now)) == 7
    expired = make_session_cookie(7, issued_at=now - MAX_AGE - 10)
    assert parse_session_cookie(expired) is None
    future = make_session_cookie(7, issued_at=now + 3600)
    assert parse_session_cookie(future) is None
    # Old "<id>.<hmac>" format: deliberately invalid (re-login once).
    from app.config import settings

    old_sig = hmac.new(settings.secret_key.encode(), b"7",
                       hashlib.sha256).hexdigest()
    assert parse_session_cookie(f"7.{old_sig}") is None
    # Tampered iat breaks the signature.
    parts = make_session_cookie(7, issued_at=now).split(".")
    parts[1] = str(now - 1000)
    assert parse_session_cookie(".".join(parts)) is None


def test_login_throttle_locks_after_10_failures(client):
    _user("lockme@example.com", UserRole.SALES)
    bare = TestClient(app, raise_server_exceptions=False)
    for _ in range(10):
        resp = bare.post(
            "/login",
            data={"email": "lockme@example.com", "password": "wrong-pass"},
            follow_redirects=False,
        )
        assert resp.status_code == 401
    # Even the correct password is locked out now, with a clear message.
    resp = bare.post(
        "/login",
        data={"email": "lockme@example.com", "password": "password-123"},
        follow_redirects=False,
    )
    assert resp.status_code == 429
    assert "锁定" in resp.text


def test_session_cookie_secure_on_https_only(client):
    https = TestClient(app, base_url="https://testserver",
                       raise_server_exceptions=False)
    resp = https.post(
        "/login",
        data={"email": "admin@example.com", "password": "admin-password"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "Secure" in resp.headers.get("set-cookie", "")
    http = TestClient(app, raise_server_exceptions=False)
    resp = http.post(
        "/login",
        data={"email": "admin@example.com", "password": "admin-password"},
        follow_redirects=False,
    )
    assert "Secure" not in resp.headers.get("set-cookie", "")


def test_password_over_72_bytes_friendly_error(client):
    long_pw = "密" * 25  # 75 bytes in UTF-8
    with pytest.raises(ValueError):
        hash_password(long_pw)
    assert verify_password(long_pw, hash_password("short-pass")) is False
    resp = client.post(
        "/users/new",
        data={"email": "longpw@example.com", "password": long_pw,
              "role": "sales"},
    )
    assert resp.status_code == 400
    assert "72" in resp.text
    resp = client.post(
        "/account/password",
        data={"current_password": "admin-password", "password": long_pw,
              "password2": long_pw},
    )
    assert resp.status_code == 400
    assert "72" in resp.text


# ---------------------------------------------------------------- 8. claim

def test_claim_is_atomic_second_claim_409(client):
    a = _user("claim-a@example.com", UserRole.SALES)
    b = _user("claim-b@example.com", UserRole.SALES)
    db = SessionLocal()
    company = Company(name="Pool Co C", owner_user_id=None)
    db.add(company)
    db.commit()
    company_id = company.id
    db.close()
    resp = _client_for(a).post(
        f"/ownership/company/{company_id}/claim", follow_redirects=False)
    assert resp.status_code == 303
    # Another sales user cannot even see it (404); a manager reaches
    # the handler and the atomic UPDATE ... WHERE owner IS NULL
    # reports rowcount 0 -> 409.
    resp = _client_for(b).post(
        f"/ownership/company/{company_id}/claim", follow_redirects=False)
    assert resp.status_code in (404, 409)
    manager = _user("claim-mgr@example.com", UserRole.MANAGER)
    resp = _client_for(manager).post(
        f"/ownership/company/{company_id}/claim", follow_redirects=False)
    assert resp.status_code == 409
    db = SessionLocal()
    assert db.get(Company, company_id).owner_user_id == a.id
    db.close()


# ---------------------------------------------------------------- 9. segments/reports/import

def test_segments_stage_uses_enum_object(client):
    from app.services import segments as segments_service

    db = SessionLocal()
    company = Company(name="Stage Co")
    db.add(company)
    db.flush()
    db.add(Opportunity(company_id=company.id, title="deal",
                       stage=OpportunityStage.INQUIRY))
    db.commit()
    for stage in ("询盘", "INQUIRY"):
        rows = segments_service.resolve_companies(db, {"stage": stage})
        assert [c.name for c in rows] == ["Stage Co"], stage
    assert segments_service.resolve_companies(db, {"stage": "bogus"}) == []
    db.close()


def test_reports_expiring_bounds_and_staff_scope(client):
    from app.routers.reports import _extra_reports, _funnel_data

    today = date.today()
    db = SessionLocal()
    db.add_all([
        Quote(quote_number="Q-OLD", valid_until=today - timedelta(days=30)),
        Quote(quote_number="Q-SOON", valid_until=today + timedelta(days=2)),
        Quote(quote_number="Q-FAR", valid_until=today + timedelta(days=30)),
    ])
    db.commit()
    expiring = _funnel_data(db)["expiring_quotes"]
    assert [q["quote_number"] for q in expiring] == ["Q-SOON"]
    sales = _user("rep-sales@example.com", UserRole.SALES)
    _user("rep-other@example.com", UserRole.SALES)
    db = SessionLocal()
    sales_row = db.get(User, sales.id)
    extra = _extra_reports(db, today - timedelta(days=7), today,
                           current_user=sales_row)
    assert [r["name"] for r in extra["staff"]] == ["rep-sales"]
    db.close()
    resp = client.get("/reports")
    assert resp.status_code == 200
    assert "累计完成任务" in resp.text


def test_import_size_cap_5mb(client):
    big = b"a" * (5 * 1024 * 1024 + 1)
    resp = client.post(
        "/companies/import",
        files={"file": ("companies.xlsx", big,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert resp.status_code == 400
    assert "5MB" in resp.text
    resp = client.post(
        "/acquisition/import/preview",
        files={"file": ("leads.csv", big, "text/csv")},
    )
    assert resp.status_code == 413


# ---------------------------------------------------------------- 10. inquiries

def test_inquiry_idempotent_and_task_owner(client):
    inquiries_router._rate_buckets.clear()
    sales = _user("inq-sales@example.com", UserRole.SALES)
    db = SessionLocal()
    admin = db.query(User).filter(User.email == "admin@example.com").first()
    raw, digest = generate_api_token()
    db.add(ApiToken(user_id=admin.id, name="website", token_hash=digest,
                    prefix=raw[:8]))
    db.commit()
    db.close()
    body = {
        "name": "Buyer", "company": "Dup Imports", "email": "dup@example.com",
        "country": "Germany", "category": "Remotes", "model": "K400",
        "message": "Please quote.",
    }
    headers = {"X-Api-Token": raw}
    first = client.post("/api/inquiries", json=body, headers=headers)
    second = client.post("/api/inquiries", json=body, headers=headers)
    assert first.status_code == second.status_code == 201
    assert second.json()["opportunityId"] == first.json()["opportunityId"]
    assert second.json().get("duplicate") is True
    db = SessionLocal()
    assert db.query(Opportunity).count() == 1
    tasks = db.query(Task).all()
    assert len(tasks) == 1
    assert tasks[0].owner_user_id == sales.id
    assert tasks[0].owner == "inq-sales"
    db.close()
    # A different model is a genuinely new inquiry, not a duplicate.
    third = client.post(
        "/api/inquiries", json=dict(body, model="K500"), headers=headers)
    assert third.json()["opportunityId"] != first.json()["opportunityId"]
