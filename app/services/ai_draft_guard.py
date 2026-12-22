"""Batch B: AI draft mode guardrails — blocklist + KB sources.

Every channel draft (WhatsApp/Messenger/web-chat/mail) goes through
here before it reaches staff:

1. Blocklist BEFORE the model: if the customer's latest message is
   about price / discount / delivery promise / contract /
   certification claims, the draft is flagged up front and the
   model is told to hand off instead of committing.
2. KB sources: the customer question is matched against KB entries
   (CRM products + approved static facts + the editable KB text).
   The draft cites the entries used with a similarity score;
   below the threshold (and a substantive question) no draft is
   produced — "资料不足，建议人工回复".
3. Blocklist AFTER the draft: a draft containing blocked claims
   is returned flagged/blocked with reasons; staff can edit it,
   and blocked content is never auto-sent (the WhatsApp automation
   path checks here too and hands off instead).
4. Decision log: every draft lands in ai_draft_logs; staff outcome
   (sent / edited / discarded) is recorded from the console JS.

Blocklist terms and the similarity threshold are admin-editable in
/settings/ai-draft (app_settings, no migration for the settings).
Automation switches are untouched and stay default OFF.
"""

import json
import re
from datetime import datetime

from sqlalchemy.orm import Session

from app.models.engagement import (
    OUTCOME_INSUFFICIENT,
    OUTCOME_PENDING,
    AiDraftLog,
)
from app.services import app_settings

BLOCKLIST_SETTING_PREFIX = "ai_draft_blocklist_"
THRESHOLD_SETTING_KEY = "ai_draft_similarity_threshold"
DEFAULT_THRESHOLD = 0.05

# Category -> (label, default terms). Terms are matched as
# case-insensitive substrings / whole words for short ASCII terms.
BLOCKLIST_CATEGORIES = {
    "price": ("价格", "price, quotation, quote, unit price, cost per, "
              "报价， 单价， 价格， 多少钱"),
    "discount": ("折扣", "discount, % off, rebate, 折扣， 优惠， 打折"),
    "delivery": ("交期承诺", "guaranteed delivery, delivery guaranteed, "
                 "arrive by, ship by, guaranteed by, 保证交货， 保证到货"),
    "contract": ("合同条款", "contract terms, sign the contract, "
                 "penalty clause, liquidated damages, 合同条款， 违约金"),
    "certification": ("认证承诺", "CE certified, FCC certified, "
                      "RoHS certified, we hold the certificate, "
                      "已通过CE, 已通过FCC, 有CE证书， 有FCC证书"),
}

# Currency amounts in a draft are a price claim regardless of terms.
_MONEY_RE = re.compile(
    r"(\$|€|£|USD|EUR|RMB|CNY)\s?\d|\d+\s?(USD|EUR|dollars?|euros?)\b",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]")
_STOPWORDS = {
    "the", "a", "an", "is", "are", "do", "does", "you", "your", "we",
    "i", "me", "my", "to", "of", "for", "and", "or", "in", "on",
    "please", "hi", "hello", "thanks", "thank", "can", "could",
    "what", "how", "with", "this", "that", "it", "be", "have",
}


def get_blocklist(db: Session) -> dict:
    """{category: [terms]} — admin-edited settings over defaults."""
    out = {}
    for category, (_label, default) in BLOCKLIST_CATEGORIES.items():
        raw = app_settings.get_setting(
            db, BLOCKLIST_SETTING_PREFIX + category
        ).strip()
        text = raw or default
        out[category] = [
            t.strip() for t in re.split(r"[,，;；\n]+", text) if t.strip()
        ]
    return out


def save_blocklist(db: Session, values: dict, threshold: float) -> None:
    for category in BLOCKLIST_CATEGORIES:
        if category in values:
            app_settings.set_setting(
                db, BLOCKLIST_SETTING_PREFIX + category,
                str(values[category] or "").strip(),
            )
    threshold = max(0.0, min(1.0, float(threshold)))
    app_settings.set_setting(db, THRESHOLD_SETTING_KEY, f"{threshold:.3f}")


def similarity_threshold(db: Session) -> float:
    raw = app_settings.get_setting(db, THRESHOLD_SETTING_KEY).strip()
    try:
        return max(0.0, min(1.0, float(raw))) if raw else DEFAULT_THRESHOLD
    except ValueError:
        return DEFAULT_THRESHOLD


def check_blocklist(db: Session, text: str) -> list[dict]:
    """Blocklist hits in text: [{category, label, term}]."""
    body = (text or "").lower()
    if not body.strip():
        return []
    hits = []
    for category, terms in get_blocklist(db).items():
        label = BLOCKLIST_CATEGORIES[category][0]
        for term in terms:
            needle = term.lower()
            if needle.isascii() and len(needle) <= 12 and " " not in needle:
                matched = re.search(
                    r"(?<![a-z0-9])" + re.escape(needle) + r"(?![a-z0-9])",
                    body,
                )
            else:
                matched = needle in body
            if matched:
                hits.append(
                    {"category": category, "label": label, "term": term}
                )
                break
    if _MONEY_RE.search(text or "") and not any(
        h["category"] == "price" for h in hits
    ):
        hits.append(
            {"category": "price", "label": "价格", "term": "金额数字"}
        )
    return hits


# ---- KB sources ----

def _tokens(text: str) -> set:
    return {
        t for t in _TOKEN_RE.findall((text or "").lower())
        if t not in _STOPWORDS and len(t) > 1 or "\u4e00" <= t <= "\u9fff"
    }


def kb_entries(db: Session) -> list[dict]:
    """KB entries for citation: products + static facts + KB lines.

    Prices and the certifications spec field never enter (same
    exclusion as the WhatsApp automation KB)."""
    from app.models import Product
    from app.models.product import SPEC_FIELDS
    from app.services.whatsapp_automation import STATIC_FACTS, effective_kb

    entries = []
    for product in db.query(Product).order_by(Product.name).all():
        parts = [product.name, product.category or "", product.spec or ""]
        for attr, _label, _kind in SPEC_FIELDS:
            if attr == "certifications":
                continue
            value = getattr(product, attr, None)
            if value:
                parts.append(f"{attr}: {value}")
        entries.append(
            {"title": f"产品 · {product.name}", "text": " ".join(parts)}
        )
    for line in STATIC_FACTS.splitlines():
        line = line.strip("- ").strip()
        if line:
            entries.append({"title": "公司事实", "text": line})
    kb_text = effective_kb(db)
    for line in kb_text.splitlines():
        line = line.strip("- ").strip()
        if len(line) >= 12:
            entries.append({"title": "知识库", "text": line})
    # Dedup identical texts (static facts appear in both sources).
    seen, unique = set(), []
    for entry in entries:
        if entry["text"] not in seen:
            seen.add(entry["text"])
            unique.append(entry)
    return unique


def retrieve_sources(db: Session, query: str, limit: int = 3) -> list[dict]:
    """Top KB entries by token-overlap similarity (Jaccard-ish,
    query coverage). Returns [{title, text, similarity}]."""
    query_tokens = _tokens(query)
    if not query_tokens:
        return []
    scored = []
    for entry in kb_entries(db):
        entry_tokens = _tokens(entry["text"])
        if not entry_tokens:
            continue
        overlap = len(query_tokens & entry_tokens)
        if not overlap:
            continue
        similarity = round(overlap / len(query_tokens), 3)
        scored.append({**entry, "similarity": similarity})
    scored.sort(key=lambda e: -e["similarity"])
    return scored[:limit]


def is_substantive(query: str) -> bool:
    return len(_tokens(query)) >= 3


# ---- Draft pipeline ----

def prepare_draft(
    db: Session,
    *,
    channel: str,
    conversation_ref: str,
    user_id: int | None,
    customer_text: str,
    draft_fn,
) -> dict:
    """Run one guarded draft. draft_fn(sources) -> draft text.

    Returns {draft, blocked, block_reasons, sources, confidence,
    insufficient, log_id}. Never sends anything.
    """
    pre_hits = check_blocklist(db, customer_text)
    sources = retrieve_sources(db, customer_text)
    confidence = sources[0]["similarity"] if sources else 0.0
    threshold = similarity_threshold(db)
    insufficient = (
        is_substantive(customer_text) and confidence < threshold
        and not pre_hits
    )
    if insufficient:
        log = AiDraftLog(
            channel=channel,
            conversation_ref=str(conversation_ref or "")[:120],
            user_id=user_id,
            blocked=False,
            blocked_reasons="[]",
            sources_json=json.dumps(
                [{"title": s["title"], "similarity": s["similarity"]}
                 for s in sources],
                ensure_ascii=False,
            ),
            similarity=confidence,
            draft_text="",
            outcome=OUTCOME_INSUFFICIENT,
            decided_at=datetime.utcnow(),
        )
        db.add(log)
        db.commit()
        db.refresh(log)
        return {
            "draft": "",
            "blocked": False,
            "block_reasons": [],
            "pre_hits": pre_hits,
            "sources": [
                {"title": s["title"], "similarity": s["similarity"]}
                for s in sources
            ],
            "confidence": confidence,
            "insufficient": True,
            "message": "资料不足，建议人工回复",
            "log_id": log.id,
        }
    draft = draft_fn(sources)
    post_hits = check_blocklist(db, draft)
    reasons = []
    seen = set()
    for hit in pre_hits + post_hits:
        if hit["category"] not in seen:
            seen.add(hit["category"])
            reasons.append(hit)
    blocked = bool(post_hits)
    log = AiDraftLog(
        channel=channel,
        conversation_ref=str(conversation_ref or "")[:120],
        user_id=user_id,
        blocked=blocked,
        blocked_reasons=json.dumps(
            [f"{h['label']}（{h['term']}）" for h in reasons],
            ensure_ascii=False,
        ),
        sources_json=json.dumps(
            [{"title": s["title"], "similarity": s["similarity"]}
             for s in sources],
            ensure_ascii=False,
        ),
        similarity=confidence,
        draft_text=draft or "",
        outcome=OUTCOME_PENDING,
    )
    db.add(log)
    db.commit()
    db.refresh(log)
    return {
        "draft": draft,
        "blocked": blocked,
        "block_reasons": [
            f"{h['label']}（{h['term']}）" for h in reasons
        ],
        "pre_hits": pre_hits,
        "sources": [
            {"title": s["title"], "similarity": s["similarity"]}
            for s in sources
        ],
        "confidence": confidence,
        "insufficient": False,
        "message": "",
        "log_id": log.id,
    }


def record_outcome(db: Session, log_id: int, outcome: str) -> bool:
    if outcome not in ("sent", "edited", "discarded"):
        return False
    log = db.get(AiDraftLog, log_id)
    if log is None or log.outcome != OUTCOME_PENDING:
        return False
    log.outcome = outcome
    log.decided_at = datetime.utcnow()
    db.add(log)
    db.commit()
    return True
