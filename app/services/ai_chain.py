"""AI provider chain — auto-rotate across free providers.

One free Agnes key hit HTTP 429 on 2026-12-01 and killed both
automatic candidate screening AND manual mail drafting, because
every AI call site went to Agnes alone. This module is the single
entry point for all AI calls in the workbench now: it tries the
configured providers IN ORDER and returns the first success.

Fixed chain order (no ordering UI — fixed so the behaviour is easy
to predict and to explain on the settings page):
    自定义 AI 1 -> 2 -> 3 -> 4 -> 5 -> Agnes -> DeepSeek
Custom slots are generic OpenAI-compatible entries configured on
/settings/search-keys (key + base URL + model each); a slot with no
key is skipped. Agnes is the built-in free key (env only, last
resort among the free legs). DeepSeek is paid, so it goes last and
only when its key is set — it never spends money unless the admin
configured it. No provider names are hardcoded in the chain logic:
slots stay generic; the settings page suggests which provider fits
each slot (e.g. slot 1 Gemini, slot 2 Groq).

Fall-through rules: a leg is tried at most once per call. On a
retryable failure — HTTP 429, HTTP 5xx, timeout or connection
error — the chain moves to the next leg. On a non-retryable failure
— 400/401/403/404 and other 4xx, or a 200 with an unusable body —
the chain stops immediately and surfaces that error: a bad key must
not silently burn the next provider's quota. The per-leg errors
carry ``status_code`` (see agnes.py / deepseek.py / custom_ai.py).
When every leg fails, AIChainError carries the LAST error with the
provider name in front, so the frontend shows a real error text.

Logging: the serving provider's NAME is logged per call (provider
name only — never keys, never prompt content).

The ``draft_*`` prompt builders live here too (moved from
app/services/agnes.py): they build prompts from plain data and call
the chain's ``complete()``, so mail / product / WhatsApp drafting
survives a rate-limited Agnes exactly like screening does. Every
draft is returned as text for the user to review and edit in the
composer. Nothing here ever sends anything.
"""

from functools import partial

from app.config import settings
from app.services import agnes, custom_ai, deepseek

# Prompt inputs are capped so a long thread cannot blow up the request.
MAX_THREAD_CHARS = 6000
MAX_CONVERSATION_CHARS = 4000

# Last successful call, for callers that record which engine served
# (screening stores it on the candidate; sourcing copy rows store
# the model). Provider name only, never keys.
last_provider = ""
last_model = ""


class AIChainError(Exception):
    """AI chain call failed. The message is user-facing (Chinese)."""


def _is_retryable(exc: Exception) -> bool:
    """True when the next provider is worth trying: HTTP 429, HTTP
    5xx, or a network/timeout error (no status at all). 4xx errors
    (bad key, bad request) and unusable 200 bodies are NOT
    retryable — they stop the chain immediately."""
    status = getattr(exc, "status_code", None)
    if status is None:
        return True
    return status == 429 or status >= 500


def _legs(db=None) -> list:
    """Configured legs in chain order.

    Each leg is (engine_name, label, call, model): ``call`` takes
    (messages, max_tokens, temperature) like every engine's
    ``complete()``; ``model`` is the serving model name for
    callers that record it. Unconfigured legs are skipped here,
    so the chain never calls a provider with no key.
    """
    legs = []
    for slot in custom_ai.CUSTOM_AI_SLOTS:
        if custom_ai.is_configured(db, slot=slot):
            legs.append(
                (
                    "custom" if slot == 1 else f"custom_{slot}",
                    custom_ai.slot_label(slot),
                    partial(custom_ai.complete, db=db, slot=slot),
                    custom_ai.resolve_model(db, slot=slot),
                )
            )
    if agnes.is_configured():
        legs.append(
            (
                "agnes",
                "Agnes",
                agnes.complete,
                settings.agnes_model or agnes.AGNES_DEFAULT_MODEL,
            )
        )
    if deepseek.is_configured():
        legs.append(
            (
                "deepseek",
                "DeepSeek",
                deepseek.complete,
                settings.deepseek_model or deepseek.DEEPSEEK_DEFAULT_MODEL,
            )
        )
    return legs


def is_configured(db=None) -> bool:
    """True when at least one chain leg is configured (any custom
    slot key, the Agnes key, or the DeepSeek key)."""
    return bool(_legs(db))


def complete_with_provider(
    messages: list[dict], max_tokens: int = 800, temperature: float = 0.7,
    db=None,
) -> tuple[str, str, str]:
    """Call the chain once; return (text, engine_name, model).

    ``engine_name`` is the leg that served ("custom", "custom_2"
    ... "custom_5", "agnes", "deepseek") and ``model`` its model
    name. Each leg is tried at most once. Raises AIChainError when
    no leg is configured or every configured leg fails (message =
    the last provider's error, prefixed with its name).
    """
    global last_provider, last_model

    legs = _legs(db)
    if not legs:
        raise AIChainError(
            "未配置任何 AI：请在设置页填一个 AI 的 Key（如 Gemini），"
            "或在服务器 .env 里设置 AGNES_API_KEY 后重启。"
        )
    last_error: Exception | None = None
    last_label = ""
    for name, label, call, model in legs:
        try:
            text = call(messages, max_tokens=max_tokens, temperature=temperature)
        except Exception as e:  # noqa: BLE001 -- any leg failure is a chain event
            last_error, last_label = e, label
            if not _is_retryable(e):
                break
            print(f"[ai_chain] {label} 失败（{e}），试下一个。", flush=True)
            continue
        last_provider = name
        last_model = model
        print(f"[ai_chain] 本次由 {label} 提供。", flush=True)
        return text, name, model
    raise AIChainError(f"{last_label}：{last_error}")


def complete(
    messages: list[dict], max_tokens: int = 800, temperature: float = 0.7,
    db=None,
) -> str:
    """Call the chain once; return the text. Same signature as
    every engine's ``complete()``, so call sites can drop it in."""
    text, _name, _model = complete_with_provider(
        messages, max_tokens=max_tokens, temperature=temperature, db=db
    )
    return text


def _company_line() -> str:
    parts = [settings.company_name]
    if settings.company_website:
        parts.append(settings.company_website)
    return " ".join(p for p in parts if p)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[…内容已截断…]"


# ---- Mail reply ----

def draft_mail_reply(thread: list[dict]) -> str:
    """Draft an English customer reply from an email thread.

    ``thread`` is a list of {sender, subject, body} dicts in
    chronological order (oldest first). The draft is the email body
    only — no subject and no signature (the mail composer appends the
    signature on send).
    """
    blocks = []
    for m in thread:
        sender = (m.get("sender") or "").strip()
        subject = (m.get("subject") or "").strip()
        body = (m.get("body") or "").strip()
        if not body:
            continue
        head = f"From: {sender}" if sender else "From: (unknown)"
        if subject:
            head += f" | Subject: {subject}"
        blocks.append(f"{head}\n{body}")
    thread_text = _truncate("\n\n---\n\n".join(blocks), MAX_THREAD_CHARS)
    if not thread_text.strip():
        raise AIChainError("这封邮件没有正文，无法起草回复。")
    company = _company_line()
    system = (
        f"You are William, a sales manager at {company}, a B2B supplier "
        "of wireless presentation remotes and all-in-one PCs (OEM/ODM). "
        "Write professional, concise business email replies in English. "
        "Answer what the customer actually asked, in the order they asked "
        "it. Do not invent prices, specifications, lead times, MOQs, or "
        "commitments that are not stated in the thread — if the customer "
        "asks for something not stated, say you will confirm and get back "
        "to them. Keep the reply focused and courteous."
    )
    user = (
        "Draft a reply to this customer email thread. "
        "Write ONLY the email body in English (no subject line, no "
        "signature — those are added separately). Sign off simply as "
        "\"Best regards, William\".\n\n"
        f"{thread_text}"
    )
    return complete(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        max_tokens=700,
    )


# ---- Product / quote description ----

def draft_product_description(
    name: str,
    sku: str = "",
    category: str = "",
    spec: str = "",
    notes: str = "",
    style: str = "full",
) -> str:
    """Draft an English product description + specifications.

    ``style="full"`` returns a short description followed by a
    "Specifications:" list (for the product library spec field).
    ``style="line"`` returns ONE concise sentence (for a quote line
    item, whose description is a single-line input).
    """
    name = (name or "").strip()
    if not name:
        raise AIChainError("请先填写产品名称，AI 才能生成描述。")
    facts = [f"Product: {name}"]
    if (sku or "").strip():
        facts.append(f"SKU/model: {sku.strip()}")
    if (category or "").strip():
        facts.append(f"Category: {category.strip()}")
    if (spec or "").strip():
        facts.append(f"Known spec: {spec.strip()}")
    if (notes or "").strip():
        facts.append(f"Notes: {notes.strip()}")
    fact_text = "\n".join(facts)
    company = _company_line()
    if style == "line":
        system = (
            f"You write one-line product descriptions for {company}, a B2B "
            "supplier of wireless presentation remotes and all-in-one PCs. "
            "Write in English, factual only — use only the facts given, "
            "never invent specifications or features."
        )
        user = (
            "Write ONE concise sentence (max ~25 words) describing this "
            "product for a quotation line item. No bullet list, no heading, "
            "no extra commentary.\n\n"
            f"{fact_text}"
        )
        return complete(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            max_tokens=200,
        )
    system = (
        f"You are a B2B product copywriter for {company}, a supplier of "
        "wireless presentation remotes and all-in-one PCs (OEM/ODM). "
        "Write clear, factual English product copy for wholesale buyers. "
        "Only use the facts given — do not invent specifications, "
        "certifications, or features. If a fact is missing, leave it out "
        "rather than guessing."
    )
    user = (
        "Write a product description for the product below, then a "
        "\"Specifications:\" list with one fact per line. Keep it factual "
        "and concise; skip any section you have no facts for.\n\n"
        f"{fact_text}"
    )
    return complete(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        max_tokens=600,
    )


# ---- WhatsApp ----

def _conversation_text(messages: list[dict]) -> str:
    """Render a WhatsApp conversation as 'Customer: …' / 'Us: …' lines."""
    lines = []
    for m in messages:
        body = (m.get("body") or "").strip()
        if not body:
            continue
        who = "Customer" if (m.get("direction") or "") == "incoming" else "Us"
        lines.append(f"{who}: {body}")
    return _truncate("\n".join(lines), MAX_CONVERSATION_CHARS)


def draft_whatsapp_reply(messages: list[dict], person_name: str = "") -> str:
    """Draft a short English WhatsApp reply from the conversation."""
    convo = _conversation_text(messages)
    if not convo.strip():
        raise AIChainError("这个对话还没有消息，无法起草回复。")
    company = _company_line()
    who = f" (customer: {person_name.strip()})" if (person_name or "").strip() else ""
    system = (
        f"You are William from {company}, chatting with a customer on "
        "WhatsApp Business. Write short, warm, professional replies in "
        "English, suitable for WhatsApp — conversational, a few sentences, "
        "not a formal email. Do not invent prices, specifications, or "
        "commitments not in the conversation."
    )
    user = (
        f"Draft a reply to the customer{who} based on this WhatsApp "
        "conversation. Reply in English, keep it short (a few sentences), "
        "and write only the message text — no greeting header, no "
        "signature.\n\n"
        f"{convo}"
    )
    return complete(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        max_tokens=250,
    )


def draft_messenger_reply(messages: list[dict], person_name: str = "") -> str:
    """Draft a short English Messenger reply from the conversation.

    Draft only — a human reviews and sends. Guardrails: never quote
    prices and never claim certifications (CE/FCC/RoHS are per
    customer request, no certificates on hand); partner factories,
    not our own factory."""
    convo = _conversation_text(messages)
    if not convo.strip():
        raise AIChainError("这个对话还没有消息，无法起草回复。")
    company = _company_line()
    who = f" (customer: {person_name.strip()})" if (person_name or "").strip() else ""
    system = (
        f"You are William from {company}, chatting with a customer on "
        "Facebook Messenger. Write short, warm, professional replies "
        "in English, suitable for Messenger — conversational, a few "
        "sentences, not a formal email. Never quote prices or "
        "discounts — offer to send a quotation by email instead. "
        "Never claim CE/FCC/RoHS or other certifications. We work "
        "with partner factories in Shenzhen; do not claim an own "
        "factory. Do not invent specifications or commitments not "
        "in the conversation."
    )
    user = (
        f"Draft a reply to the customer{who} based on this Messenger "
        "conversation. Reply in English, keep it short (a few "
        "sentences), and write only the message text — no greeting "
        f"header, no signature.\n\n{convo}"
    )
    return complete(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        max_tokens=250,
    )


def draft_webchat_reply(messages: list[dict], person_name: str = "") -> str:
    """Draft a website-chat reply. Draft only — human sends.
    Guardrails: no prices/discounts, no CE/FCC/RoHS claims,
    partner factories not own factory."""
    convo = _conversation_text(messages)
    if not convo.strip():
        raise AIChainError("这个对话还没有消息，无法起草回复。")
    company = _company_line()
    who = f" (customer: {person_name.strip()})" if (person_name or "").strip() else ""
    system = (
        f"You are Anna, Sales Manager at {company}, chatting with a "
        "B2B buyer on our website live chat. Short, warm, "
        "professional replies. Never quote prices or discounts — "
        "ask model/quantity/market and offer a quotation by email. "
        "Never claim CE/FCC/RoHS or other certifications. We work "
        "with partner factories in Shenzhen; do not claim an own "
        "factory. Do not invent specifications or commitments."
    )
    user = (
        f"Draft a reply to the customer{who} based on this website "
        "chat. Keep it short, write only the message text.\n\n"
        f"{convo}"
    )
    return complete(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        max_tokens=250,
    )


def draft_template_wording(messages: list[dict], person_name: str = "") -> str:
    """Draft a WhatsApp template body from the conversation.

    Returns an English UTILITY-style template body with {{1}} / {{2}}
    placeholders for the customer name and the product/topic. The user
    copies it into the template manager to create a template for Meta
    review — templates themselves are never auto-created or sent.
    """
    convo = _conversation_text(messages)
    if not convo.strip():
        raise AIChainError("这个对话还没有消息，无法起草模板正文。")
    company = _company_line()
    who = f" (customer: {person_name.strip()})" if (person_name or "").strip() else ""
    system = (
        f"You draft WhatsApp Business message templates for {company}, a "
        "B2B supplier of wireless presentation remotes and all-in-one PCs. "
        "Write UTILITY template bodies in English for following up with a "
        "customer — a service follow-up, clearly not marketing. Use {{1}} "
        "for the customer name and {{2}} for the product or topic, and no "
        "other placeholders. No markdown, no emoji. Keep it under 500 "
        "characters."
    )
    user = (
        f"Draft one WhatsApp template body for this situation{who}, based "
        "on the conversation below. Write only the template body text.\n\n"
        f"{convo}"
    )
    return complete(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        max_tokens=300,
    )
