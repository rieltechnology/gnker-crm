"""Warm-up mail marking: classifier, inbox badge/toggle, sidebar count.

e-warmup pool mail shares the INBOX with real mail. It must be
labelled (and optionally hidden) so genuine replies are not buried,
and the sidebar unread badge must count real mail only.
"""

from app.database import SessionLocal
from app.models import MailAccount, MailProvider, Message, MessageDirection
from app.services.warmup_mail import (
    count_non_warmup_unread,
    is_warmup_message,
    warmup_ids,
)


def _msg(sender="", recipients="", folder="INBOX", is_read=False, **kw):
    return Message(
        sender=sender,
        recipients=recipients,
        folder=folder,
        is_read=is_read,
        direction=MessageDirection.INCOMING,
        **kw,
    )


def test_classifier_matches_pool_domains():
    assert is_warmup_message(_msg(sender="Jordan Pratt <jordan@warm-up.online>"))
    assert is_warmup_message(_msg(sender="a@seedlist-warmup.org"))
    assert is_warmup_message(_msg(sender="a@e-warmup.net"))
    assert is_warmup_message(_msg(sender="a@seedlist.info"))
    assert is_warmup_message(_msg(sender="a@huntseed.cloud"))


def test_classifier_matches_ewarmup_folder():
    assert is_warmup_message(_msg(sender="anyone@example.com", folder="E-Warmup"))


def test_classifier_covers_outgoing_pool_mail():
    m = _msg(
        sender="sales <sales@mail.gnker.com>",
        recipients="pool@warm-up.online",
        folder="Sent",
    )
    assert is_warmup_message(m)


def test_classifier_leaves_real_senders_alone():
    assert not is_warmup_message(_msg(sender="Buyer <buyer@acme.com>"))
    assert not is_warmup_message(_msg(sender="sc-noreply@google.com"))
    assert not is_warmup_message(_msg(sender="info@warmup.com"))  # heating firm
    assert not is_warmup_message(_msg(sender=""))


def test_count_non_warmup_unread():
    msgs = [
        _msg(sender="buyer@acme.com"),
        _msg(sender="pool@warm-up.online"),
        _msg(sender="buyer2@acme.com", is_read=True),
    ]
    assert count_non_warmup_unread(msgs) == 1


def _seed(db):
    account = MailAccount(
        name="Sales",
        provider=MailProvider.IMAP_SMTP,
        email="sales@mail.gnker.com",
        can_send=True,
    )
    db.add(account)
    db.commit()
    db.refresh(account)
    real = Message(
        account_id=account.id,
        sender="Buyer <buyer@acme.com>",
        recipients="sales@mail.gnker.com",
        subject="K500 quotation request",
        folder="INBOX",
        direction=MessageDirection.INCOMING,
        is_read=False,
    )
    warm = Message(
        account_id=account.id,
        sender="Jordan Pratt <jordan@warm-up.online>",
        recipients="sales@mail.gnker.com",
        subject="Quick hello",
        folder="INBOX",
        direction=MessageDirection.INCOMING,
        is_read=False,
    )
    db.add_all([real, warm])
    db.commit()
    return account.id, real.id, warm.id


def test_inbox_labels_warmup_and_offers_hide_toggle(client):
    db = SessionLocal()
    account_id, real_id, warm_id = _seed(db)
    db.close()
    resp = client.get(f"/mail?account_id={account_id}")
    assert resp.status_code == 200
    assert "预热" in resp.text
    assert "隐藏预热邮件 (1，未读 1)" in resp.text
    assert "K500 quotation request" in resp.text
    assert "Quick hello" in resp.text


def test_inbox_hide_warmup_filters_pool_mail(client):
    db = SessionLocal()
    account_id, real_id, warm_id = _seed(db)
    db.close()
    resp = client.get(f"/mail?account_id={account_id}&hide_warmup=1")
    assert resp.status_code == 200
    assert "K500 quotation request" in resp.text
    assert "Quick hello" not in resp.text
    assert "显示预热邮件 (1)" in resp.text


def test_sidebar_badge_excludes_warmup_unread(client):
    db = SessionLocal()
    _seed(db)
    db.close()
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    # Two unread in INBOX, one of them warm-up: the sidebar badge
    # counts real mail only.
    assert '<span class="nav-badge">1</span>' in resp.text
    assert '<span class="nav-badge">2</span>' not in resp.text
