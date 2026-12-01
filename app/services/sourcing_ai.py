"""AI listing-copy generation for sourcing items (Agnes, free).

One draft per (sourcing item, target platform), stored in
SourcingPlatformCopy. Generation only ever writes drafts: nothing is
auto-approved, and a re-generation never overwrites an approved copy
(it lands in the draft_* fields beside it for a human to approve or
discard). The Russian title (name_ru, OZON) is never generated — it
stays a human-filled item field.

Prompt rules come from the platform's own template JSON first
(columns / max lengths). Title limits the template does not declare
were verified against the platforms' own documentation:

- MercadoLibre 60 — category settings (max_title_length): 60 in most
  categories, never below 60 (Mercado Libre developer docs).
- OZON 255 — Ozon seller guidance: product titles up to 255 chars.
- Fruugo 100 — Fruugo Good Data Guide: "limit it to 100 characters".
- eMAG 255 — eMAG Marketplace API: name is a 1–255 character string.

Everything else comes from the template files themselves (Amazon 200,
Etsy 140, Walmart 500, Lazada 255, Allegro 75, Coupang 100).

Copy is written in English for every platform (OZON uses the English
title, name_en); the seller localises before uploading where needed.
Only facts present on the item are ever used — a missing fact is left
empty, never invented.
"""

import json
from datetime import datetime

from app.models.platform_export import TARGET_PLATFORMS
from app.services import ai_chain
from app.services.platform_export import load_template

# Title character limits per platform. Template-declared first; the
# four the templates do not declare are documented above.
PLATFORM_TITLE_LIMITS = {
    "Amazon": 200,
    "Etsy": 140,
    "Walmart": 500,
    "Lazada": 255,
    "Allegro": 75,
    "Coupang": 100,
    "OZON": 255,
    "MercadoLibre": 60,
    "Fruugo": 100,
    "eMAG": 255,
}

# Attribute keys the copy carries per platform (stored in
# SourcingPlatformCopy.attributes_json). Keys map to item fields of
# the same name in the export resolver.
PLATFORM_ATTRIBUTES = {
    "Amazon": [],
    "Etsy": ["tags"],
    "Lazada": ["highlights", "box_contents"],
    "OZON": [],
    "Walmart": [],
    "MercadoLibre": [],
    "Coupang": [],
    "Fruugo": [],
    "Allegro": [],
    "eMAG": [],
}

# Bullet columns per platform, from the template JSON (Amazon has 5).
_MAX_BULLETS = 5


def _title_limit(template: dict, platform: str) -> int:
    """Title limit: the template's declared max_length, else the
    verified platform limit."""
    for col in template.get("columns", []):
        if col.get("source") == "item:title" and col.get("max_length"):
            try:
                return int(col["max_length"])
            except (TypeError, ValueError):
                pass
    return PLATFORM_TITLE_LIMITS.get(platform, 200)


def _description_limit(template: dict) -> int | None:
    for col in template.get("columns", []):
        if col.get("source") == "item:description" and col.get("max_length"):
            try:
                return int(col["max_length"])
            except (TypeError, ValueError):
                pass
    return None


def _bullet_count(template: dict) -> int:
    count = 0
    for col in template.get("columns", []):
        source = col.get("source") or ""
        if source.startswith("item:bullet_"):
            count += 1
    return min(count, _MAX_BULLETS)


def _tags_rule(template: dict) -> tuple[int | None, int | None]:
    """(max items, max chars per item) for the item:tags column."""
    for col in template.get("columns", []):
        if col.get("source") == "item:tags":
            try:
                max_items = (
                    int(col["list_max_items"]) if col.get("list_max_items") else None
                )
            except (TypeError, ValueError):
                max_items = None
            try:
                max_item = (
                    int(col["list_max_item_length"])
                    if col.get("list_max_item_length")
                    else None
                )
            except (TypeError, ValueError):
                max_item = None
            return max_items, max_item
    return None, None


def _item_facts(item) -> str:
    """The item's real data as a fact sheet. Only non-empty facts are
    listed; anything missing is simply absent — the prompt forbids
    inventing it."""
    facts = []
    if (item.title or "").strip():
        facts.append(f"Title (generic): {item.title.strip()}")
    if (item.description or "").strip():
        facts.append(f"Description (generic): {item.description.strip()}")
    if (item.brand or "").strip():
        facts.append(f"Brand: {item.brand.strip()}")
    if (item.category or "").strip():
        facts.append(f"Category: {item.category.strip()}")
    if (item.gtin or "").strip():
        facts.append(f"GTIN/barcode: {item.gtin.strip()}")
    if item.weight_kg is not None:
        facts.append(f"Weight: {float(item.weight_kg)} kg")
    dims = [
        f"{float(v)} cm"
        for v in (item.length_cm, item.width_cm, item.height_cm)
        if v is not None
    ]
    if dims:
        facts.append("Dimensions (L x W x H): " + " x ".join(dims))
    if (item.country_of_origin or "").strip():
        facts.append(f"Country of origin: {item.country_of_origin.strip()}")
    bullets = item.bullets or []
    if bullets:
        facts.append("Feature bullets (generic): " + "; ".join(bullets))
    if (item.highlights or "").strip():
        facts.append(f"Highlights (generic): {item.highlights.strip()}")
    if (item.box_contents or "").strip():
        facts.append(f"What's in the box: {item.box_contents.strip()}")
    if (item.tags or "").strip():
        facts.append(f"Tags (generic): {item.tags.strip()}")
    if item.stock_qty is not None:
        facts.append(f"Stock on hand: {item.stock_qty}")
    return "\n".join(facts)


def build_copy_messages(item, platform: str) -> list[dict]:
    """Prompt (OpenAI-style messages) for one item + target platform.

    Raises AIChainError when the item has too little to work with.
    """
    template = load_template(platform)
    facts = _item_facts(item)
    if not (item.title or "").strip() and not (item.description or "").strip():
        raise ai_chain.AIChainError("请先填写商品标题或描述，AI 才能生成上架文案。")
    title_limit = _title_limit(template, platform)
    desc_limit = _description_limit(template)
    bullet_count = _bullet_count(template)
    attr_keys = PLATFORM_ATTRIBUTES.get(platform, [])
    max_tags, max_tag_len = _tags_rule(template)

    rules = [
        f"Title: at most {title_limit} characters, most important keywords first.",
    ]
    if desc_limit:
        rules.append(f"Description: plain text, at most {desc_limit} characters.")
    else:
        rules.append("Description: plain text, concise (a few sentences).")
    if bullet_count:
        rules.append(
            f"Bullets: up to {bullet_count} short feature bullets, one feature each."
        )
    if "tags" in attr_keys and max_tags:
        rules.append(
            f"Tags: at most {max_tags} tags, each at most {max_tag_len or 20} "
            "characters, comma-separated, no duplicates."
        )
    if "highlights" in attr_keys:
        rules.append("Highlights: one key selling point per line.")
    if "box_contents" in attr_keys:
        rules.append("Box contents: state exactly what the buyer receives.")
    if platform == "OZON":
        rules.append(
            "Write the listing in English (this is the English title, "
            "name_en). Do NOT write a Russian title — the Russian title "
            "is filled in by a human and must never be machine-translated."
        )
    if platform == "Allegro":
        rules.append("Title: 12-75 characters and at least 3 words.")
    if platform == "MercadoLibre":
        rules.append(
            "Title: Brand + product + model + main attributes, at least "
            "3 words, no punctuation or symbols. Description: plain text, "
            "no HTML or emoji."
        )
    if platform == "Fruugo":
        rules.append(
            "Title: title case, brand + model/part number, no price, "
            "shipping, stock or promotional text. Description: plain "
            "text, no URLs, emails, phone numbers or prices."
        )
    if platform == "eMAG":
        rules.append(
            "Title format: product type, brand, model, attributes "
            "(colour/size/capacity), separated by commas. No adjectives "
            "like 'amazing', no ALL-CAPS words, no abbreviations."
        )

    schema_keys = ['"title"', '"description"']
    if bullet_count:
        schema_keys.append('"bullets"')
    if attr_keys:
        schema_keys.append('"attributes"')
    schema = "{" + ", ".join(schema_keys) + "}"
    attr_note = ""
    if attr_keys:
        attr_note = (
            " \"attributes\" is an object with exactly these keys: "
            + ", ".join(f'"{k}"' for k in attr_keys)
            + " (omit a key when you have no facts for it)."
        )

    system = (
        f"You write marketplace listing copy for {platform}. Write in "
        "English, factual only — use ONLY the facts given below. Do not "
        "invent specifications, certifications, features, materials, "
        "prices, or anything else. If a fact is missing, leave that "
        "field empty rather than guessing. Return ONLY a JSON object "
        f"with this shape: {schema}.{attr_note}"
    )
    user = (
        f"Write the {platform} listing copy for this product, following "
        "these rules:\n- " + "\n- ".join(rules) + "\n\nFacts:\n" + facts
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def parse_copy_response(text: str, platform: str) -> dict:
    """Parse Agnes' JSON reply into copy fields.

    Returns {"title", "description", "bullets", "attributes"}. The
    title is hard-truncated to the platform limit so generated copy
    can never fail the export's length check. Any "name_ru" key the
    model returns is dropped — the Russian title is never generated.
    """
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`").strip()
        if raw.lower().startswith("json"):
            raw = raw[4:].strip()
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        raise ai_chain.AIChainError("AI 返回的内容无法解析为文案，请重试。")
    if not isinstance(data, dict):
        raise ai_chain.AIChainError("AI 返回的内容无法解析为文案，请重试。")
    limit = _title_limit(load_template(platform), platform)
    title = str(data.get("title") or "").strip()
    if len(title) > limit:
        title = title[:limit].rstrip()
    description = str(data.get("description") or "").strip()
    bullets = data.get("bullets") or []
    if not isinstance(bullets, list):
        bullets = []
    bullets = [str(b).strip() for b in bullets if str(b).strip()][: _MAX_BULLETS]
    attrs = data.get("attributes") or {}
    if not isinstance(attrs, dict):
        attrs = {}
    allowed = set(PLATFORM_ATTRIBUTES.get(platform, []))
    cleaned = {}
    for key in allowed:
        value = str(attrs.get(key) or "").strip()
        if not value:
            continue
        if key == "tags":
            _, max_tag_len = _tags_rule(load_template(platform))
            cap = max_tag_len or 20
            parts = [p.strip()[:cap] for p in value.split(",") if p.strip()]
            # Etsy template: at most 13 tags.
            parts = parts[:13]
            value = ", ".join(parts)
        cleaned[key] = value
    return {
        "title": title,
        "description": description,
        "bullets": bullets,
        "attributes": cleaned,
    }


def generate_copies(db, item, platforms: list[str]) -> tuple[list, dict]:
    """Generate drafts for one item + target platforms.

    Returns (rows, errors): rows are the SourcingPlatformCopy rows
    created/updated; errors maps platform -> human-readable reason for
    platforms that failed (one failure never blocks the others).
    Approved copies are never overwritten — a re-generation lands in
    the draft_* fields beside them.
    """
    from app.models import SourcingPlatformCopy

    results: list = []
    errors: dict = {}
    for platform in platforms or []:
        platform = (platform or "").strip()
        if platform not in TARGET_PLATFORMS:
            errors[platform or "?"] = "未知平台"
            continue
        if platform == (item.source_platform or "").strip():
            errors[platform] = "来源平台不能作为目标平台"
            continue
        try:
            messages = build_copy_messages(item, platform)
            # The chain reports which leg served; the copy row keeps
            # that leg's model name (was always Agnes's model).
            text, _provider, model = ai_chain.complete_with_provider(
                messages, max_tokens=1500
            )
            data = parse_copy_response(text, platform)
        except ai_chain.AIChainError as e:
            errors[platform] = str(e)
            continue
        row = (
            db.query(SourcingPlatformCopy)
            .filter(
                SourcingPlatformCopy.sourcing_item_id == item.id,
                SourcingPlatformCopy.platform == platform,
            )
            .first()
        )
        if row is None:
            row = SourcingPlatformCopy(
                sourcing_item_id=item.id, platform=platform, status="draft"
            )
            db.add(row)
        if row.status == "approved":
            # Approved copy stays untouched; the new version waits in
            # the draft fields for a human to approve or discard.
            row.draft_title = data["title"]
            row.draft_bullets = data["bullets"]
            row.draft_description = data["description"]
            row.draft_attributes = data["attributes"]
            row.draft_model = model
            row.draft_created_at = datetime.utcnow()
        else:
            row.title = data["title"]
            row.bullets = data["bullets"]
            row.description = data["description"]
            row.attributes = data["attributes"]
            row.model = model
            row.status = "draft"
        db.add(row)
        results.append(row)
    db.commit()
    return results, errors


def approve_copy(db, row) -> None:
    """Approve a draft (or promote a pending re-generation).

    - status draft: the draft becomes the approved copy.
    - status approved with a pending draft: the pending draft replaces
      the approved copy; the approved copy is only replaced at this
      explicit moment, never by generation itself.
    """
    if row.status == "draft":
        row.status = "approved"
    elif row.status == "approved" and row.has_pending_draft:
        row.title = row.draft_title
        row.bullets = row.draft_bullets
        row.description = row.draft_description
        row.attributes = row.draft_attributes
        if row.draft_model:
            row.model = row.draft_model
        row.draft_title = ""
        row.draft_bullets = []
        row.draft_description = ""
        row.draft_attributes = {}
        row.draft_model = ""
        row.draft_created_at = None
    db.add(row)
    db.commit()


def discard_draft(db, row) -> None:
    """Drop a pending re-generation; the approved copy is untouched."""
    row.draft_title = ""
    row.draft_bullets = []
    row.draft_description = ""
    row.draft_attributes = {}
    row.draft_model = ""
    row.draft_created_at = None
    db.add(row)
    db.commit()


def save_draft_edits(db, row, title: str, description: str, bullets: list,
                     attributes: dict) -> None:
    """Save the human's edits to a draft.

    A draft-status row is edited in place. An approved row is never
    edited in place — the edits become a pending draft beside it, to
    be approved (or discarded) explicitly.
    """
    title = (title or "").strip()
    description = (description or "").strip()
    bullets = [str(b).strip() for b in (bullets or []) if str(b).strip()][
        : _MAX_BULLETS
    ]
    attributes = {
        str(k): str(v).strip()
        for k, v in (attributes or {}).items()
        if str(v).strip()
    }
    if row.status == "draft":
        row.title = title
        row.bullets = bullets
        row.description = description
        row.attributes = attributes
    else:
        row.draft_title = title
        row.draft_bullets = bullets
        row.draft_description = description
        row.draft_attributes = attributes
        row.draft_model = ""
        row.draft_created_at = datetime.utcnow()
    db.add(row)
    db.commit()
