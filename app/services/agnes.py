"""Agnes AI client (free, OpenAI-compatible) + draft prompt builders.

Agnes.ai offers a free OpenAI-compatible API; the CRM reuses the
existing Twenty-CRM Agnes key, which lives ONLY in the deployment
.env (AGNES_API_KEY) and is never stored in the repo. When the key is
absent every AI button degrades gracefully (disabled with a hint) and
the API endpoints answer 503 — nothing here ever crashes a page.

Design: the HTTP layer is one function, ``complete()``; the
``draft_*`` helpers build prompts from plain data (no DB access) and
call ``complete()``. Routers convert DB rows to those plain inputs.
Tests mock ``complete()`` (endpoint level) or ``httpx.post`` (service
level) — the live Agnes API is never called from tests.

Every draft is returned as text for the user to review and edit in the
composer. Nothing in this module sends anything.
"""

import httpx

from app.config import settings

AGNES_DEFAULT_BASE = "https://apihub.agnes-ai.com/v1"
AGNES_DEFAULT_MODEL = "agnes-3.0-flash"

# Prompt inputs are capped so a long thread cannot blow up the request.
MAX_THREAD_CHARS = 6000
MAX_CONVERSATION_CHARS = 4000


class AgnesError(Exception):
    """Agnes call failed. The message is user-facing (Chinese)."""


def is_configured() -> bool:
    """True when an Agnes API key is present in the environment."""
    return bool((settings.agnes_api_key or "").strip())


def _company_line() -> str:
    parts = [settings.company_name]
    if settings.company_website:
        parts.append(settings.company_website)
    return " ".join(p for p in parts if p)


def complete(messages: list[dict], max_tokens: int = 800, temperature: float = 0.7) -> str:
    """Call the Agnes chat-completions endpoint once.

    ``messages`` is an OpenAI-style list of {role, content}. Raises
    AgnesError with a user-friendly message on any failure. The API
    key is only ever sent in the Authorization header, never logged
    and never included in an error message.
    """
    key = (settings.agnes_api_key or "").strip()
    if not key:
        raise AgnesError("未配置 Agnes API Key：请在服务器 .env 里设置 AGNES_API_KEY 后重启。")
    base = (settings.agnes_api_base or AGNES_DEFAULT_BASE).rstrip("/")
    model = settings.agnes_model or AGNES_DEFAULT_MODEL
    try:
        resp = httpx.post(
            f"{base}/chat/completions",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
            },
            timeout=60,
        )
    except httpx.HTTPError as e:
        raise AgnesError(
            f"Agnes 请求失败（网络错误：{e.__class__.__name__}），请稍后重试。"
        ) from e
    if resp.status_code != 200:
        try:
            detail = (resp.json().get("error") or {}).get("message") or ""
        except ValueError:
            detail = ""
        suffix = f"：{detail[:200]}" if detail else "，请稍后重试。"
        raise AgnesError(f"Agnes 返回错误（HTTP {resp.status_code}）{suffix}")
    try:
        data = resp.json()
        text = (data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError, ValueError):
        raise AgnesError("Agnes 返回了无法解析的结果，请稍后重试。")
    if not text:
        raise AgnesError("Agnes 返回了空内容，请稍后重试。")
    return text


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
        raise AgnesError("这封邮件没有正文，无法起草回复。")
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
        raise AgnesError("请先填写产品名称，AI 才能生成描述。")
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
        raise AgnesError("这个对话还没有消息，无法起草回复。")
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


def draft_template_wording(messages: list[dict], person_name: str = "") -> str:
    """Draft a WhatsApp template body from the conversation.

    Returns an English UTILITY-style template body with {{1}} / {{2}}
    placeholders for the customer name and the product/topic. The user
    copies it into the template manager to create a template for Meta
    review — templates themselves are never auto-created or sent.
    """
    convo = _conversation_text(messages)
    if not convo.strip():
        raise AgnesError("这个对话还没有消息，无法起草模板正文。")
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
