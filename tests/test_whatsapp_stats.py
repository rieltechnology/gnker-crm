"""WhatsApp batch 4 dashboard stats: Shanghai-day windows, first
response median, human/auto split, broadcast spend, honest zeros."""

from datetime import datetime, timedelta

from app.database import SessionLocal
from app.models import MessageDirection
from app.models.whatsapp import (
    WhatsappAccount,
    WhatsappBroadcast,
    WhatsappBroadcastRecipient,
    WhatsappConversation,
    WhatsappMessage,
)
from app.services import whatsapp_stats

# 2026-12-22 04:00 UTC = 12:00 Shanghai. Shanghai today starts
# 2026-12-21 16:00 UTC; the 7-day window starts 2026-12-15 16:00 UTC.
NOW = datetime(2026, 12, 22, 4, 0)


def _account(db):
    account = WhatsappAccount(
        name="GNKER 销售", phone_number="8618046650018",
        phone_number_id="1382360731636757", waba_id="1714626950188390",
        status="CONNECTED",
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    return account


def _msg(db, account, wa_id, direction, at, template_name="", is_read=True):
    msg = WhatsappMessage(
        account_id=account.id, wa_id=wa_id, direction=direction,
        body_text="hi", template_name=template_name, is_read=is_read,
        received_at=at, created_at=at,
        status="received" if direction == MessageDirection.INCOMING else "sent",
    )
    db.add(msg)
    db.commit()
    return msg


def _conv(db, account, wa_id, status, created_at, last_inbound_at=None):
    conv = WhatsappConversation(
        account_id=account.id, wa_id=wa_id, status=status,
        created_at=created_at, updated_at=created_at,
        last_inbound_at=last_inbound_at,
    )
    db.add(conv)
    db.commit()
    return conv


def test_empty_stats_are_honest_zeros():
    db = SessionLocal()
    stats = whatsapp_stats.whatsapp_stats(db, now=NOW)
    assert stats["today"] == {
        "inbound": 0, "outbound": 0, "outbound_human": 0,
        "outbound_auto": 0, "new_conversations": 0,
    }
    assert len(stats["daily"]) == 7
    assert stats["daily"][-1]["date"] == "2026-12-22"
    assert stats["first_response"]["median_label"] == "—"
    assert stats["first_response"]["sample_count"] == 0
    assert stats["broadcast"]["month_spend_usd"] == 0
    assert stats["broadcast"]["monthly_cap_usd"] == 0
    assert stats["automation_today"] == {
        "welcome": 0, "keyword": 0, "ai": 0, "handoff": 0,
        "offhours": 0,
    }
    db.close()


def test_shanghai_day_boundary_and_auto_split():
    db = SessionLocal()
    account = _account(db)
    # 23:59 Shanghai yesterday -> not today, still in 7 days.
    _msg(db, account, "49111", MessageDirection.INCOMING,
         datetime(2026, 12, 21, 15, 59))
    # 00:01 Shanghai today.
    _msg(db, account, "49111", MessageDirection.INCOMING,
         datetime(2026, 12, 21, 16, 1), is_read=False)
    _msg(db, account, "49111", MessageDirection.OUTGOING,
         datetime(2026, 12, 21, 17, 0))
    _msg(db, account, "49111", MessageDirection.OUTGOING,
         datetime(2026, 12, 21, 17, 5), template_name="auto:ai")
    # 8 Shanghai days ago -> outside the 7-day window.
    _msg(db, account, "49222", MessageDirection.INCOMING,
         datetime(2026, 12, 14, 10, 0))
    _conv(db, account, "49111", "pending",
          datetime(2026, 12, 21, 16, 1),
          last_inbound_at=datetime(2026, 12, 21, 16, 1))
    _conv(db, account, "49333", "following", datetime(2026, 12, 18, 2, 0))
    _conv(db, account, "49444", "done", datetime(2026, 12, 10, 2, 0))

    stats = whatsapp_stats.whatsapp_stats(db, now=NOW)
    assert stats["today"]["inbound"] == 1
    assert stats["today"]["outbound"] == 2
    assert stats["today"]["outbound_human"] == 1
    assert stats["today"]["outbound_auto"] == 1
    assert stats["today"]["new_conversations"] == 1
    assert stats["last7"]["inbound"] == 2
    assert stats["last7"]["new_conversations"] == 2
    assert stats["daily"][-2]["date"] == "2026-12-21"
    assert stats["daily"][-2]["inbound"] == 1
    assert stats["conversations"]["pending"] == 1
    assert stats["conversations"]["following"] == 1
    assert stats["conversations"]["done"] == 1
    # Pending since 00:01 Shanghai, now 12:00 -> overdue (>4h).
    assert stats["conversations"]["pending_overdue"] == 1
    assert stats["conversations"]["unread_total"] == 1
    db.close()


def test_first_response_median_and_average():
    db = SessionLocal()
    account = _account(db)
    base = datetime(2026, 12, 20, 2, 0)  # within 7 days
    for wa_id, reply_after_min in (("491", 10), ("492", 30), ("493", 110)):
        _msg(db, account, wa_id, MessageDirection.INCOMING, base)
        _msg(db, account, wa_id, MessageDirection.OUTGOING,
             base + timedelta(minutes=reply_after_min))
    # Never answered: contributes nothing.
    _msg(db, account, "494", MessageDirection.INCOMING, base)
    # Answered but first inbound outside 7 days: excluded.
    old = datetime(2026, 12, 10, 2, 0)
    _msg(db, account, "495", MessageDirection.INCOMING, old)
    _msg(db, account, "495", MessageDirection.OUTGOING,
         old + timedelta(minutes=5))

    stats = whatsapp_stats.whatsapp_stats(db, now=NOW)
    fr = stats["first_response"]
    assert fr["sample_count"] == 3
    assert fr["median_minutes"] == 30
    assert fr["average_minutes"] == 50
    assert fr["median_label"] == "30 分钟"
    db.close()


def test_broadcast_spend_and_template_counts():
    db = SessionLocal()
    account = _account(db)
    broadcast = WhatsappBroadcast(
        account_id=account.id, template_name="gnker_follow_up",
        template_category="UTILITY", status="done",
    )
    db.add(broadcast)
    db.commit()
    db.refresh(broadcast)
    for wa_id, status, price, sent_at in (
        ("491", "sent", 0.055, datetime(2026, 12, 20, 2, 0)),
        ("492", "delivered", 0.055, datetime(2026, 12, 20, 2, 0)),
        ("493", "read", 0.022, datetime(2026, 12, 20, 2, 0)),
        ("494", "failed", 0.055, datetime(2026, 12, 20, 2, 0)),
        ("495", "read", 0.055, datetime(2026, 11, 20, 2, 0)),  # last month
    ):
        db.add(WhatsappBroadcastRecipient(
            broadcast_id=broadcast.id, wa_id=wa_id, status=status,
            unit_price_usd=price, sent_at=sent_at,
        ))
    db.commit()

    stats = whatsapp_stats.whatsapp_stats(db, now=NOW)
    bc = stats["broadcast"]
    assert bc["month_spend_usd"] == round(0.055 + 0.055 + 0.022, 4)
    assert bc["template_sent"] == 1
    assert bc["template_delivered"] == 1
    assert bc["template_read"] == 1
    assert bc["cap_remaining_usd"] == round(0 - bc["month_spend_usd"], 4)
    db.close()


def test_stats_page_and_today_card(client):
    db = SessionLocal()
    account = _account(db)
    _msg(db, account, "49111", MessageDirection.INCOMING,
         datetime.utcnow(), is_read=False)
    db.close()

    resp = client.get("/whatsapp/stats")
    assert resp.status_code == 200
    assert "WhatsApp 数据" in resp.text
    assert "近 7 天" in resp.text

    resp = client.get("/today")
    assert resp.status_code == 200
    assert "WhatsApp" in resp.text
    assert "今日入站" in resp.text
    assert "/whatsapp/stats" in resp.text
