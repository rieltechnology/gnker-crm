"""WhatsApp acquisition 7 (owner 2026-12-28): number pre-check,
warm-up ramp, A/B scripts + variables, buyer-timezone window,
AI intent grading, circuit breaker, candidate harvest."""

from datetime import datetime, timedelta

from app.database import SessionLocal
from app.models import Notification
from app.models.acquisition import AcquisitionCandidate
from app.models.whatsapp_qr import WhatsappQrAccount, WhatsappQrOutreach
from app.services import whatsapp_qr, whatsapp_qr_outreach as outreach


class FakeGateway:
    def __init__(self, check="valid", send_ok=True, send_data=None):
        self.check = check
        self.send_ok = send_ok
        self.send_data = send_data or {"provider_id": "x"}
        self.sent = []
        self.logged_out = []

    def check_number(self, to, account_id=None):
        return self.check, ""

    def send_text(self, to, text, account_id=None):
        self.sent.append((to, text, account_id))
        return self.send_ok, self.send_data

    def logout(self, account_id=None):
        self.logged_out.append(account_id)
        return True, {}


def _account(db, phone="8613900000001", label="小号A", **kw):
    acc = WhatsappQrAccount(
        label=label, phone=phone, enabled=True,
        risk_confirmed_at="x", **kw,
    )
    db.add(acc)
    db.commit()
    db.refresh(acc)
    return acc


def _mock_translate(monkeypatch):
    monkeypatch.setattr(
        "app.services.translation.translate_chat_text",
        lambda db, text, target, context=None: f"[{target}] {text[:20]}",
    )


# 1. Number pre-check ------------------------------------------------

def test_precheck_invalid_never_enqueues(client, monkeypatch):
    _mock_translate(monkeypatch)
    db = SessionLocal()
    _account(db)
    row, err = outreach.enqueue(
        db, peer_phone="4915112345678", company_name="Berlin AV",
        gateway=FakeGateway(check="invalid"),
    )
    assert row is None and "未注册" in err
    assert db.query(WhatsappQrOutreach).count() == 0
    row, err = outreach.enqueue(
        db, peer_phone="4915112345678", company_name="Berlin AV",
        gateway=FakeGateway(check="valid"),
    )
    assert not err and row.number_check == "valid" and row.checked_at
    db.close()


def test_precheck_unknown_enqueues_and_recheck_exits(client, monkeypatch):
    _mock_translate(monkeypatch)
    db = SessionLocal()
    _account(db)
    row, err = outreach.enqueue(
        db, peer_phone="33612345678", gateway=FakeGateway(check="unknown"),
    )
    assert not err and row.number_check == "unknown"
    state, _msg = outreach.recheck_number(
        db, row, FakeGateway(check="invalid"))
    assert state == "invalid" and row.status == "invalid"
    db.close()


# 2. Warm-up ramp -----------------------------------------------------

def test_warmup_ramp_5_to_30_over_7_days(client):
    db = SessionLocal()
    now = datetime(2026, 12, 28, 12, 0)
    acc = _account(db, first_connected_at=now)
    assert whatsapp_qr.daily_limit_for(acc, now=now) == 5
    assert whatsapp_qr.daily_limit_for(
        acc, now=now + timedelta(days=3)) == 16
    assert whatsapp_qr.daily_limit_for(
        acc, now=now + timedelta(days=6)) == 30
    assert whatsapp_qr.daily_limit_for(
        acc, now=now + timedelta(days=30)) == 30
    assert whatsapp_qr.warmup_day(acc, now=now) == 1
    db.close()


def test_pick_account_respects_warmup_cap(client, monkeypatch):
    _mock_translate(monkeypatch)
    db = SessionLocal()
    fresh = _account(db, first_connected_at=datetime.utcnow())
    mature = _account(
        db, phone="8613900000002", label="小号B",
        first_connected_at=datetime.utcnow() - timedelta(days=30),
    )
    # Fresh account already sent its 5 today (outgoing messages).
    from app.models.whatsapp_qr import (
        WhatsappQrConversation, WhatsappQrMessage,
    )
    conv = WhatsappQrConversation(
        account_id=fresh.id, peer_phone="4915100000000")
    db.add(conv)
    db.flush()
    for _ in range(5):
        db.add(WhatsappQrMessage(
            conversation_id=conv.id, direction="outgoing",
            body_text="hi", status="sent"))
    db.commit()
    assert outreach.pick_account(db).id == mature.id
    db.close()


# 3. A/B + variables --------------------------------------------------

def test_ab_variant_stable_and_variables_filled(client, monkeypatch):
    _mock_translate(monkeypatch)
    db = SessionLocal()
    _account(db)
    assert outreach.variant_for("4915112345678") == \
        outreach.variant_for("+49 151 12345678")
    row, err = outreach.enqueue(
        db, peer_phone="4915112345678", company_name="Berlin AV GmbH",
        product_name="K400 演示器", variant="B",
        gateway=FakeGateway(),
    )
    assert not err and row.variant == "B"
    assert "Berlin AV GmbH" in row.body_zh
    assert "K400 演示器" in row.body_zh
    assert "{company}" not in row.body_zh
    assert "{product}" not in row.body_zh
    # A/B stats
    row.status = "replied"
    db.commit()
    stats = outreach.stats(db)
    bucket = stats["per_variant"]["presenter_intro·B"]
    assert bucket == {"sent": 1, "replied": 1, "reply_rate": 100.0}
    db.close()


# 4. Buyer timezone window -------------------------------------------

def test_buyer_window_night_queues(client, monkeypatch):
    # 2026-12-28 is a Monday; 02:00 UTC = 03:00 Berlin (night).
    after, tz = outreach.buyer_send_window(
        "4915112345678", now_utc=datetime(2026, 12, 28, 2, 0))
    assert tz == "Europe/Berlin"
    assert after == datetime(2026, 12, 28, 8, 0)  # 09:00 Berlin
    # 10:00 UTC = 11:00 Berlin, inside window.
    after, _tz = outreach.buyer_send_window(
        "4915112345678", now_utc=datetime(2026, 12, 28, 10, 0))
    assert after is None


def test_approve_defers_at_buyer_night(client, monkeypatch):
    _mock_translate(monkeypatch)
    db = SessionLocal()
    _account(db)
    row, err = outreach.enqueue(
        db, peer_phone="4915112345678", gateway=FakeGateway())
    assert not err
    monkeypatch.setattr(
        outreach, "buyer_send_window",
        lambda phone, country="", now_utc=None: (
            datetime.utcnow() + timedelta(hours=5), "Europe/Berlin"),
    )
    ok, msg = outreach.approve_and_send(db, row, FakeGateway())
    assert not ok and "排队" in msg and row.status == "pending"
    assert row.scheduled_after is not None
    db.close()


# 5. Intent grading ---------------------------------------------------

def test_reply_intent_high_notifies_and_today(client, monkeypatch):
    _mock_translate(monkeypatch)
    monkeypatch.setattr(
        "app.services.ai_chain.is_configured", lambda db=None: False)
    db = SessionLocal()
    acc = _account(db)
    row, err = outreach.enqueue(
        db, peer_phone="4915112345678", company_name="Berlin AV GmbH",
        gateway=FakeGateway())
    assert not err
    row.status = "sent"
    row.sent_at = datetime.utcnow() - timedelta(hours=2)
    db.commit()
    out = outreach.handle_reply(
        db, acc.id, "4915112345678",
        "Please send price list and MOQ for 500 pcs, sample possible?")
    assert out.intent_level == "high"
    assert out.opportunity_id
    assert outreach.high_intent_recent(db)[0].id == out.id
    notes = db.query(Notification).filter(
        Notification.kind == "waqr_high_intent").all()
    assert len(notes) == 1
    db.close()


def test_intent_low_refusal(client, monkeypatch):
    monkeypatch.setattr(
        "app.services.ai_chain.is_configured", lambda db=None: False)
    db = SessionLocal()
    level, _reason = outreach.grade_intent(db, "Not interested, thanks")
    assert level == "low"
    db.close()


# 6. Circuit breaker --------------------------------------------------

def test_circuit_break_moves_queue_and_notifies(client, monkeypatch):
    _mock_translate(monkeypatch)
    db = SessionLocal()
    a = _account(db)
    b = _account(db, phone="8613900000002", label="小号B")
    row, err = outreach.enqueue(
        db, peer_phone="4915112345678", gateway=FakeGateway())
    assert not err
    row.account_id = a.id
    db.commit()
    gw = FakeGateway()
    result = outreach.circuit_break(db, a, "网关断开代码 403", gateway=gw)
    db.refresh(a)
    db.refresh(row)
    assert a.enabled is False and a.circuit_state == "broken"
    assert result["moved"] == 1 and row.account_id == b.id
    assert gw.logged_out == [a.id]
    assert db.query(Notification).filter(
        Notification.kind == "waqr_circuit").count() == 1
    # Broken account never picked again.
    assert outreach.pick_account(db).id == b.id
    db.close()


def test_ban_like_send_failure_trips_circuit(client, monkeypatch):
    _mock_translate(monkeypatch)
    monkeypatch.setattr(
        outreach, "buyer_send_window",
        lambda phone, country="", now_utc=None: (None, "Europe/Berlin"),
    )
    db = SessionLocal()
    a = _account(db)
    _account(db, phone="8613900000002", label="小号B")
    row, err = outreach.enqueue(
        db, peer_phone="4915112345678", gateway=FakeGateway())
    assert not err
    row.account_id = a.id
    db.commit()
    gw = FakeGateway(send_ok=False, send_data="403 forbidden")
    ok, msg = outreach.approve_and_send(db, row, gw)
    assert not ok and "熔断" in msg
    db.refresh(a)
    assert a.circuit_state == "broken" and a.enabled is False
    db.close()


# 7. Candidate harvest ------------------------------------------------

def test_extract_whatsapp_numbers_only_published_links():
    html = """
    <a href="https://wa.me/4915112345678?text=hi">WhatsApp</a>
    <a href="https://api.whatsapp.com/send?phone=33612345678">chat</a>
    <p>Call us: +44 20 7946 0958</p>
    """
    assert outreach.extract_whatsapp_numbers(html) == [
        "4915112345678", "33612345678"]


def test_harvest_candidate_stores_and_enqueues(client, monkeypatch):
    _mock_translate(monkeypatch)
    db = SessionLocal()
    _account(db)
    cand = AcquisitionCandidate(
        company_name="Berlin AV GmbH", website="berlin-av.example",
        country="Germany", status="pending",
    )
    db.add(cand)
    db.commit()
    phone, err = outreach.harvest_candidate_whatsapp(
        db, cand,
        fetch=lambda url: '<a href="https://wa.me/4915112345678">wa</a>',
    )
    assert not err and phone == "4915112345678"
    assert cand.whatsapp_phone == phone
    assert cand.whatsapp_source == "website"
    row, err = outreach.enqueue(
        db, peer_phone=cand.whatsapp_phone,
        company_name=cand.company_name, candidate_id=cand.id,
        country=cand.country, gateway=FakeGateway(),
    )
    assert not err and row.candidate_id == cand.id
    assert row.buyer_timezone == "Europe/Berlin"
    # No published link -> honest none, never guessed.
    cand2 = AcquisitionCandidate(
        company_name="No WA Ltd", website="nowa.example",
        status="pending",
    )
    db.add(cand2)
    db.commit()
    phone, err = outreach.harvest_candidate_whatsapp(
        db, cand2, fetch=lambda url: "<p>phone +49 30 123456</p>")
    assert phone == "" and err
    assert cand2.whatsapp_source == "website_none"
    db.close()


def test_gateway_check_endpoint_shape():
    import pathlib
    src = pathlib.Path(
        "gateway/whatsapp-qr/index.mjs").read_text(encoding="utf-8")
    assert "onWhatsApp" in src and "'/check'" in src
    assert "disconnect_code" in src
    assert "/broadcast" not in src
