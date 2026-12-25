from app.services.whatsapp_sync import extract_message_body


def test_unsupported_otp_explains_not_blank():
    msg = {"type": "unsupported", "unsupported": {"type": "unknown"},
           "errors": [{"code": 131051, "title": "Message type unknown"}]}
    body = extract_message_body(msg)
    assert "无法显示" in body and "131051" in body and "验证码" in body


def test_template_components_parameters():
    msg = {"type": "template", "template": {"name": "otp_code", "components": [
        {"type": "body", "parameters": [{"type": "text", "text": "123456"}]},
        {"type": "button", "parameters": [{"type": "text", "text": "Copy"}]},
    ]}}
    body = extract_message_body(msg)
    assert "123456" in body and "otp_code" in body


def test_button_and_interactive():
    assert extract_message_body({"type": "button", "button": {"text": "Yes", "payload": "y"}}) == "Yes"
    body = extract_message_body({"type": "interactive", "interactive": {
        "type": "list_reply", "list_reply": {"title": "K400", "description": "remote"}}})
    assert "K400" in body


def test_never_empty():
    for msg in [
        {"type": "text", "text": {"body": ""}},
        {"type": "image", "image": {"id": "1"}},
        {"type": "order", "order": {"product_items": [{}], "text": "hi"}},
        {"type": "reaction", "reaction": {"emoji": "👍"}},
        {"type": "contacts", "contacts": [{"name": {"formatted_name": "Ann"}}]},
        {"type": "weird_new_type", "weird_new_type": {}},
        {"type": "system", "system": {"body": "number changed"}},
        {},
    ]:
        assert extract_message_body(msg).strip(), msg
