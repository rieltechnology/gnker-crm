"""QR phone-frame composer (owner 2026-12-28).

Recipient number input moves to the top of the phone frame (below
the green head); the bottom bar keeps only the message input plus
an emoji button/panel and an image-upload entry. Image sending is
wired through the gateway as a native Baileys image message
(/send-image), stored under uploads/whatsapp-qr/<account_id>/ and
rendered in the bubble. Desktop frames + APP fullscreen share it.
"""

import base64
from pathlib import Path

from app.database import SessionLocal
from app.models.whatsapp_qr import WhatsappQrMessage
from app.routers import whatsapp_qr as qr_router

ROOT = Path(__file__).resolve().parent.parent
QR = (ROOT / "app/templates/whatsapp_qr/index.html").read_text(
    encoding="utf-8"
)
GW = (ROOT / "gateway/whatsapp-qr/index.mjs").read_text(encoding="utf-8")

SMALL = "85291234567"
PEER = "85298765432"
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "Xw8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


def _enable(client):
    return client.post(
        "/whatsapp-qr/enable",
        data={"phone": SMALL, "risk_confirmed": "on"},
    )


def test_recipient_input_at_phone_top_not_bottom():
    tobar = QR.index('class="waqr-tobar"')
    screen = QR.index('class="waqr-screen"')
    inputbar = QR.index('class="waqr-inputbar"')
    assert tobar < screen < inputbar
    assert 'placeholder="收件号码（带国家码）"' in QR
    # old bottom recipient input is gone
    assert "新号码(带国家码)" not in QR
    assert 'class="waqr-toinput"' not in QR
    # selected conversation shows the peer in the top bar
    assert 'class="peer"' in QR


def test_bottom_bar_emoji_and_image_entries():
    bar = QR[QR.index('class="waqr-inputbar"'):]
    assert 'class="waqr-iconbtn waqr-emoji-btn"' in bar
    assert 'name="image"' in bar
    assert 'accept="image/jpeg,image/png,image/gif,image/webp"' in bar
    assert 'enctype="multipart/form-data"' in QR
    # emoji panel inserts at cursor
    assert 'class="waqr-emoji-panel"' in QR
    assert 'data-emoji=' in QR
    assert "ta.setSelectionRange(pos, pos)" in QR
    # image preview + clear
    assert 'class="waqr-attachbar"' in QR
    assert "URL.createObjectURL(f)" in QR
    # text optional when an image is attached (caption)
    assert '<textarea name="text" rows="1" placeholder=' in QR


def test_gateway_send_image_native_no_broadcast():
    assert "'/send-image'" in GW
    assert "image, mimetype: mime" in GW
    assert "caption" in GW
    assert "/broadcast" not in GW
    # inbound image without caption is not dropped
    assert "'[图片]'" in GW


def test_send_image_stores_and_calls_gateway(client, monkeypatch, tmp_path):
    _enable(client)
    monkeypatch.setattr(qr_router.settings, "uploads_dir", str(tmp_path))
    calls = []
    monkeypatch.setattr(
        qr_router.gateway, "send_image",
        lambda to, b64, mime, caption, account_id=None: calls.append(
            (to, mime, caption, account_id)
        ) or (True, {"provider_id": "img1"}),
    )
    resp = client.post(
        "/whatsapp-qr/send",
        data={"to": PEER, "text": "看图"},
        files={"image": ("x.png", PNG_1PX, "image/png")},
    )
    assert resp.status_code == 200
    assert calls and calls[0][0] == PEER
    assert calls[0][1] == "image/png" and calls[0][2] == "看图"
    db = SessionLocal()
    msg = db.query(WhatsappQrMessage).one()
    assert msg.body_text == "看图"
    assert msg.media_path.startswith("whatsapp-qr/")
    assert msg.media_path.endswith(".png")
    assert (tmp_path / msg.media_path).read_bytes() == PNG_1PX
    db.close()
    # bubble renders the stored image
    page = client.get("/whatsapp-qr")
    assert f"/uploads/{msg.media_path}" in page.text


def test_send_image_rejects_non_image(client, monkeypatch, tmp_path):
    _enable(client)
    monkeypatch.setattr(qr_router.settings, "uploads_dir", str(tmp_path))
    calls = []
    monkeypatch.setattr(
        qr_router.gateway, "send_image",
        lambda *a, **k: calls.append(a) or (True, {}),
    )
    resp = client.post(
        "/whatsapp-qr/send",
        data={"to": PEER, "text": ""},
        files={"image": ("x.png", b"not an image", "image/png")},
    )
    assert "只支持 JPG" in resp.text
    assert calls == []
    db = SessionLocal()
    assert db.query(WhatsappQrMessage).count() == 0
    db.close()


def test_send_image_only_no_text_ok(client, monkeypatch, tmp_path):
    _enable(client)
    monkeypatch.setattr(qr_router.settings, "uploads_dir", str(tmp_path))
    monkeypatch.setattr(
        qr_router.gateway, "send_image",
        lambda *a, **k: (True, {"provider_id": "img2"}),
    )
    resp = client.post(
        "/whatsapp-qr/send",
        data={"to": PEER, "text": ""},
        files={"image": ("x.png", PNG_1PX, "image/png")},
    )
    assert "已发送" in resp.text


# --- AI translation -------------------------------------------------

def test_incoming_auto_translated_original_folded(client, monkeypatch):
    _enable(client)
    from app.models.whatsapp_qr import WhatsappQrConversation
    from app.services import translation as tr

    monkeypatch.setattr(
        tr, "translate_chat_text",
        lambda db, text, target, context=None: "您好，请发产品照片。",
    )
    db = SessionLocal()
    from app.models.whatsapp_qr import WhatsappQrAccount
    acc = db.query(WhatsappQrAccount).one()
    conv = WhatsappQrConversation(
        site_id=1, account_id=acc.id, peer_phone=PEER, peer_name="Chan",
    )
    db.add(conv); db.commit()
    db.add(WhatsappQrMessage(
        conversation_id=conv.id, direction="incoming",
        body_text="Hello, please send the product photo.",
        status="received",
    ))
    db.commit(); db.close()
    page = client.get("/whatsapp-qr")
    assert "您好，请发产品照片。" in page.text
    assert "原文" in page.text
    assert "Hello, please send the product photo." in page.text
    db = SessionLocal()
    msg = db.query(WhatsappQrMessage).one()
    assert msg.body_zh == "您好，请发产品照片。"
    db.close()


def test_preview_and_translated_send(client, monkeypatch):
    _enable(client)
    from app.services import translation as tr

    monkeypatch.setattr(
        tr, "translate_chat_text",
        lambda db, text, target, context=None:
            "Hello, the MOQ is 10 pcs for K400.",
    )
    # PEER is HK number -> zh fallback would skip; use German peer
    resp = client.post(
        "/whatsapp-qr/translate-preview",
        data={"to": "4915112345678", "text": "您好，K400 的 MOQ 是 10 台。"},
    )
    data = resp.json()
    assert data["ok"] and data["target"] == "de"
    assert data["translated"] == "Hello, the MOQ is 10 pcs for K400."
    sent = []
    monkeypatch.setattr(
        qr_router.gateway, "send_text",
        lambda to, text, account_id=None: sent.append(text)
        or (True, {"provider_id": "t1"}),
    )
    resp = client.post(
        "/whatsapp-qr/send",
        data={
            "to": "4915112345678",
            "text": "您好，K400 的 MOQ 是 10 台。",
            "auto_translate": "1",
            "preview_text": data["translated"],
            "preview_source": "您好，K400 的 MOQ 是 10 台。",
        },
    )
    assert "已发送" in resp.text
    assert sent == ["Hello, the MOQ is 10 pcs for K400."]
    db = SessionLocal()
    msg = db.query(WhatsappQrMessage).one()
    assert msg.body_text == "Hello, the MOQ is 10 pcs for K400."
    assert msg.original_body == "您好，K400 的 MOQ 是 10 台。"
    db.close()


def test_translate_failure_blocks_send(client, monkeypatch):
    _enable(client)
    from app.services import translation as tr

    def boom(db, text, target, context=None):
        raise tr.TranslateError("翻译失败")

    monkeypatch.setattr(tr, "translate_chat_text", boom)
    sent = []
    monkeypatch.setattr(
        qr_router.gateway, "send_text",
        lambda *a, **k: sent.append(a) or (True, {}),
    )
    resp = client.post(
        "/whatsapp-qr/send",
        data={"to": "4915112345678", "text": "您好",
              "auto_translate": "1"},
    )
    assert "自动翻译失败，消息未发送" in resp.text
    assert sent == []


def test_professional_prompt_glossary_and_chat_context():
    from app.services.translation import (
        professional_prompt,
        translate_chat_text,
    )
    from app.services import ai_chain
    import app.services.translation as tr

    prompt = professional_prompt(None, "de")
    assert "senior professional business translator" in prompt
    assert "Never translate word-for-word" in prompt
    assert "Do not add promises, prices, discounts" in prompt
    assert "model names, quantities, prices already stated" in prompt
    captured = {}

    def fake_complete(messages, **kw):
        captured["messages"] = messages
        return "Guten Tag"

    orig = ai_chain.complete
    ai_chain.complete = fake_complete
    try:
        out = translate_chat_text(
            None, "您好", "de",
            context=[("Buyer", "Hallo"), ("Us", "您好")],
        )
    finally:
        ai_chain.complete = orig
    assert out == "Guten Tag"
    joined = "\n".join(m["content"] for m in captured["messages"])
    assert "reference only, do not" in joined
    assert "Chat register" in joined
    assert "glossary" in joined.lower()
