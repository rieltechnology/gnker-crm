"""Agnes / DeepSeek deep research for search-mined candidates (phase 2).

The worker does a small multi-page crawl per candidate (homepage +
up to 4 more same-domain pages, product/about/contact/distributor
links first) and sends the whole evidence pack to one AI engine for
a structured verdict. Fetching lives in app/services/page_fetch.py
(httpx static fetch first; Playwright + Chromium headless browser
as the fallback for JS-rendered sites — the user decided
2026-11-30; ego lite has no Linux build).

Engines: "auto" is the default — the AI chain (custom slots 1-5,
then Agnes, then DeepSeek when its key is set), so one provider's
rate limit no longer kills screening. "agnes" is the built-in
default (free). DeepSeek is an optional paid engine for precision
tests later: the same candidate can be researched once per engine
and the two verdicts compared. "custom" is the generic
OpenAI-compatible slot 1 configured on /settings/search-keys (key
+ base URL + model, defaults OpenAI): any compatible provider can
be used as a screening engine without a code change. The engine is
chosen per call (default from CANDIDATE_AI_ENGINE, default "auto");
DeepSeek or custom without a key falls back to Agnes with a
warning. The engine that produced the verdict is stored on the
candidate (ai_engine) — for "auto" that is the leg that actually
served ("custom", "custom_2" ... "custom_5", "agnes", "deepseek").

The verdict is a *proposal* for the human reviewer, never a fact:
the engine only judges the fetched page text. It cannot verify
that a contact email is deliverable, cannot confirm live stock,
and a JS-rendered site yields very little text (the static fetcher
reads raw HTML only). Approval on /acquisition/candidates is always
human.

Failure isolation: every fetch and every AI call is wrapped. A
candidate whose pages cannot be fetched, or whose AI call fails or
returns unparsable JSON, keeps its keyword score, gets no AI
fields, and is marked incomplete (ai_screened_at stays NULL) so a
later run retries it. Screening never raises into mine_candidates
and never touches mail sync, outreach, or workflows.
"""

import json
import re
import time
from datetime import datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

from sqlalchemy.orm import Session

from app.config import settings
from app.models import AcquisitionCandidate, CandidateStatus
from app.services import agnes, deepseek, page_fetch

PAGE_SLEEP_SECONDS = 2
AGNES_SLEEP_SECONDS = 2
MAX_PAGES = 5
MAX_CHARS_PER_PAGE = 3000
MAX_EVIDENCE_CHARS = 12000

# Path keywords that mark a link as worth reading first. A product
# page shows what the company actually sells; about/contact pages
# show the business model and the contact email.
LINK_KEYWORDS = (
    ("product", 5), ("products", 5),
    ("distributor", 5), ("distributors", 5),
    ("partner", 4), ("partners", 4),
    ("brand", 4), ("brands", 4),
    ("shop", 4), ("store", 4),
    ("catalog", 4), ("catalogue", 4),
    ("wholesale", 4),
    ("about", 3), ("contact", 3),
    ("business", 3), ("corporate", 3),
    ("category", 2), ("collection", 2),
)

# File extensions that are never worth fetching as "pages".
SKIP_EXTENSIONS = {
    ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico",
    ".zip", ".rar", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".mp4", ".mp3", ".avi", ".mov", ".css", ".js", ".json", ".xml",
}

ENGINES = ("auto", "agnes", "deepseek", "custom")

# Short engine names for error messages (no parentheticals).
ENGINE_SHORT_LABELS = {
    "auto": "自动轮换",
    "agnes": "Agnes",
    "deepseek": "DeepSeek",
    "custom": "自定义 AI",
    "custom_2": "自定义 AI 2",
    "custom_3": "自定义 AI 3",
    "custom_4": "自定义 AI 4",
    "custom_5": "自定义 AI 5",
}

# Full engine names for the settings-page select (with cost/compat hints).
ENGINE_LABELS = {
    "auto": "自动轮换（免费优先）",
    "agnes": "Agnes（免费）",
    "deepseek": "DeepSeek（付费）",
    "custom": "自定义 AI 1（OpenAI 兼容）",
}

# Display names for the engine that served a verdict, shown on the
# candidates review page (ai_engine stores the serving leg).
ENGINE_DISPLAY = {
    "agnes": "Agnes",
    "deepseek": "DeepSeek",
    "custom": "自定义 AI 1",
    "custom_2": "自定义 AI 2",
    "custom_3": "自定义 AI 3",
    "custom_4": "自定义 AI 4",
    "custom_5": "自定义 AI 5",
}


def effective_screening_enabled(db: Session | None = None) -> bool:
    """Screening on/off: the workbench override
    (candidate_ai_screening_enabled, set on /settings/acquisition)
    wins; without one the env default
    (CANDIDATE_AI_SCREENING_ENABLED, default true) applies."""
    from app.services import app_settings

    return app_settings.get_bool_setting(
        db, "candidate_ai_screening_enabled",
        settings.candidate_ai_screening_enabled,
    )


def effective_screening_max_per_run(db: Session | None = None) -> int:
    """Per-run screening cap: the workbench override
    (candidate_ai_max_per_run) wins; without one the env default
    (CANDIDATE_AI_MAX_PER_RUN, default 5) applies. Clamped to 0-20."""
    from app.services import app_settings

    return app_settings.get_int_setting(
        db, "candidate_ai_max_per_run",
        settings.candidate_ai_max_per_run, min_value=0, max_value=20,
    )


def effective_screening_engine(db: Session | None = None) -> str:
    """Default screening engine: the workbench override
    (candidate_ai_engine, set on /settings/acquisition) wins when
    it names a known engine; without one the env default
    (CANDIDATE_AI_ENGINE, default "auto") applies. Unknown values
    fall back to "auto" (same rule as _pick_engine)."""
    from app.services import app_settings

    stored = app_settings.get_setting(db, "candidate_ai_engine").strip().lower()
    if stored in ENGINES:
        return stored
    env = (settings.candidate_ai_engine or "auto").strip().lower()
    return env if env in ENGINES else "auto"


class ScreeningError(Exception):
    """One screening could not be done (kept for callers that used
    the old single-page module; the fetch layer raises
    page_fetch.FetchError)."""


# ---------------------------------------------------------------------
# HTML links (crawl planning)
# ---------------------------------------------------------------------

class _LinkExtractor(HTMLParser):
    """Collect <a href> values in document order."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        href = dict(attrs).get("href", "").strip()
        if href:
            self.hrefs.append(href)


def _is_fetchable(url: str) -> bool:
    """True for an http(s) page URL (not a file download, mailto, or
    javascript link)."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    path = parsed.path.lower()
    return not any(path.endswith(ext) for ext in SKIP_EXTENSIONS)


def extract_internal_links(html: str, base_url: str) -> list[str]:
    """Same-domain page links from an HTML document, in document
    order, deduped. External links, downloads and anchors are
    dropped."""
    try:
        base_host = urlparse(base_url).hostname or ""
    except ValueError:
        return []
    extractor = _LinkExtractor()
    try:
        extractor.feed(html or "")
    except Exception:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for href in extractor.hrefs:
        if href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        try:
            absolute = urljoin(base_url, href)
        except ValueError:
            continue
        # Drop pure anchors (same page, different fragment).
        absolute = absolute.split("#", 1)[0]
        try:
            host = urlparse(absolute).hostname or ""
        except ValueError:
            continue
        if host.lower() != base_host.lower():
            continue
        if not _is_fetchable(absolute):
            continue
        if absolute == base_url.split("#", 1)[0]:
            continue
        if absolute not in seen:
            seen.add(absolute)
            out.append(absolute)
    return out


def _link_priority(url: str) -> int:
    """Higher = read first. Product/distributor pages outrank
    about/contact pages; anything else scores 0 and keeps document
    order."""
    path = urlparse(url).path.lower()
    return sum(points for kw, points in LINK_KEYWORDS if kw in path)


def prioritize_links(links: list[str]) -> list[str]:
    """Sort by priority, keeping document order inside each level."""
    ranked = sorted(
        enumerate(links), key=lambda pair: (-_link_priority(pair[1]), pair[0])
    )
    return [url for _, url in ranked]


# ---------------------------------------------------------------------
# Evidence gathering (multi-page crawl)
# ---------------------------------------------------------------------

def gather_evidence(
    website_url: str, search_url: str = "", sleep_fn=None
) -> dict:
    """Fetch the evidence pack for one candidate.

    Page 1 is always the homepage. Then up to 4 more same-domain
    pages: the search-result URL first when it is a same-domain page
    (it is usually the product page the search engine surfaced),
    then the homepage's own internal links, product/about/contact/
    distributor links first. Pages that fail or time out are skipped;
    when even the homepage cannot be fetched, homepage_ok is False
    and the screening is incomplete.
    One BrowserSession is shared by the whole crawl (launch once,
    many pages, close after) — but the browser only ever starts
    when some page's static text is too short to judge. Link
    discovery reads the static HTML; the browser only supplies
    richer text for JS-rendered pages.
    """
    sleep_fn = sleep_fn or time.sleep
    pages: list[dict] = []
    total_chars = 0
    with page_fetch.BrowserSession() as browser:
        try:
            homepage_html, homepage_text = page_fetch.fetch_homepage(
                website_url, browser=browser
            )
        except page_fetch.FetchError:
            return {"pages": [], "pages_checked": 0, "homepage_ok": False}
        homepage_text = homepage_text[:MAX_CHARS_PER_PAGE]
        if not homepage_text:
            return {"pages": [], "pages_checked": 0, "homepage_ok": False}
        pages.append({"url": website_url, "text": homepage_text})
        total_chars += len(homepage_text)

        pool: list[str] = []
        search_url = (search_url or "").strip()
        if search_url:
            try:
                same_host = (
                    urlparse(search_url).hostname
                    and urlparse(search_url).hostname.lower()
                    == urlparse(website_url).hostname.lower()
                )
                if (
                    same_host
                    and _is_fetchable(search_url)
                    and search_url.split("#", 1)[0] != website_url.split("#", 1)[0]
                ):
                    pool.append(search_url.split("#", 1)[0])
            except ValueError:
                pass
        pool.extend(extract_internal_links(homepage_html, website_url))
        for url in prioritize_links(pool):
            if len(pages) >= MAX_PAGES or total_chars >= MAX_EVIDENCE_CHARS:
                break
            if url in {p["url"] for p in pages}:
                continue
            try:
                sleep_fn(PAGE_SLEEP_SECONDS)
            except Exception:
                pass
            try:
                text = page_fetch.fetch_page_text(url, browser=browser)
            except page_fetch.FetchError:
                continue
            if not text:
                continue
            remaining = MAX_EVIDENCE_CHARS - total_chars
            text = text[: min(MAX_CHARS_PER_PAGE, remaining)]
            if not text:
                break
            pages.append({"url": url, "text": text})
            total_chars += len(text)
    return {
        "pages": pages,
        "pages_checked": len(pages),
        "homepage_ok": True,
    }


# ---------------------------------------------------------------------
# AI deep analysis (engine-switchable)
# ---------------------------------------------------------------------

def _evidence_text(pages: list[dict]) -> str:
    blocks = []
    for page in pages:
        blocks.append(f"【页面】{page['url']}\n{page['text']}")
    text = "\n\n".join(blocks)
    return text[:MAX_EVIDENCE_CHARS]


_SYSTEM_PROMPT = (
    "You are a B2B sourcing analyst for GNKER (RIEL TECHNOLOGY CO., "
    "LIMITED), a supplier of wireless presentation remotes and "
    "all-in-one PCs (OEM/ODM). You judge whether a company found by "
    "web search is a plausible buyer -- a distributor, wholesaler or "
    "retailer that sells presentation remotes or office/IT products "
    "to business customers.\n\n"
    "Rules:\n"
    "- Base the verdict ONLY on the page text given. Never invent a "
    "company name, country, email, product, price or stock status.\n"
    "- \"likely_distributor\" only when the pages clearly show the "
    "company sells or distributes presentation remotes, office "
    "electronics or IT products (ideally to business customers).\n"
    "- \"likely_retailer\" when the pages clearly show a retailer "
    "(specialty AV/presentation shop, office-electronics shop, or "
    "small e-commerce seller with its own web shop) selling "
    "presentation remotes or office electronics. Small retailers "
    "count as buyers: do not downgrade a company for being small.\n"
    "- buyer_type: \"distributor\" | \"retailer\" | \"importer\" | "
    "\"other\" -- the segment the evidence supports.\n"
    "- \"not_fit\" when the company clearly does something else "
    "(unrelated manufacturer, blog, marketplace listing, job board, "
    "logistics only).\n"
    "- \"unclear\" when there is not enough evidence.\n"
    "- score: 80-100 for a clear fit, 40-79 for unclear, 0-39 for "
    "not a fit.\n"
    "- contact_email must be an email address literally present in "
    "the page text; leave it empty when none is shown.\n"
    "- products_found: every presentation remote / presenter model "
    "named on the pages, with price and stock exactly as shown "
    "(empty when not shown).\n"
    "- b2b_signals: B2B evidence literally on the pages, e.g. bulk "
    "pricing, corporate accounts, trade terms, distributor programme.\n"
    "- evidence: short verbatim quotes from the pages that support "
    "the verdict, each with its page URL.\n"
    "- risks: anything that weakens confidence, e.g. thin site, no "
    "prices, unclear business model.\n"
    "- reason: two or three sentences in Chinese explaining the "
    "verdict.\n"
    "Reply with ONLY a JSON object, no other text."
)

_FIT_VALUES = ("likely_distributor", "likely_retailer", "unclear", "not_fit")
_BUYER_TYPE_VALUES = ("distributor", "retailer", "importer", "other")


def _parse_analysis(raw: str) -> dict | None:
    """Parse the engine's JSON verdict; None when it is not usable JSON."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    fit = str(data.get("fit") or "").strip()
    if fit not in _FIT_VALUES:
        return None
    try:
        score = int(data.get("score"))
    except (TypeError, ValueError):
        return None
    score = max(0, min(100, score))
    products = data.get("products_found") or []
    if not isinstance(products, list):
        products = []
    clean_products = []
    for item in products:
        if not isinstance(item, dict):
            continue
        clean_products.append(
            {
                "model": str(item.get("model") or "")[:200],
                "price": str(item.get("price") or "")[:100],
                "stock": str(item.get("stock") or "")[:100],
            }
        )
    signals = [
        str(s)[:100] for s in (data.get("b2b_signals") or []) if isinstance(s, str)
    ][:10]
    evidence = []
    for item in (data.get("evidence") or []):
        if not isinstance(item, dict):
            continue
        evidence.append(
            {
                "url": str(item.get("url") or "")[:500],
                "quote": str(item.get("quote") or "")[:500],
            }
        )
    evidence = evidence[:10]
    risks = [
        str(r)[:200] for r in (data.get("risks") or []) if isinstance(r, str)
    ][:10]
    buyer_type = str(data.get("buyer_type") or "").strip()
    if buyer_type not in _BUYER_TYPE_VALUES:
        buyer_type = ""
    return {
        "fit": fit,
        "buyer_type": buyer_type,
        "score": score,
        "company_name": str(data.get("company_name") or "")[:255],
        "country": str(data.get("country") or "")[:100],
        "contact_email": str(data.get("contact_email") or "")[:255],
        "products_found": clean_products[:10],
        "b2b_signals": signals,
        "evidence": evidence,
        "risks": risks,
        "reason": str(data.get("reason") or "")[:1000],
    }


def _pick_engine(requested=None):
    """Return (engine_name, client_module).

    Default engine comes from CANDIDATE_AI_ENGINE (default "auto").
    "auto" returns the AI chain (custom slots 1-5 -> Agnes ->
    DeepSeek when its key is set). DeepSeek or custom without a key
    falls back to Agnes with a warning — the screening still runs,
    just on the free engine.
    """
    from app.services import ai_chain, custom_ai

    engine = (requested or settings.candidate_ai_engine or "auto").strip().lower()
    if engine not in ENGINES:
        engine = "auto"
    if engine == "auto":
        return "auto", ai_chain
    if engine == "deepseek" and not deepseek.is_configured():
        print(
            "[candidate_ai] DeepSeek 未配置 API Key，回退到 Agnes",
            flush=True,
        )
        return "agnes", agnes
    if engine == "custom" and not custom_ai.is_configured():
        print(
            "[candidate_ai] 自定义 AI 未配置 API Key，回退到 Agnes",
            flush=True,
        )
        return "agnes", agnes
    clients = {"agnes": agnes, "deepseek": deepseek, "custom": custom_ai}
    return engine, clients[engine]


def _result_url(candidate: AcquisitionCandidate) -> str:
    """The search-result URL stored in the candidate's notes
    ("来源：<url>" on the first line), or "" when absent."""
    notes = (candidate.notes or "").strip()
    if notes.startswith("来源："):
        return notes[len("来源：") :].split("\n", 1)[0].strip()
    return ""


def screen_candidate(
    website_url: str, search_snippet: str = "", search_url: str = "",
    sleep_fn=None, engine: str | None = None,
) -> dict:
    """Deep-research one candidate. Never raises: any fetch/AI/
    parse failure returns screened=False with the keyword score kept
    (the caller leaves the AI fields empty). `engine` is "auto",
    "agnes", "deepseek" or "custom" (default from CANDIDATE_AI_ENGINE)."""
    result: dict = {
        "screened": False,
        "fit": "",
        "score": None,
        "company_name": "",
        "country": "",
        "contact_email": "",
        "products_found": [],
        "b2b_signals": [],
        "evidence": [],
        "risks": [],
        "reason": "",
        "analysis": None,
        "pages_checked": 0,
        "engine": "",
        "error": "",
    }
    try:
        evidence = gather_evidence(
            website_url, search_url=search_url, sleep_fn=sleep_fn
        )
    except Exception as e:  # noqa: BLE001 -- screening must never raise
        result["error"] = f"抓取失败：{e}"
        return result
    result["pages_checked"] = evidence["pages_checked"]
    if not evidence["homepage_ok"] or not evidence["pages"]:
        result["error"] = "首页抓取失败"
        return result
    engine_name, client = _pick_engine(engine)
    result["engine"] = engine_name
    user_prompt = (
        f"Company website: {website_url}\n"
        f"Search snippet that surfaced this company:\n{search_snippet or '(none)'}\n\n"
        f"Pages fetched ({len(evidence['pages'])} pages):\n"
        f"{_evidence_text(evidence['pages'])}\n\n"
        "Return ONLY this JSON object:\n"
        '{"fit": "likely_distributor" | "likely_retailer" | "unclear" | "not_fit", '
        '"buyer_type": "distributor" | "retailer" | "importer" | "other", '
        '"score": <integer 0-100>, "company_name": "...", '
        '"country": "...", "contact_email": "...", '
        '"products_found": [{"model": "...", "price": "...", '
        '"stock": "..."}], "b2b_signals": ["..."], '
        '"evidence": [{"url": "...", "quote": "..."}], '
        '"risks": ["..."], "reason": "..."}'
    )
    try:
        if engine_name == "auto":
            # The chain reports which leg actually served, so the
            # stored ai_engine names the real provider (e.g.
            # "custom_2"), not "auto".
            raw, served, _model = client.complete_with_provider(
                [
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=1200,
                temperature=0.2,
            )
            result["engine"] = served
        else:
            raw = client.complete(
                [
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=1200,
                temperature=0.2,
            )
    except Exception as e:  # noqa: BLE001 -- AI failure is a soft fail
        label = ENGINE_SHORT_LABELS.get(engine_name, "Agnes")
        result["error"] = f"{label} 调用失败：{e}"
        return result
    parsed = _parse_analysis(raw)
    if parsed is None:
        result["error"] = "AI 返回无法解析"
        return result
    result.update(parsed)
    result["analysis"] = parsed
    result["screened"] = True
    return result


def apply_result(candidate: AcquisitionCandidate, result: dict) -> None:
    """Write a successful screening onto the candidate row."""
    candidate.ai_score = result.get("score")
    candidate.ai_fit = result.get("fit") or ""
    from app.services import icp as _icp

    candidate.buyer_type = _icp.canonical_buyer_type(
        result.get("buyer_type") or ""
    ) or _icp.buyer_type_of_candidate(candidate)
    candidate.ai_reason = result.get("reason") or ""
    candidate.ai_contact_email = result.get("contact_email") or ""
    candidate.ai_engine = result.get("engine") or ""
    candidate.ai_analysis = json.dumps(
        result.get("analysis") or {}, ensure_ascii=False
    )
    candidate.ai_pages_checked = result.get("pages_checked") or 0
    candidate.ai_screened_at = datetime.utcnow()
    # A success clears the retry state: the site is reachable.
    candidate.screen_attempts = 0
    candidate.screen_next_retry_at = None
    candidate.screen_blocked_reason = ""


# Screening retry policy (2026-12-18): a site whose fetch keeps
# failing (anti-bot block, dead host) is deferred with backoff so
# it cannot stall the queue head; after MAX_SCREEN_ATTEMPTS fetch
# failures it leaves the automatic rotation (still reviewable and
# manually rescreenable). AI-side failures are infrastructure, not
# the candidate's fault: short deferral, no attempt counted.
MAX_SCREEN_ATTEMPTS = 5
_FETCH_FAILURE_MARKERS = ("抓取失败", "首页抓取失败")


def _is_fetch_failure(result: dict) -> bool:
    error = str(result.get("error") or "")
    return any(marker in error for marker in _FETCH_FAILURE_MARKERS)


def apply_screen_failure(
    candidate: AcquisitionCandidate, result: dict, now: datetime | None = None
) -> None:
    """Record a failed screening attempt with backoff/blocking."""
    now = now or datetime.utcnow()
    if _is_fetch_failure(result):
        candidate.screen_attempts = (candidate.screen_attempts or 0) + 1
        if candidate.screen_attempts >= MAX_SCREEN_ATTEMPTS:
            candidate.screen_blocked_reason = (
                "官网抓取多次失败（疑似反爬拦截或站点不可达），"
                "已暂停自动预审，可手动重审"
            )
            candidate.screen_next_retry_at = None
        else:
            backoff_hours = min(6 * candidate.screen_attempts, 72)
            candidate.screen_next_retry_at = now + timedelta(hours=backoff_hours)
    else:
        candidate.screen_next_retry_at = now + timedelta(hours=1)


def reset_screen_retry(candidate: AcquisitionCandidate) -> None:
    """Clear retry/block state (manual rescreen starts fresh)."""
    candidate.screen_attempts = 0
    candidate.screen_next_retry_at = None
    candidate.screen_blocked_reason = ""


def screen_new_candidates(
    db: Session, candidates, sleep_fn=None, max_per_run: int | None = None,
    engine: str | None = None,
) -> dict:
    """Screen up to max_per_run candidates with AI deep research.

    Skipped (no-op) when screening is disabled or no engine is
    configured. Each candidate costs up to 5 page fetches + one AI
    call, with a 2 s pause between AI calls. Never raises: a failed
    candidate is counted and left unscreened (ai_screened_at stays
    NULL, so a later run retries it).

    The on/off switch, per-run cap and default engine come from
    the workbench (/settings/acquisition) when set there, else the
    env defaults; an explicit `max_per_run` / `engine` argument
    (tests, manual calls) wins over both.
    """
    from app.services import ai_chain

    sleep_fn = sleep_fn or time.sleep
    stats: dict = {"screened": 0, "failed": 0, "skipped": False}
    if not effective_screening_enabled(db):
        stats["skipped"] = True
        return stats
    if not ai_chain.is_configured(db):
        stats["skipped"] = True
        return stats
    limit = (
        max_per_run
        if max_per_run is not None
        else effective_screening_max_per_run(db)
    )
    if engine is None:
        engine = effective_screening_engine(db)
    # Walk the whole candidate list until `limit` screenings have
    # SUCCEEDED: a fetch-blocked candidate is deferred with
    # backoff and the round moves on to the next candidate in the
    # same run, instead of the same blocked head eating every
    # round's slots.
    todo = list(candidates or [])
    attempted = 0
    for candidate in todo:
        if stats["screened"] >= max(0, limit):
            break
        if attempted > 0:
            try:
                sleep_fn(AGNES_SLEEP_SECONDS)
            except Exception:
                pass
        attempted += 1
        try:
            result = screen_candidate(
                candidate.website,
                candidate.snippet or "",
                search_url=_result_url(candidate),
                sleep_fn=sleep_fn,
                engine=engine,
            )
        except Exception as e:  # noqa: BLE001 -- one bad row never kills the batch
            result = {"screened": False, "error": str(e), "pages_checked": 0}
        if result.get("screened"):
            apply_result(candidate, result)
            stats["screened"] += 1
        else:
            apply_screen_failure(candidate, result)
            stats["failed"] += 1
            if candidate.screen_blocked_reason:
                stats["blocked"] = stats.get("blocked", 0) + 1
        db.add(candidate)
    try:
        db.commit()
    except Exception:
        db.rollback()
        stats["failed"] = attempted
        stats["screened"] = 0
    return stats
