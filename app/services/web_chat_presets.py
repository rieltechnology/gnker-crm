"""Website live-chat presets — FAQ, agent shortcuts, proactive popup.

Everything the tawk.to setup used to hold now lives here, editable in
the workbench (/web-chat/presets) and stored as one JSON document in
app_settings under ``web_chat_presets``. No dedicated table: the
document is small, read whole, and written whole from one config page.

Seeding: when the setting is absent (fresh deploy) the shipped
defaults below are used as-is — they are the exact FAQ / shortcuts /
proactive message / welcome text migrated from tawk.to. The first
save from the config page persists the whole document; from then on
the stored document wins and defaults never overwrite user edits
(deleting every FAQ and saving really means "no FAQ chips").

Exposure rules:
- Visitors (public API) only ever see enabled FAQ *questions*, the
  welcome text, and the proactive-popup config. Answers are served
  one at a time when a chip is tapped (POST .../faq), and agent
  shortcuts are never exposed to visitors.
- The AI prompt is fed the enabled FAQ Q&A as its knowledge base, so
  editing a preset changes both the chip answer and the AI wording.
"""

import copy
import json
import secrets

from sqlalchemy.orm import Session

from app.services.app_settings import get_setting, set_setting

SETTING_KEY = "web_chat_presets"

DEFAULT_PRESETS = {
    "welcome": "Hi, welcome to GNKER. How can we help you today?",
    "human": {
        "message": (
            "You are now connected to our team. Anna will reply "
            "within 1 business day. Please leave your email below "
            "so we can follow up, or reach us directly on WhatsApp "
            "at +86 188 2376 3418 or by email at sales@gnker.com."
        ),
    },
    "presence": {
        "online": True,
        "offline_message": (
            "We are offline right now. Leave your message and email, "
            "and we will reply within 1 business day."
        ),
    },
    "proactive": {
        "enabled": True,
        "delay_seconds": 30,
        "message": (
            "Hi, looking for OEM/ODM presentation remotes or "
            "all-in-one PCs? Tell us the model and quantity, and we "
            "will prepare a quotation for you."
        ),
    },
    "faqs": [
        {
            "id": "faq-moq",
            "question": "What is your minimum order quantity (MOQ)?",
            "answer": (
                "Our MOQ starts from just 10 units per model, so you "
                "can start small and scale up as your sales grow. For "
                "larger quantities, pricing improves with volume — "
                "tell us the model and quantity you need and we will "
                "prepare a quotation."
            ),
            "enabled": True,
            "sort": 1,
        },
        {
            "id": "faq-sample",
            "question": "Can I order a sample first?",
            "answer": (
                "Yes. Samples are ready in 3–5 working days. Samples "
                "are charged, and the sample cost is credited toward "
                "your first bulk order. This lets you check the "
                "quality and test compatibility before committing to "
                "production."
            ),
            "enabled": True,
            "sort": 2,
        },
        {
            "id": "faq-production",
            "question": "How long does production take?",
            "answer": (
                "Production takes about 1 week after sample approval "
                "and order confirmation. Exact timing depends on "
                "quantity and customization — we will confirm the "
                "schedule in your quotation."
            ),
            "enabled": True,
            "sort": 3,
        },
        {
            "id": "faq-oem",
            "question": "Do you offer OEM / ODM customization?",
            "answer": (
                "Yes. We support OEM and ODM for presentation remotes "
                "and all-in-one PCs, including your logo on the "
                "product, custom packaging, and tailored "
                "configurations. Tell us your requirements and target "
                "market, and we will advise what is possible."
            ),
            "enabled": True,
            "sort": 4,
        },
        {
            "id": "faq-warranty",
            "question": "What warranty do you offer?",
            "answer": (
                "We offer a 1-year warranty on our products. If you "
                "have any quality issue, contact us with photos or "
                "video and we will arrange a solution."
            ),
            "enabled": True,
            "sort": 5,
        },
        {
            "id": "faq-quotation",
            "question": "How do I get a quotation?",
            "answer": (
                "Tell us three things: the model you are interested "
                "in, your estimated quantity, and your market or "
                "sales channel. We reply within 1 business day. You "
                "can also email sales@gnker.com or message us on "
                "WhatsApp at +86 188 2376 3418."
            ),
            "enabled": True,
            "sort": 6,
        },
        {
            "id": "faq-shipping",
            "question": "How is shipping arranged?",
            "answer": (
                "Shipping options and cost depend on your destination "
                "and order quantity. Share your delivery city or port "
                "with your inquiry and we will include shipping "
                "options in your quotation."
            ),
            "enabled": True,
            "sort": 7,
        },
        {
            "id": "faq-certification",
            "question": "Can you provide CE / FCC / RoHS certification?",
            "answer": (
                "Certification can be arranged according to your "
                "market requirements. Tell us which certificates your "
                "market needs when you send your inquiry, and we will "
                "confirm the arrangement and timing in your quotation."
            ),
            "enabled": True,
            "sort": 8,
        },
    ],
    "shortcuts": [
        {
            "id": "sc-greeting",
            "name": "greeting",
            "content": (
                "Hi, welcome to GNKER. This is Anna. How can we help "
                "you today?"
            ),
            "enabled": True,
        },
        {
            "id": "sc-moq",
            "name": "moq",
            "content": (
                "Our MOQ starts from 10 units per model. Which model "
                "are you interested in, and what quantity do you need?"
            ),
            "enabled": True,
        },
        {
            "id": "sc-sample",
            "name": "sample",
            "content": (
                "Samples are ready in 3–5 working days. The sample "
                "cost is credited toward your first bulk order."
            ),
            "enabled": True,
        },
        {
            "id": "sc-leadtime",
            "name": "leadtime",
            "content": (
                "Production takes about 1 week after sample approval "
                "and order confirmation."
            ),
            "enabled": True,
        },
        {
            "id": "sc-oem",
            "name": "oem",
            "content": (
                "Yes, we support OEM/ODM including logo and custom "
                "packaging. Please share your requirements and target "
                "market."
            ),
            "enabled": True,
        },
        {
            "id": "sc-quote-info",
            "name": "quote-info",
            "content": (
                "To prepare your quotation, please tell us: 1) model, "
                "2) estimated quantity, 3) your market or sales "
                "channel."
            ),
            "enabled": True,
        },
        {
            "id": "sc-closing",
            "name": "closing",
            "content": (
                "Thank you for contacting GNKER. We will reply within "
                "1 business day. You can also reach us at "
                "sales@gnker.com."
            ),
            "enabled": True,
        },
    ],
    "glossary": [
        {"id": "gl-presentation-remote", "term": "presentation remote",
         "note": "演示遥控器/翻页笔；外语用当地行业惯用说法，勿直译成遥控器玩具",
         "enabled": True},
        {"id": "gl-aio", "term": "all-in-one PC",
         "note": "一体机；保留 all-in-one PC 或目标语言行业说法",
         "enabled": True},
        {"id": "gl-oem", "term": "OEM/ODM",
         "note": "保留 OEM/ODM 不译", "enabled": True},
        {"id": "gl-moq", "term": "MOQ",
         "note": "最小起订量；保留 MOQ 缩写", "enabled": True},
        {"id": "gl-sample", "term": "sample",
         "note": "样品", "enabled": True},
        {"id": "gl-lead-time", "term": "lead time",
         "note": "交期/生产周期", "enabled": True},
        {"id": "gl-quotation", "term": "quotation",
         "note": "报价（正式商务用 quotation，不用 price 代替）",
         "enabled": True},
        {"id": "gl-partner-factories", "term": "partner factories",
         "note": "合作工厂；绝不译成 own factory / 自有工厂",
         "enabled": True},
        {"id": "gl-warranty", "term": "warranty",
         "note": "保修", "enabled": True},
    ],
}

MAX_FAQS = 30
MAX_SHORTCUTS = 30
MAX_GLOSSARY = 50
MAX_TERM_CHARS = 120
MAX_NOTE_CHARS = 300
MAX_QUESTION_CHARS = 300
MAX_ANSWER_CHARS = 2000
MAX_SHORTCUT_NAME_CHARS = 60
MAX_SHORTCUT_CHARS = 2000
MAX_WELCOME_CHARS = 500
MAX_HUMAN_CHARS = 1000
MAX_PROACTIVE_CHARS = 500
MIN_PROACTIVE_DELAY = 5
MAX_PROACTIVE_DELAY = 600


def _clean_id(raw, prefix):
    text = "".join(
        ch for ch in str(raw or "").strip().lower()
        if ch.isalnum() or ch in "-_"
    )[:64]
    return text or f"{prefix}-{secrets.token_hex(4)}"


def sanitize(raw) -> dict:
    """Coerce any stored/submitted document into the preset shape.

    Unknown keys are dropped, strings are trimmed and capped, ids are
    made unique. Rows with an empty question/answer (or name/content)
    are dropped — that is how the config page deletes a row by
    clearing it, and how its blank "new row" is ignored.
    """
    raw = raw if isinstance(raw, dict) else {}
    welcome = str(raw.get("welcome") or "").strip()[:MAX_WELCOME_CHARS]
    if not welcome:
        welcome = DEFAULT_PRESETS["welcome"]

    proactive_raw = raw.get("proactive")
    proactive_raw = proactive_raw if isinstance(proactive_raw, dict) else {}
    try:
        delay = int(proactive_raw.get("delay_seconds") or 30)
    except (TypeError, ValueError):
        delay = 30
    delay = max(MIN_PROACTIVE_DELAY, min(MAX_PROACTIVE_DELAY, delay))
    proactive = {
        "enabled": bool(proactive_raw.get("enabled", True)),
        "delay_seconds": delay,
        "message": (
            str(proactive_raw.get("message") or "").strip()
            [:MAX_PROACTIVE_CHARS]
            or DEFAULT_PRESETS["proactive"]["message"]
        ),
    }

    presence_raw = raw.get("presence")
    presence_raw = presence_raw if isinstance(presence_raw, dict) else {}
    presence = {
        "online": bool(presence_raw.get("online", True)),
        "offline_message": (
            str(presence_raw.get("offline_message") or "").strip()
            [:MAX_HUMAN_CHARS]
            or DEFAULT_PRESETS["presence"]["offline_message"]
        ),
    }

    human_raw = raw.get("human")
    human_raw = human_raw if isinstance(human_raw, dict) else {}
    human = {
        "message": (
            str(human_raw.get("message") or "").strip()[:MAX_HUMAN_CHARS]
            or DEFAULT_PRESETS["human"]["message"]
        )
    }

    faqs = []
    seen = set()
    for row in raw.get("faqs") or []:
        if not isinstance(row, dict) or len(faqs) >= MAX_FAQS:
            continue
        question = str(row.get("question") or "").strip()[
            :MAX_QUESTION_CHARS
        ]
        answer = str(row.get("answer") or "").strip()[:MAX_ANSWER_CHARS]
        if not question or not answer:
            continue
        faq_id = _clean_id(row.get("id"), "faq")
        while faq_id in seen:
            faq_id = _clean_id("", "faq")
        seen.add(faq_id)
        try:
            sort = int(row.get("sort") or 0)
        except (TypeError, ValueError):
            sort = 0
        faqs.append(
            {
                "id": faq_id,
                "question": question,
                "answer": answer,
                "enabled": bool(row.get("enabled", True)),
                "sort": sort,
            }
        )
    faqs.sort(key=lambda f: (f["sort"], f["question"].lower()))

    shortcuts = []
    seen = set()
    for row in raw.get("shortcuts") or []:
        if not isinstance(row, dict) or len(shortcuts) >= MAX_SHORTCUTS:
            continue
        name = str(row.get("name") or "").strip()[
            :MAX_SHORTCUT_NAME_CHARS
        ]
        content = str(row.get("content") or "").strip()[
            :MAX_SHORTCUT_CHARS
        ]
        if not name or not content:
            continue
        sc_id = _clean_id(row.get("id"), "sc")
        while sc_id in seen:
            sc_id = _clean_id("", "sc")
        seen.add(sc_id)
        shortcuts.append(
            {
                "id": sc_id,
                "name": name,
                "content": content,
                "enabled": bool(row.get("enabled", True)),
            }
        )

    glossary = []
    seen = set()
    # Documents saved before the glossary existed have no key:
    # seed the shipped terms instead of wiping them. An explicitly
    # saved empty list still means "no glossary".
    glossary_rows = raw.get("glossary")
    if glossary_rows is None:
        glossary_rows = DEFAULT_PRESETS["glossary"]
    for row in glossary_rows or []:
        if not isinstance(row, dict) or len(glossary) >= MAX_GLOSSARY:
            continue
        term = str(row.get("term") or "").strip()[:MAX_TERM_CHARS]
        if not term:
            continue
        gl_id = _clean_id(row.get("id"), "gl")
        while gl_id in seen:
            gl_id = _clean_id("", "gl")
        seen.add(gl_id)
        glossary.append(
            {
                "id": gl_id,
                "term": term,
                "note": str(row.get("note") or "").strip()[:MAX_NOTE_CHARS],
                "enabled": bool(row.get("enabled", True)),
            }
        )

    return {
        "welcome": welcome,
        "presence": presence,
        "human": human,
        "proactive": proactive,
        "faqs": faqs,
        "shortcuts": shortcuts,
        "glossary": glossary,
    }


def get_presets(db: Session | None) -> dict:
    """Effective presets: stored document, else shipped defaults."""
    stored = get_setting(db, SETTING_KEY)
    if stored.strip():
        try:
            return sanitize(json.loads(stored))
        except (ValueError, TypeError):
            pass  # corrupt document: fall back to defaults, never break
    return sanitize(copy.deepcopy(DEFAULT_PRESETS))


def save_presets(db: Session, raw) -> dict:
    """Sanitize and persist the whole document; returns what was saved."""
    presets = sanitize(raw)
    set_setting(db, SETTING_KEY, json.dumps(presets, ensure_ascii=False))
    return presets


def public_presets(db: Session | None) -> dict:
    """Visitor-facing subset: enabled FAQ questions only (no answers,
    no shortcuts), welcome text, proactive-popup config."""
    presets = get_presets(db)
    return {
        "welcome": presets["welcome"],
        "presence": presets["presence"],
        "human": presets["human"],
        "proactive": presets["proactive"],
        "faqs": [
            {"id": f["id"], "question": f["question"]}
            for f in presets["faqs"]
            if f["enabled"]
        ],
    }


def find_faq(db: Session | None, faq_id: str) -> dict | None:
    for faq in get_presets(db)["faqs"]:
        if faq["enabled"] and faq["id"] == faq_id:
            return faq
    return None


def enabled_shortcuts(db: Session | None) -> list:
    return [s for s in get_presets(db)["shortcuts"] if s["enabled"]]


def faq_knowledge(db: Session | None) -> str:
    """Enabled FAQ Q&A formatted for the AI system prompt."""
    lines = []
    for faq in get_presets(db)["faqs"]:
        if faq["enabled"]:
            lines.append(f"Q: {faq['question']}\nA: {faq['answer']}")
    return "\n\n".join(lines)


def glossary_text(db: Session | None) -> str:
    """Enabled glossary lines for translation prompts."""
    lines = []
    for row in get_presets(db)["glossary"]:
        if row["enabled"]:
            note = f" — {row['note']}" if row["note"] else ""
            lines.append(f"- {row['term']}{note}")
    return "\n".join(lines)
