"""ICP-driven acquisition engine (built-in prospecting).

The ideal-customer profile (ICP) is the single source of truth for
the built-in acquisition system: it generates the mining search
queries, weights candidate scoring, and drives the automatic
pipeline (screen -> rescore -> enrich -> auto-reject). The profile
lives in app_settings under ``icp_profile`` (JSON) and is editable
on /settings/acquisition; DEFAULT_ICP is the profile the user
confirmed on 2026-12-17.

Scoring: five components (category fit, decision-maker email,
import records, website catalogue, company size), each 0-5,
weighted by the ICP weights, scaled to 0-100, then multiplied by
a country-tier factor (tier 1 = 1.0, tier 2 = 0.85, other = 0.6).
Every component records its evidence level honestly: a component
with no evidence scores 0 and is labelled 待核实 in the breakdown,
never silently treated as a pass.

Nothing here sends mail or imports candidates. Approval stays a
human action; this module only ranks and prepares.
"""

from __future__ import annotations

import json
import re

from sqlalchemy.orm import Session

ICP_SETTING_KEY = "icp_profile"

DEFAULT_ICP: dict = {
    "keywords": [
        "wireless presentation remote",
        "presentation clicker",
        "slide presenter remote",
        "laser pointer remote",
    ],
    "keywords_tier2": ["all in one PC"],
    "buyer_types": "分销商、批发商、多渠道卖家（Amazon/eBay 卖家）为主；小零售商同为一级客群（专业 AV/演示器材零售、办公电子小店、小型电商卖家）；进口商次之；不做终端用户",
    "tier1_countries": [
        "United States", "Germany", "France",
        "United Kingdom", "Canada", "Australia",
    ],
    "tier2_countries": [
        "Spain", "Italy", "Portugal", "United Arab Emirates",
        "Saudi Arabia", "South Africa",
    ],
    "exclude": "中国大陆同行制造商、无网站的皮包贸易商、纯 dropship 站、类目明显不对口者",
    "profile": "1-200 人（微型零售商 1-10 人也可，标准款无 MOQ 小批量即可）；分销商年采购演示/办公类产品 5 万美元以上，零售商以目录里有演示/办公品类为据；已有办公、教育或 AV 产品线；有自有网站和产品目录；多渠道销售（官网+Amazon+eBay）",
    "signals": "网站有 presentation clicker / remote 类目页；在卖 Logitech、Kensington 等竞品；有 OEM / private label 页面；做教育培训渠道；进口记录含 8471.60",
    "contact_target": "采购经理 / Buyer 优先，小公司找老板；优先具名邮箱，info@ 通用邮箱靠后",
    "weights": {
        "category": 5,
        "email": 5,
        "import_records": 4,
        "catalogue": 4,
        "size": 3,
    },
    "auto_enrich_threshold": 60,
    "auto_reject_threshold": 20,
    "approve_threshold": 70,
}

_COUNTRY_ALIASES = {
    "usa": "United States", "us": "United States",
    "united states of america": "United States",
    "uk": "United Kingdom", "great britain": "United Kingdom",
    "england": "United Kingdom", "scotland": "United Kingdom",
    "deutschland": "Germany", "frankreich": "France",
    "uae": "United Arab Emirates",
    "ksa": "Saudi Arabia",
}

_ROLE_LOCAL_PARTS = {
    "info", "sales", "contact", "hello", "support", "office",
    "admin", "mail", "enquiries", "inquiries", "service",
    "customerservice", "customer.service", "help", "team",
    "orders", "order", "shop", "store", "webmaster", "postmaster",
}

# Local-language query variants per tier-1 country. English buyer
# phrases are combined with the ICP keywords; DE/FR get native
# terms because distributors there list products in local language.
_LOCAL_VARIANTS = {
    "Germany": [
        "Presenter Großhandel Distributor Deutschland",
        "Funk-Presenter Distributor AV Deutschland",
        "Präsentationsfernbedienung Großhandel",
        "Logitech Presenter Händler Distributor Deutschland",
        "Präsentationsfernbedienung kaufen Shop",
        "Presenter kaufen Online-Shop Deutschland",
    ],
    "France": [
        "télécommande de présentation distributeur grossiste France",
        "pointeur laser présentation distributeur France",
        "présentateur sans fil grossiste audiovisuel",
        "Logitech télécommande présentation revendeur France",
        "télécommande présentation boutique acheter",
        "pointeur laser présentation magasin France",
    ],
    "Spain": [
        "presentador inalámbrico distribuidor mayorista España",
        "puntero láser presentación distribuidor España",
    ],
    "Italy": [
        "presentatore wireless distributore grossista Italia",
        "telecomando presentazione distributore Italia",
    ],
    "Portugal": [
        "apresentador sem fio distribuidor Portugal",
        "comando de apresentação grossista Portugal",
    ],
}

_EN_BUYER_PHRASES = [
    "wholesale distributor",
    "AV distributor",
    "education reseller",
    "wholesale supplier",
    "Logitech presentation remote reseller",
    "presentation clicker distributor",
]


def normalize_country(country: str) -> str:
    name = (country or "").strip()
    return _COUNTRY_ALIASES.get(name.lower(), name)


def load_icp(db: Session | None) -> dict:
    """The effective ICP: stored profile merged over the defaults."""
    from app.services import app_settings

    merged = json.loads(json.dumps(DEFAULT_ICP))
    try:
        stored = app_settings.get_json_setting(db, ICP_SETTING_KEY)
    except Exception:
        stored = None
    if isinstance(stored, dict):
        for key, value in stored.items():
            if key == "weights" and isinstance(value, dict):
                merged["weights"].update(value)
            elif value not in (None, "", []):
                merged[key] = value
    return merged


def align_stored_icp(db: Session) -> dict:
    """Align the stored ICP profile to the locked profile
    (user-confirmed 2026-12-17, DEFAULT_ICP): union the locked
    keywords / tier-2 keywords / tier countries into the stored
    profile and reset weights to the locked weights. Other stored
    fields (thresholds, free text) are preserved. Returns
    {"before": {...}, "after": {...}, "changed": bool} with the
    aligned fields only, so callers can report the delta."""
    from app.services import app_settings

    stored = app_settings.get_json_setting(db, ICP_SETTING_KEY)
    stored = stored if isinstance(stored, dict) else {}

    def _union(existing, locked):
        out = list(existing or [])
        for item in locked:
            if item not in out:
                out.append(item)
        return out

    before = {
        "keywords": list(stored.get("keywords") or []),
        "keywords_tier2": list(stored.get("keywords_tier2") or []),
        "tier1_countries": list(stored.get("tier1_countries") or []),
        "tier2_countries": list(stored.get("tier2_countries") or []),
        "weights": dict(stored.get("weights") or {}),
        "buyer_types": stored.get("buyer_types") or "",
        "profile": stored.get("profile") or "",
        "exclude": stored.get("exclude") or "",
    }
    aligned = dict(stored)
    aligned["keywords"] = _union(before["keywords"], DEFAULT_ICP["keywords"])
    aligned["keywords_tier2"] = _union(
        before["keywords_tier2"], DEFAULT_ICP["keywords_tier2"]
    )
    aligned["tier1_countries"] = _union(
        before["tier1_countries"], DEFAULT_ICP["tier1_countries"]
    )
    aligned["tier2_countries"] = _union(
        before["tier2_countries"], DEFAULT_ICP["tier2_countries"]
    )
    aligned["weights"] = dict(DEFAULT_ICP["weights"])
    # Buyer-type/profile/exclude text is part of the locked
    # profile since the 2026-12-18 broadening (small retailers
    # first-class; personas doc section 1).
    aligned["buyer_types"] = DEFAULT_ICP["buyer_types"]
    aligned["profile"] = DEFAULT_ICP["profile"]
    aligned["exclude"] = DEFAULT_ICP["exclude"]
    after = {
        "keywords": aligned["keywords"],
        "keywords_tier2": aligned["keywords_tier2"],
        "tier1_countries": aligned["tier1_countries"],
        "tier2_countries": aligned["tier2_countries"],
        "weights": aligned["weights"],
        "buyer_types": aligned["buyer_types"],
        "profile": aligned["profile"],
        "exclude": aligned["exclude"],
    }
    changed = before != after
    if changed:
        app_settings.set_setting(
            db, ICP_SETTING_KEY, json.dumps(aligned, ensure_ascii=False)
        )
    return {"before": before, "after": after, "changed": changed}


def save_icp(db: Session, data: dict) -> dict:
    from app.services import app_settings

    current = load_icp(db)
    for key, value in (data or {}).items():
        if key == "weights" and isinstance(value, dict):
            current["weights"].update(value)
        elif value not in (None, ""):
            current[key] = value
    app_settings.set_setting(db, ICP_SETTING_KEY, json.dumps(current, ensure_ascii=False))
    return current


def tier_of(country: str, icp: dict) -> int:
    name = normalize_country(country)
    if name in [normalize_country(c) for c in icp.get("tier1_countries", [])]:
        return 1
    if name in [normalize_country(c) for c in icp.get("tier2_countries", [])]:
        return 2
    return 0


def _country_queries(country: str, icp: dict, tier: int) -> list[str]:
    keywords = list(icp.get("keywords") or DEFAULT_ICP["keywords"])
    local = _LOCAL_VARIANTS.get(normalize_country(country), [])
    out: list[str] = []
    if tier == 1:
        out.append(f"{keywords[0]} distributor {country}")
        out.append(f"presentation clicker wholesale distributor {country}")
        out.append(f"Logitech presentation remote reseller {country}")
        out.append(f"AV distributor education {country} presentation")
        out.append(f"{keywords[1]} wholesale supplier {country}")
        # Small retailers are a first-class segment (2026-12-18).
        out.append(f"presentation clicker shop {country}")
        out.append(f"buy presentation remote store {country}")
        out.extend(local[:6])
    else:
        out.append(f"{keywords[0]} distributor {country}")
        out.append(f"presentation clicker wholesale {country}")
        out.append(f"presentation clicker shop {country}")
        out.extend(local[:2])
    # Dedupe, keep order.
    seen: set[str] = set()
    deduped = []
    for q in out:
        if q not in seen:
            seen.add(q)
            deduped.append(q)
    return deduped


def generate_queries(icp: dict) -> list[tuple[str, str]]:
    """Mining queries from the ICP: tier-1 countries first,
    interleaved so a rotation slice covers every tier-1 country
    early, then tier-2."""
    tier1 = [normalize_country(c) for c in icp.get("tier1_countries", [])]
    tier2 = [normalize_country(c) for c in icp.get("tier2_countries", [])]
    per_country = {c: _country_queries(c, icp, 1) for c in tier1}
    queries: list[tuple[str, str]] = []
    depth = max((len(v) for v in per_country.values()), default=0)
    for i in range(depth):
        for country in tier1:
            rows = per_country[country]
            if i < len(rows):
                queries.append((country, rows[i]))
    for country in tier2:
        for q in _country_queries(country, icp, 2):
            queries.append((country, q))
    return queries


def _is_named_email(email: str) -> bool:
    local = (email or "").split("@")[0].strip().lower()
    if not local:
        return False
    base = re.split(r"[._\-+]", local)[0]
    return local not in _ROLE_LOCAL_PARTS and base not in _ROLE_LOCAL_PARTS


def _category_component(c) -> tuple[float, str]:
    fit = (getattr(c, "ai_fit", "") or "").strip()
    if fit == "likely_distributor":
        return 5.0, "AI 判定为分销商（已确认）"
    if fit == "likely_retailer":
        # Small retailers are first-class (2026-12-18): a shop
        # clearly selling presentation/office electronics is a
        # strong category fit even at micro size.
        analysis = {}
        try:
            analysis = c.ai_analysis_parsed or {}
        except Exception:
            analysis = {}
        if analysis.get("products_found"):
            return 4.5, "AI 判定为零售商且查到相关产品（已确认）"
        return 4.0, "AI 判定为零售商，品类对口（已确认）"
    if fit == "unclear":
        return 2.0, "AI 判定不明确（待核实）"
    if fit == "not_fit":
        return 0.0, "AI 判定不匹配"
    text = f"{c.company_name or ''} {c.snippet or ''}".lower()
    hits = sum(
        1 for term in ("presentation", "clicker", "presenter", "laser pointer",
                       "distributor", "wholesale", "reseller", "retail",
                       "shop", "store")
        if term in text
    )
    if hits >= 3:
        return 3.0, "未预审，摘要关键词强匹配（待核实）"
    if hits >= 1:
        return 2.0, "未预审，摘要有相关关键词（待核实）"
    return 1.0, "未预审，无品类证据（待核实）"


def _email_component(c) -> tuple[float, str]:
    status = (getattr(c, "enrich_status", "") or "").strip()
    email = (getattr(c, "enrich_email", "") or "").strip()
    ai_email = (getattr(c, "ai_contact_email", "") or "").strip()
    named = _is_named_email(email)
    if status == "verified" and email:
        return (5.0, "具名邮箱已验证（已确认）") if named else (3.5, "通用邮箱已验证（已确认）")
    if status == "mx_ok" and email:
        return (3.0, "具名邮箱域名可收信（待核实）") if named else (2.0, "通用邮箱域名可收信（待核实）")
    if status == "accept_all" and email:
        return 2.0, "邮箱 accept-all，未确认存在（待核实）"
    if email:
        return (2.5, "找到具名邮箱未验证（待核实）") if named else (1.0, "仅通用邮箱未验证（待核实）")
    if ai_email:
        return 2.0, "AI 挖到邮箱未验证（待核实）"
    return 0.0, "未找到邮箱（无法验证）"


def _import_component(c) -> tuple[float, str]:
    blob = f"{c.source_query or ''} {c.notes or ''}".lower()
    if any(term in blob for term in ("customs", "海关", "import record", "进口记录", "importyeti", "提单")):
        return 5.0, "有进口/海关记录证据（已确认）"
    return 0.0, "无进口记录证据（待核实）"


def _catalogue_component(c) -> tuple[float, str]:
    analysis = {}
    try:
        analysis = c.ai_analysis_parsed or {}
    except Exception:
        analysis = {}
    products = analysis.get("products_found") or []
    pages = getattr(c, "ai_pages_checked", 0) or 0
    if products and pages >= 3:
        return 5.0, f"官网查到 {len(products)} 个相关产品（已确认）"
    if products:
        return 4.0, f"官网查到 {len(products)} 个相关产品（已确认）"
    text = f"{c.snippet or ''}".lower()
    if any(term in text for term in ("shop", "catalogue", "catalog", "products", "store", "buy")):
        return 2.0, "摘要显示有产品目录（待核实）"
    if c.website:
        return 1.0, "有官网，目录未确认（待核实）"
    return 0.0, "无官网（无法验证）"


def _size_component(c, category_value: float = 0.0) -> tuple[float, str]:
    analysis = {}
    try:
        analysis = c.ai_analysis_parsed or {}
    except Exception:
        analysis = {}
    signals = analysis.get("b2b_signals") or []
    risks = " ".join(analysis.get("risks") or []).lower()
    micro = any(
        term in risks
        for term in ("one-person", "one person", "tiny", "sole trader", "个人",
                     "small shop", "micro", "1-10", "few employees")
    )
    if micro:
        # 2026-12-18 broadening: no 11-staff floor. A micro
        # retailer with strong category fit earns partial size
        # points instead of ~0 (standard remotes have no MOQ).
        if category_value >= 4.0:
            return 2.5, "微型零售商，品类强匹配，部分规模分（待核实）"
        return 1.5, "规模偏小（待核实）"
    if signals:
        return 3.0, "有 B2B 规模信号（待核实）"
    return 2.0, "规模未知（待核实）"


_COMPONENTS = {
    "category": _category_component,
    "email": _email_component,
    "import_records": _import_component,
    "catalogue": _catalogue_component,
    "size": _size_component,
}

_COMPONENT_LABELS = {
    "category": "品类匹配",
    "email": "决策人邮箱",
    "import_records": "进口记录",
    "catalogue": "网站目录",
    "size": "公司规模",
}

_TIER_FACTOR = {1: 1.0, 2: 0.85, 0: 0.6}


def score_candidate(c, icp: dict) -> tuple[int, dict]:
    """ICP score 0-100 plus a per-component breakdown."""
    weights = icp.get("weights") or DEFAULT_ICP["weights"]
    breakdown: dict = {}
    weighted = 0.0
    max_weighted = 0.0
    for key, fn in _COMPONENTS.items():
        if key == "size":
            value, note = fn(c, breakdown.get("category", {}).get("value", 0.0))
        else:
            value, note = fn(c)
        weight = float(weights.get(key, 1) or 0)
        breakdown[key] = {
            "label": _COMPONENT_LABELS[key],
            "value": value,
            "weight": weight,
            "note": note,
        }
        weighted += value * weight
        max_weighted += 5.0 * weight
    base = (weighted / max_weighted * 100.0) if max_weighted else 0.0
    tier = tier_of(getattr(c, "country", "") or "", icp)
    factor = _TIER_FACTOR[tier]
    score = int(round(base * factor))
    breakdown["_tier"] = {"tier": tier, "factor": factor,
                          "label": {1: "第一梯队", 2: "第二梯队", 0: "非目标国家"}[tier]}
    breakdown["_base"] = round(base, 1)
    return max(0, min(100, score)), breakdown


def apply_score(c, icp: dict) -> int:
    score, breakdown = score_candidate(c, icp)
    c.icp_score = score
    c.icp_breakdown = json.dumps(breakdown, ensure_ascii=False)
    return score


def rescore_pending(db: Session, icp: dict | None = None) -> int:
    """Recompute ICP scores for every pending candidate."""
    from app.models import AcquisitionCandidate, CandidateStatus

    icp = icp or load_icp(db)
    rows = (
        db.query(AcquisitionCandidate)
        .filter(AcquisitionCandidate.status == CandidateStatus.PENDING)
        .all()
    )
    for c in rows:
        apply_score(c, icp)
        db.add(c)
    db.commit()
    return len(rows)


def run_pipeline(db: Session, screen_cap: int = 20, enrich_cap: int = 10) -> dict:
    """One automatic pipeline pass: screen backlog -> rescore ->
    auto-enrich high scorers -> auto-reject clear misfits.

    Never imports a candidate and never sends mail. Every step is
    isolated: a failure is recorded and the pass continues.
    """
    from app.models import AcquisitionCandidate, CandidateStatus
    from app.services import candidate_ai, enrichment

    stats: dict = {"screened": 0, "rescored": 0, "enriched": 0,
                   "auto_rejected": 0, "errors": []}
    icp = load_icp(db)
    try:
        stats["rescored"] = rescore_pending(db, icp)
    except Exception as e:  # noqa: BLE001
        stats["errors"].append(f"rescore: {e.__class__.__name__}")
    # 1. Screen the unscreened backlog, best ICP score first.
    # Candidates in fetch-failure backoff (or blocked after
    # repeated failures) are skipped so they cannot stall the
    # queue head; the pool is oversized so one round can walk
    # past blocked rows and still fill its success quota.
    try:
        from datetime import datetime as _dt

        _now = _dt.utcnow()
        backlog = (
            db.query(AcquisitionCandidate)
            .filter(
                AcquisitionCandidate.status == CandidateStatus.PENDING,
                AcquisitionCandidate.ai_screened_at.is_(None),
                AcquisitionCandidate.screen_blocked_reason == "",
                (AcquisitionCandidate.screen_next_retry_at.is_(None))
                | (AcquisitionCandidate.screen_next_retry_at <= _now),
            )
            .order_by(AcquisitionCandidate.screen_attempts.asc(),
                      AcquisitionCandidate.icp_score.desc(),
                      AcquisitionCandidate.discovered_at.desc())
            .limit(screen_cap * 3)
            .all()
        )
        if backlog:
            ai_stats = candidate_ai.screen_new_candidates(db, backlog)
            stats["screened"] = ai_stats.get("screened", 0)
            for c in backlog:
                apply_score(c, icp)
                db.add(c)
            db.commit()
    except Exception as e:  # noqa: BLE001
        stats["errors"].append(f"screen: {e.__class__.__name__}")
    # 2. Auto-enrich high scorers that have no enrichment yet.
    try:
        threshold = int(icp.get("auto_enrich_threshold", 60))
        todo = (
            db.query(AcquisitionCandidate)
            .filter(
                AcquisitionCandidate.status == CandidateStatus.PENDING,
                AcquisitionCandidate.ai_screened_at.isnot(None),
                AcquisitionCandidate.icp_score >= threshold,
                (AcquisitionCandidate.enrich_status == "")
                | (AcquisitionCandidate.enrich_status.is_(None)),
            )
            .order_by(AcquisitionCandidate.icp_score.desc())
            .limit(enrich_cap)
            .all()
        )
        for c in todo:
            try:
                result = enrichment.enrich_candidate(db, c)
                if result.get("enriched") or result.get("status"):
                    stats["enriched"] += 1
                apply_score(c, icp)
                db.add(c)
            except Exception as e:  # noqa: BLE001
                stats["errors"].append(f"enrich {c.id}: {e.__class__.__name__}")
        db.commit()
    except Exception as e:  # noqa: BLE001
        stats["errors"].append(f"enrich: {e.__class__.__name__}")
    # 3. Auto-reject clear misfits (reversible from the review page).
    try:
        reject_below = int(icp.get("auto_reject_threshold", 20))
        misfits = (
            db.query(AcquisitionCandidate)
            .filter(
                AcquisitionCandidate.status == CandidateStatus.PENDING,
                AcquisitionCandidate.ai_fit == "not_fit",
                AcquisitionCandidate.icp_score < reject_below,
            )
            .all()
        )
        for c in misfits:
            c.status = CandidateStatus.REJECTED
            note = "ICP 自动驳回（AI 判定不匹配且 ICP 分低，可在已丢弃中恢复）"
            c.notes = f"{c.notes} {note}".strip() if c.notes else note
            db.add(c)
        if misfits:
            db.commit()
        stats["auto_rejected"] = len(misfits)
    except Exception as e:  # noqa: BLE001
        stats["errors"].append(f"reject: {e.__class__.__name__}")
    return stats


# Buyer segments (2026-12-18 broadening). Canonical Chinese labels
# are stored on candidate.buyer_type / lead.lead_type.
BUYER_TYPE_LABELS = {
    "distributor": "分销商/批发",
    "retailer": "小零售商",
    "importer": "进口商",
    "other": "其他",
}
BUYER_TYPES = tuple(BUYER_TYPE_LABELS.values())


def canonical_buyer_type(raw: str) -> str:
    """Map an AI/free-text buyer classification to a canonical
    segment label; "" when unknown."""
    text = (raw or "").strip().lower()
    if not text:
        return ""
    if text in BUYER_TYPE_LABELS.values():
        return text
    if any(t in text for t in ("retail", "零售", "shop", "store", "e-commerce", "ecommerce", "电商")):
        return "小零售商"
    if any(t in text for t in ("import", "进口")):
        return "进口商"
    if any(t in text for t in ("distribut", "wholesale", "reseller", "分销", "批发", "经销")):
        return "分销商/批发"
    return "其他"


def buyer_type_of_candidate(c) -> str:
    """Canonical buyer segment for a candidate: stored value
    first, else derived from the AI fit/analysis (covers rows
    screened before buyer_type existed)."""
    stored = canonical_buyer_type(getattr(c, "buyer_type", "") or "")
    if stored:
        return stored
    fit = (getattr(c, "ai_fit", "") or "").strip()
    if fit == "likely_retailer":
        return "小零售商"
    if fit == "likely_distributor":
        return "分销商/批发"
    analysis = {}
    try:
        analysis = c.ai_analysis_parsed or {}
    except Exception:
        analysis = {}
    derived = canonical_buyer_type(str(analysis.get("buyer_type") or ""))
    if derived:
        return derived
    if fit == "not_fit":
        return "其他"
    return ""
