"""Official WhatsApp (180 Cloud API) composer upgrade: emoji panel,
image sending via Meta media, two-way professional AI translation.
24h window / template / broadcast / automation red lines unchanged.
"""

import json
from datetime import datetime, timedelta

from app.database import SessionLocal
from app.models import MessageDirection, WhatsappAccount, WhatsappMessage
from app.services import whatsapp_api
from app.services.crypto import encrypt_str

WA_ID = "4915112345678"  # German buyer
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _seed(db, *, window_open=True):
    account = WhatsappAccount(
        name="GNKER 销售", phone_number="8618046650018",
        phone_number_id="123456789012345", waba_id="987654321098765",
        display_name="Rieltech", name_status="APPROVED",
        status="CONNECTED",
    )
    db.add(account)
    db.flush()
    account.credentials_encrypted = encrypt_str(
        json.dumps({"access_token": "test-token"})
    )
    db.add(WhatsappMessage(
        account_id=account.id, wa_id=WA_ID, customer_name="Carlos",
        direction=MessageDirection.INCOMING, msg_type="text",
        body_text="Guten Tag, wie hoch ist die Mindestbestellmenge?",
        received_at=datetime.utcnow() - (
            timedelta(hours=1) if window_open else timedelta(hours=30)
        ),
        is_read=True,
    ))
    db.commit()
    return account.id


def test_console_has_emoji_image_translate_controls(client, monkeypatch):
    monkeypatch.setattr(
        "app.routers.whatsapp._ensure_translations",
        lambda db, messages: set(),
    )
    db = SessionLocal(); account_id = _seed(db); db.close()
    resp = client.get(f"/whatsapp/{account_id}/{WA_ID}")
    assert resp.status_code == 200
    assert 'id="emoji-btn"' in resp.text
    assert 'id="wa-image-input"' in resp.text
    assert "翻译发送（中文→买家语言）" in resp.text
    assert 'id="wa-translate-preview-btn"' in resp.text
    assert f"发给 +{WA_ID}" in resp.text


def test_incoming_translation_shown_with_original_fold(client, monkeypatch):
    monkeypatch.setattr(
        "app.services.translation.translate_chat_text",
        lambda db, text, target, context=None: "您好，最低订购量是多少？",
    )
    db = SessionLocal(); account_id = _seed(db); db.close()
    resp = client.get(f"/whatsapp/{account_id}/{WA_ID}")
    assert "您好，最低订购量是多少？" in resp.text
    assert "原文" in resp.text
    assert "Mindestbestellmenge" in resp.text
    db = SessionLocal()
    msg = db.query(WhatsappMessage).first()
    assert msg.body_zh == "您好，最低订购量是多少？"
    db.close()


def test_chinese_send_translated_to_buyer_language(client, monkeypatch):
    sent = {}
    monkeypatch.setattr(
        "app.services.translation.translate_chat_text",
        lambda db, text, target, context=None: (
            sent.update(target=target) or "Die MOQ beträgt 10 Stück."
        ),
    )
    monkeypatch.setattr(
        whatsapp_api, "send_text",
        lambda pid, token, to, body: sent.update(body=body) or "wamid.1",
    )
    db = SessionLocal(); account_id = _seed(db); db.close()
    resp = client.post(
        f"/whatsapp/{account_id}/{WA_ID}/send",
        data={"kind": "text", "body": "最低订购量是10台。",
              "auto_translate": "1"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert sent["body"] == "Die MOQ beträgt 10 Stück."
    assert sent["target"] == "de"
    db = SessionLocal()
    row = db.query(WhatsappMessage).filter(
        WhatsappMessage.direction == MessageDirection.OUTGOING
    ).first()
    assert row.body_text == "Die MOQ beträgt 10 Stück."
    assert row.original_body == "最低订购量是10台。"
    db.close()


def test_translate_preview_endpoint(client, monkeypatch):
    monkeypatch.setattr(
        "app.services.translation.translate_chat_text",
        lambda db, text, target, context=None: "Vielen Dank!",
    )
    db = SessionLocal(); account_id = _seed(db); db.close()
    resp = client.post(
        f"/whatsapp/{account_id}/{WA_ID}/translate-preview",
        data={"text": "谢谢！"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] and data["translated"] == "Vielen Dank!"
    assert data["target"] == "de"


def test_image_send_via_meta_media(client, monkeypatch, tmp_path):
    calls = {}
    monkeypatch.setattr(
        whatsapp_api, "upload_media",
        lambda pid, token, data, mime, fn="image.jpg": (
            calls.update(mime=mime, size=len(data)) or "media-9"
        ),
    )
    monkeypatch.setattr(
        whatsapp_api, "send_image",
        lambda pid, token, to, mid, caption="": (
            calls.update(mid=mid, caption=caption) or "wamid.img"
        ),
    )
    from app.config import settings
    monkeypatch.setattr(settings, "uploads_dir", str(tmp_path))
    db = SessionLocal(); account_id = _seed(db); db.close()
    resp = client.post(
        f"/whatsapp/{account_id}/{WA_ID}/send",
        data={"kind": "text", "body": "K400 photo"},
        files={"image": ("k400.png", PNG, "image/png")},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert calls == {"mime": "image/png", "size": len(PNG),
                     "mid": "media-9", "caption": "K400 photo"}
    db = SessionLocal()
    row = db.query(WhatsappMessage).filter(
        WhatsappMessage.direction == MessageDirection.OUTGOING
    ).first()
    assert row.msg_type == "image" and row.media_id == "media-9"
    assert row.media_path.startswith(f"whatsapp/{account_id}/{WA_ID}/")
    db.close()


def test_non_image_and_window_closed_blocked(client, monkeypatch):
    db = SessionLocal(); account_id = _seed(db); db.close()
    resp = client.post(
        f"/whatsapp/{account_id}/{WA_ID}/send",
        data={"kind": "text", "body": ""},
        files={"image": ("x.gif", b"GIF89a" + b"\x00" * 20, "image/gif")},
    )
    assert resp.status_code == 400
    assert "JPG / PNG" in resp.text

    db = SessionLocal()
    msg = db.query(WhatsappMessage).first()
    msg.received_at = datetime.utcnow() - timedelta(hours=30)
    db.commit(); db.close()
    resp = client.post(
        f"/whatsapp/{account_id}/{WA_ID}/send",
        data={"kind": "text", "body": "hello"},
    )
    assert resp.status_code == 400
    assert "24 小时窗口已关闭" in resp.text
