"""Candidate mining — free scheduled web search for new prospects (phase 2).

The phase-1 acquisition module can only import lists a human prepared;
it cannot discover buyers by itself. This module adds discovery, on
the free route only:

- Default provider: Serper (serper.dev, POST
  https://google.serper.dev/search with an X-API-KEY header,
  2500 free queries on signup, no card required). Needs
  SERPER_API_KEY.
- Fallback provider: Brave Search API when BRAVE_API_KEY is set
  ($5/1000 requests, $5 free credit/month, card required — the old
  2000-queries/month free tier was retired in 2026).

Keys live in the workbench now, not only in the deployment .env:
the admin sets serper_api_key / serper_api_key_2 / tavily_api_key /
brave_api_key on /settings/search-keys (stored in the `app_settings`
table, see app/services/app_settings.py). A DB key always beats the
env key of the same provider; the env key stays as a fallback.
Resolution order per run: Serper DB key 1, Serper DB key 2, Serper
env key, Tavily DB key, Tavily env key, Brave DB key, Brave env key,
Google (env key + cx), DuckDuckGo. When a provider fails mid-run
(bad key, 4xx/5xx, connection error), the run tries the next
provider in the chain for that query instead of failing the query,
and a provider that failed once is skipped for the rest of the run.
Failures are recorded in stats["provider_failures"] by provider
label only — key values are never written to logs or stats.
- Google Programmable Search (Custom Search JSON API) is DEAD and
  kept only as a fallback branch: new projects get 403
  PERMISSION_DENIED, the API is discontinued 2027-01-01, and new
  engines cannot search the entire web since 2026-01-20 (max 50
  designated domains). Do not select it for production use.
- Last resort: DuckDuckGo HTML (https://html.duckduckgo.com/html/,
  plain GET with a browser UA, no key, no account) — currently
  UNUSABLE: it returns HTTP 202 to plain requests and HTTP 403 to
  the headless Chromium on the server, so it is kept only as a
  fallback and produces no candidates until DuckDuckGo unblocks us.

Every company found lands in a review queue (`acquisition_candidates`,
status pending). NOTHING is auto-imported and NO mail is ever sent
from mining: a human approves (reuses the phase-1 import path, which
creates Company + Person + Opportunity at 询盘 stage) or rejects each
candidate on /acquisition/candidates.

Honest limits (also in README / ARCHITECTURE): search engines
rate-limit bots, so a run may be skipped (429/403/timeout) and is
simply retried the next day; results are candidates, not verified
buyers — the reviewer must check the product page and the contact
email before approving. The free route never sees customs data.

Failure isolation: every provider call is wrapped per query; a failed
query is logged in the returned stats and the run continues. A run
that fails on every query returns skipped=True and raises nothing, so
the worker's mail sync and outreach are never affected.
"""

import re
import time
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    AcquisitionCandidate,
    AcquisitionLead,
    CandidateStatus,
    Company,
)
from app.services.acquisition import confirm_import, new_batch_id

QUERY_SLEEP_SECONDS = 5

# ---------------------------------------------------------------------
# Search queries: (country, query). Country names + generic keywords
# only — no buyer data lives in this list. Priority coverage is the
# countries batch 2 did not reach (Brazil, Sweden, Norway, Austria,
# Switzerland, Ireland, Romania, Israel, Saudi Arabia, Qatar, Japan,
# South Korea, Taiwan, Hong Kong, Tanzania, Zambia, Senegal,
# Côte d'Ivoire, Angola, Botswana, Namibia, Cameroon, Turkey).
# ---------------------------------------------------------------------
MINING_QUERIES: list[tuple[str, str]] = [
    ("Brazil", "wireless presentation remote distributor Brazil"),
    ("Sweden", "Logitech Spotlight reseller Sweden"),
    ("Norway", "presentation remote wholesale supplier Norway"),
    ("Austria", "wireless presenter distributor Austria"),
    ("Switzerland", "Logitech R500s reseller Switzerland"),
    ("Ireland", "presentation remote supplier Ireland"),
    ("Romania", "wireless presentation remote distributor Romania"),
    ("Israel", "Logitech Spotlight reseller Israel"),
    ("Saudi Arabia", "presentation remote wholesale supplier Saudi Arabia"),
    ("Qatar", "wireless presenter distributor Qatar"),
    ("Japan", "Logitech presentation remote reseller Japan"),
    ("South Korea", "wireless presentation remote distributor South Korea"),
    ("Taiwan", "presentation remote wholesale supplier Taiwan"),
    ("Hong Kong", "Logitech Spotlight reseller Hong Kong"),
    ("Tanzania", "wireless presentation remote distributor Tanzania"),
    ("Zambia", "office electronics supplier Zambia presentation remote"),
    ("Senegal", "Logitech reseller Senegal"),
    ("Côte d'Ivoire", "wireless presentation remote distributor Ivory Coast"),
    ("Angola", "presentation remote supplier Angola"),
    ("Botswana", "Logitech Spotlight reseller Botswana"),
    ("Namibia", "wireless presenter distributor Namibia"),
    ("Cameroon", "presentation remote wholesale supplier Cameroon"),
    ("Turkey", "Logitech presentation remote distributor Turkey"),
]

# Rotation cursor (worker-process-local). Each run takes the next N
# queries and wraps around to the start when the list is exhausted.
# A worker restart restarts the cycle from the top — harmless, because
# dedup by domain means re-searched queries produce no duplicates.
_QUERY_CURSOR = 0


def next_queries(
    n: int, queries: list[tuple[str, str]] | None = None
) -> list[tuple[str, str]]:
    """Take the next n queries from the rotation (wraps around).

    `queries` defaults to the shipped MINING_QUERIES list; the
    mining run passes the effective list (workbench override when
    set). The cursor is always taken modulo the list actually used,
    so swapping in a shorter or longer list can never go out of
    range — a worker restart restarts the cycle from the top anyway.
    """
    global _QUERY_CURSOR
    source = queries if queries is not None else MINING_QUERIES
    total = len(source)
    if total == 0 or n <= 0:
        return []
    out = []
    for _ in range(min(n, total)):
        out.append(source[_QUERY_CURSOR % total])
        _QUERY_CURSOR = (_QUERY_CURSOR + 1) % total
    return out


def reset_query_cursor() -> None:
    """Test helper: restart the rotation from the first query."""
    global _QUERY_CURSOR
    _QUERY_CURSOR = 0


# ---------------------------------------------------------------------
# Effective mining settings (workbench overrides, env fallback)
# ---------------------------------------------------------------------
#
# The admin edits these on /settings/acquisition (stored in
# app_settings). A stored value always wins; without one the env
# default applies. Every resolver takes the run's session and never
# raises — a missing table or bad value falls back to the default
# so mining keeps running.

def effective_mining_enabled(db: Session | None = None) -> bool:
    """Mining on/off (default true)."""
    from app.services import app_settings

    return app_settings.get_bool_setting(
        db, "candidate_mining_enabled", settings.candidate_mining_enabled
    )


def effective_mining_interval_hours(db: Session | None = None) -> int:
    """Hours between mining runs (default 24, minimum 1)."""
    from app.services import app_settings

    return app_settings.get_int_setting(
        db, "candidate_mining_interval_hours",
        settings.candidate_mining_interval_hours, min_value=1, max_value=720,
    )


def effective_mining_queries_per_run(db: Session | None = None) -> int:
    """Search queries per mining run (default 6, 1-50; the rotation
    caps at the list length anyway)."""
    from app.services import app_settings

    return app_settings.get_int_setting(
        db, "candidate_mining_queries_per_run",
        settings.candidate_mining_queries_per_run, min_value=1, max_value=50,
    )


def normalize_query_rows(rows) -> list[tuple[str, str]] | None:
    """Clean a raw query list into [(country, query), ...], or None
    when nothing usable survives. Rows may be [country, query]
    pairs (from the stored JSON) or dicts with country/query keys.
    Duplicates are dropped, order kept, at most 100 rows. Only
    presenter queries belong here — AIO (all-in-one PC) queries
    must live in a separate list and are never mixed in (user rule
    2026-11-30: HS 8471.41 is AIO only, 8471.60/8526.92/8543.70
    are presenter only)."""
    if not isinstance(rows, list):
        return None
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        if isinstance(row, dict):
            country = str(row.get("country") or "").strip()
            query = str(row.get("query") or "").strip()
        elif isinstance(row, (list, tuple)) and len(row) == 2:
            country = str(row[0] or "").strip()
            query = str(row[1] or "").strip()
        else:
            continue
        if not country or not query:
            continue
        pair = (country[:100], query[:500])
        if pair in seen:
            continue
        seen.add(pair)
        out.append(pair)
        if len(out) >= 100:
            break
    return out or None


def effective_queries(db: Session | None = None) -> list[tuple[str, str]]:
    """Search-query list for the next mining run. Precedence: the
    workbench manual override (candidate_mining_queries, JSON) when
    it parses to at least one usable row; else the queries
    generated from the ICP profile (app.services.icp) when a
    profile is stored; else the shipped MINING_QUERIES."""
    from app.services import app_settings, icp

    parsed = normalize_query_rows(
        app_settings.get_json_setting(db, "candidate_mining_queries")
    )
    if parsed:
        return parsed
    try:
        if app_settings.has_setting(db, icp.ICP_SETTING_KEY):
            generated = icp.generate_queries(icp.load_icp(db))
            if generated:
                return generated
    except Exception:
        pass
    return list(MINING_QUERIES)


def parse_query_text(text: str) -> list[tuple[str, str]] | None:
    """Parse the settings-page textarea (one query per line,
    "Country | search query") into a normalized list, or None when
    no usable row survives. Lines without a "|" or with an empty
    side are skipped."""
    rows: list[tuple[str, str]] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        country, _, query = line.partition("|")
        rows.append([country.strip(), query.strip()])
    return normalize_query_rows(rows)


def queries_as_text(queries: list[tuple[str, str]]) -> str:
    """Render a query list back into textarea form."""
    return "\n".join(f"{country} | {query}" for country, query in queries)


# ---------------------------------------------------------------------
# Domain helpers
# ---------------------------------------------------------------------

def normalize_domain(value: str) -> str:
    """Dedup key for a website/URL: lowercase host, no www., no path.

    Empty or unparsable input returns "" (never raises).
    """
    value = (value or "").strip()
    if not value:
        return ""
    if "://" not in value:
        value = "https://" + value
    try:
        host = urlparse(value).hostname or ""
    except ValueError:
        return ""
    host = host.lower()
    if host.startswith("www."):
        host = host[4:]
    return host


# Hosts that are never prospects: marketplaces, platforms, the brand
# itself (logitech.com), social/video sites, search engines, and our
# own site. Matching is by host label, so "amazon.co.uk" is blocked
# but "amazonas-office.example.com" (label "amazonas-office") is not.
BLOCKED_HOST_LABELS = {
    "amazon",
    "ebay",
    "aliexpress",
    "alibaba",
    "logitech",
    "facebook",
    "linkedin",
    "youtube",
    "twitter",
    "wikipedia",
    "reddit",
    "pinterest",
    "instagram",
    "google",
    "bing",
    "duckduckgo",
    "brave",
    "gnker",
    "made-in-china",
    "globalsources",
    "dhgate",
    "walmart",
    "bestbuy",
    "target",
    "tiktok",
}
BLOCKED_HOSTS = {"x.com"}


def is_blocked_domain(domain: str) -> bool:
    """True when the domain can never be a prospect."""
    if not domain:
        return True
    if domain in BLOCKED_HOSTS:
        return True
    return any(label in BLOCKED_HOST_LABELS for label in domain.split("."))


# Keyword signals in title + snippet. Distributor/wholesale language
# scores highest; a plain retailer with no B2B signal scores low but
# is still kept for review (the human decides).
SCORE_KEYWORDS = {
    "distributor": 3,
    "distribuidor": 3,
    "distribuidora": 3,
    "wholesale": 3,
    "reseller": 2,
    "b2b": 2,
    "supplier": 2,
    "logitech": 2,
    "presentation remote": 2,
    "wireless presenter": 2,
    "spotlight": 2,
    "bulk": 2,
    "office": 1,
    "retailer": 1,
    "trade": 1,
    "it ": 1,
}


def score_result(title: str, snippet: str) -> int:
    """Heuristic fit score from the search result's title + snippet."""
    text = f"{title or ''} {snippet or ''}".lower()
    return sum(points for kw, points in SCORE_KEYWORDS.items() if kw in text)


_TITLE_SPLIT = re.compile(r"\s*(?:\|| - | – | — | · | :: | / )\s*")
_PRODUCT_WORDS = re.compile(r"\b(r400|r500s?|spotlight|logitech)\b", re.I)


def company_name_from_title(title: str, domain: str) -> str:
    """Best-effort company name from a result title.

    Takes the first segment before a separator (" | ", " - ", ...).
    When the first segment is a product name ("Logitech R500s ...")
    or the title is empty, falls back to the domain
    ("office-land" -> "Office Land").
    """
    title = (title or "").strip()
    if title:
        first = _TITLE_SPLIT.split(title, maxsplit=1)[0].strip()
        if first and not _PRODUCT_WORDS.search(first):
            return first[:255]
    base = domain.split(".")[0].replace("-", " ").strip()
    return (base.title() or domain)[:255]


# ---------------------------------------------------------------------
# Search providers
# ---------------------------------------------------------------------

class ProviderError(Exception):
    """A search provider failed (rate-limited, blocked, timed out)."""


DDG_URL = "https://html.duckduckgo.com/html/"
DDG_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def _ddg_target(href: str) -> str:
    """Resolve a DuckDuckGo result link to the real target URL.

    DDG wraps results as //duckduckgo.com/l/?uddg=<urlencoded>&rut=...;
    the real URL is the uddg parameter. A plain http(s) link is
    returned as-is.
    """
    href = (href or "").strip()
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    try:
        parsed = urlparse(href)
    except ValueError:
        return ""
    uddg = parse_qs(parsed.query).get("uddg")
    if uddg:
        return unquote(uddg[0])
    if parsed.scheme in ("http", "https") and parsed.hostname:
        return href
    return ""


class _DDGParser(HTMLParser):
    """Minimal parser for the DuckDuckGo HTML results page.

    Each result is an <a class="result__a"> (title + link) followed by
    an <a class="result__snippet"> (snippet). Only those two classes
    are read; everything else on the page is ignored.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.results: list[dict] = []
        self._current: dict | None = None
        self._in_title = False
        self._in_snippet = False
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        cls = dict(attrs).get("class", "").split()
        if "result__a" in cls:
            self._current = {
                "title": "",
                "url": _ddg_target(dict(attrs).get("href", "")),
                "snippet": "",
            }
            self.results.append(self._current)
            self._in_title = True
            self._buf = []
        elif "result__snippet" in cls:
            self._in_snippet = True
            self._buf = []

    def handle_data(self, data):
        if self._in_title or self._in_snippet:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag != "a":
            return
        if self._in_title:
            if self._current is not None:
                self._current["title"] = "".join(self._buf).strip()
            self._in_title = False
            self._buf = []
        elif self._in_snippet:
            if self._current is not None:
                self._current["snippet"] = "".join(self._buf).strip()
            self._in_snippet = False
            self._buf = []


def parse_ddg_html(html: str) -> list[dict]:
    """Parse a DuckDuckGo HTML results page into result dicts."""
    parser = _DDGParser()
    parser.feed(html or "")
    return [r for r in parser.results if r.get("url")]


class DuckDuckGoProvider:
    """Free provider: DuckDuckGo HTML, no key, no account."""

    label = "duckduckgo"

    def search(self, query: str) -> list[dict]:
        try:
            resp = httpx.get(
                DDG_URL,
                params={"q": query},
                headers={"User-Agent": DDG_UA},
                timeout=30.0,
            )
        except httpx.HTTPError as e:
            raise ProviderError(f"DuckDuckGo 请求失败：{e}") from e
        if resp.status_code != 200:
            raise ProviderError(f"DuckDuckGo 返回 HTTP {resp.status_code}")
        return parse_ddg_html(resp.text)


class BraveProvider:
    """Brave Search API (used only when BRAVE_API_KEY is set).

    $5/1000 requests with $5 free credit/month; a card is required
    at signup (the old 2000-queries/month free tier was retired in
    2026). The key lives in the deployment .env or in the workbench
    settings (DB), never in the repo.
    """

    def __init__(self, api_key: str, label: str = "brave"):
        self.api_key = api_key
        self.label = label

    def search(self, query: str) -> list[dict]:
        try:
            resp = httpx.get(
                "https://api.search.brave.com/res/v1/web/search",
                params={"q": query, "count": 10},
                headers={
                    "X-Subscription-Token": self.api_key,
                    "Accept": "application/json",
                },
                timeout=30.0,
            )
        except httpx.HTTPError as e:
            raise ProviderError(f"Brave 请求失败：{e}") from e
        if resp.status_code != 200:
            raise ProviderError(f"Brave 返回 HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as e:
            raise ProviderError("Brave 返回的不是 JSON") from e
        items = data.get("results") or (data.get("web") or {}).get("results") or []
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            url = (item.get("url") or "").strip()
            if not url:
                continue
            out.append(
                {
                    "title": (item.get("title") or "").strip(),
                    "url": url,
                    "snippet": (item.get("description") or "").strip(),
                }
            )
        return out


GOOGLE_SEARCH_URL = "https://www.googleapis.com/customsearch/v1"


class GoogleProvider:
    """Google Programmable Search (Custom Search JSON API).

    DEAD — kept only as a fallback branch, never select it for
    production use: new projects get 403 PERMISSION_DENIED ("This
    project does not have the access to Custom Search JSON API"),
    the API is discontinued 2027-01-01, and new engines cannot
    search the entire web since 2026-01-20 (max 50 designated
    domains). The key and cx live only in the deployment .env,
    never in the repo.
    """

    def __init__(self, api_key: str, cx: str, label: str = "google"):
        self.api_key = api_key
        self.cx = cx
        self.label = label

    def search(self, query: str) -> list[dict]:
        try:
            resp = httpx.get(
                GOOGLE_SEARCH_URL,
                params={
                    "key": self.api_key,
                    "cx": self.cx,
                    "q": query,
                    "num": 10,
                },
                timeout=30.0,
            )
        except httpx.HTTPError as e:
            raise ProviderError(f"Google 搜索请求失败：{e}") from e
        if resp.status_code != 200:
            raise ProviderError(f"Google 搜索返回 HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as e:
            raise ProviderError("Google 搜索返回的不是 JSON") from e
        items = data.get("items") or []
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            url = (item.get("link") or "").strip()
            if not url:
                continue
            out.append(
                {
                    "title": (item.get("title") or "").strip(),
                    # "href" is the Google field name (link); "url"
                    # is the pipeline's canonical key — both carry
                    # the same value so results flow into mining.
                    "href": url,
                    "url": url,
                    "snippet": (item.get("snippet") or "").strip(),
                }
            )
        return out


SERPER_SEARCH_URL = "https://google.serper.dev/search"


class SerperProvider:
    """Serper (serper.dev) — Google results as JSON, no scraping.

    The current default free source: 2500 free queries on signup,
    no card required (one-time allowance; after that, prepaid
    credit packs from $50/50,000). One query returning up to 10
    results costs 1 credit. Needs an API key (SERPER_API_KEY); the
    key lives in the deployment .env or in the workbench settings
    (DB), never in the repo.
    """

    def __init__(self, api_key: str, label: str = "serper"):
        self.api_key = api_key
        self.label = label

    def search(self, query: str) -> list[dict]:
        try:
            resp = httpx.post(
                SERPER_SEARCH_URL,
                json={"q": query, "num": 10},
                headers={
                    "X-API-KEY": self.api_key,
                    "Content-Type": "application/json",
                },
                timeout=30.0,
            )
        except httpx.HTTPError as e:
            raise ProviderError(f"Serper 请求失败：{e}") from e
        if resp.status_code != 200:
            raise ProviderError(f"Serper 返回 HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as e:
            raise ProviderError("Serper 返回的不是 JSON") from e
        items = data.get("organic") or []
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            url = (item.get("link") or "").strip()
            if not url:
                continue
            out.append(
                {
                    "title": (item.get("title") or "").strip(),
                    # "href" is the Serper field name (link); "url"
                    # is the pipeline's canonical key — both carry
                    # the same value so results flow into mining.
                    "href": url,
                    "url": url,
                    "snippet": (item.get("snippet") or "").strip(),
                }
            )
        return out


TAVILY_SEARCH_URL = "https://api.tavily.com/search"


class TavilyProvider:
    """Tavily (tavily.com) — search API with a Bearer key.

    Second in the chain after Serper: 1000 free credits/month
    (resets on the 1st), no card required; one basic search costs
    1 credit. Selected while Serper has no key; Serper takes over
    automatically once its key is set. Needs an API key
    (TAVILY_API_KEY); the key lives in the deployment .env or in
    the workbench settings (DB), never in the repo.
    """

    def __init__(self, api_key: str, label: str = "tavily"):
        self.api_key = api_key
        self.label = label

    def search(self, query: str) -> list[dict]:
        try:
            resp = httpx.post(
                TAVILY_SEARCH_URL,
                json={
                    "query": query,
                    "search_depth": "basic",
                    "max_results": 10,
                    "include_answer": False,
                },
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                timeout=30.0,
            )
        except httpx.HTTPError as e:
            raise ProviderError(f"Tavily 请求失败：{e}") from e
        if resp.status_code != 200:
            raise ProviderError(f"Tavily 返回 HTTP {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as e:
            raise ProviderError("Tavily 返回的不是 JSON") from e
        items = data.get("results") or []
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            url = (item.get("url") or "").strip()
            if not url:
                continue
            out.append(
                {
                    "title": (item.get("title") or "").strip(),
                    # "href" is the pipeline's canonical key
                    # alongside "url" (Serper/Google convention) —
                    # both carry the same value so results flow
                    # into mining.
                    "href": url,
                    "url": url,
                    "snippet": (item.get("content") or "").strip(),
                }
            )
        return out


# Friendly names for the settings page ("当前生效的搜索源").
PROVIDER_DISPLAY_NAMES = {
    "serper#1 (DB)": "Serper（主 key，工作台）",
    "serper#2 (DB)": "Serper（备用 key，工作台）",
    "serper (env)": "Serper（环境变量）",
    "tavily (DB)": "Tavily（工作台）",
    "tavily (env)": "Tavily（环境变量）",
    "brave (DB)": "Brave（工作台）",
    "brave (env)": "Brave（环境变量）",
    "google": "Google（环境变量，仅作兜底——API 已停用）",
    "duckduckgo": "DuckDuckGo（无 key，最后兜底）",
}


def resolve_providers(db: Session | None = None) -> list:
    """Ordered search providers for one mining run.

    Serper keys first (DB key 1, DB key 2, env key), then Tavily
    keys (DB, env), then Brave keys (DB, env), then Google (env key
    + cx — dead branch, kept), then DuckDuckGo (no key). A DB key
    always beats the env key of the same provider; identical key
    values are tried only once per provider. With db=None only env
    keys are considered (keeps the old get_provider() behaviour
    for callers without a session).
    """
    from app.services import app_settings

    chain: list = []
    seen_serper: set[str] = set()
    seen_tavily: set[str] = set()
    seen_brave: set[str] = set()

    def _serper(key_value: str, label: str) -> None:
        value = (key_value or "").strip()
        if value and value not in seen_serper:
            seen_serper.add(value)
            chain.append(SerperProvider(value, label=label))

    def _tavily(key_value: str, label: str) -> None:
        value = (key_value or "").strip()
        if value and value not in seen_tavily:
            seen_tavily.add(value)
            chain.append(TavilyProvider(value, label=label))

    def _brave(key_value: str, label: str) -> None:
        value = (key_value or "").strip()
        if value and value not in seen_brave:
            seen_brave.add(value)
            chain.append(BraveProvider(value, label=label))

    if db is not None:
        _serper(app_settings.get_setting(db, "serper_api_key"), "serper#1 (DB)")
        _serper(app_settings.get_setting(db, "serper_api_key_2"), "serper#2 (DB)")
    _serper(settings.serper_api_key, "serper (env)")
    if db is not None:
        _tavily(app_settings.get_setting(db, "tavily_api_key"), "tavily (DB)")
    _tavily(settings.tavily_api_key, "tavily (env)")
    if db is not None:
        _brave(app_settings.get_setting(db, "brave_api_key"), "brave (DB)")
    _brave(settings.brave_api_key, "brave (env)")
    google_key = (settings.google_search_api_key or "").strip()
    google_cx = (settings.google_search_cx or "").strip()
    if google_key and google_cx:
        chain.append(GoogleProvider(google_key, google_cx))
    chain.append(DuckDuckGoProvider())
    return chain


def get_provider(db: Session | None = None):
    """First provider of the resolution chain (Serper with a key,
    else Tavily with a key, else Brave with a key, else Google with
    key + cx, else DuckDuckGo). `db` lets DB-stored keys (set on
    /settings/search-keys) beat the env keys; without a session
    only env keys are considered."""
    return resolve_providers(db)[0]


def active_source_display(db: Session | None = None) -> str:
    """Friendly name of the provider the next mining run would use
    (for the settings page)."""
    provider = get_provider(db)
    label = getattr(provider, "label", "")
    return PROVIDER_DISPLAY_NAMES.get(label, label or type(provider).__name__)


# ---------------------------------------------------------------------
# Mining run (worker entry point)
# ---------------------------------------------------------------------

def _existing_domains(db: Session) -> set[str]:
    """Domains already known: CRM companies, imported leads, and all
    candidates (including rejected ones — a rejected company is never
    re-surfaced)."""
    known: set[str] = set()
    for company in db.query(Company).all():
        domain = normalize_domain(company.website)
        if domain:
            known.add(domain)
    for lead in db.query(AcquisitionLead).all():
        domain = normalize_domain(lead.website)
        if domain:
            known.add(domain)
    for candidate in db.query(AcquisitionCandidate).all():
        domain = normalize_domain(candidate.website)
        if domain:
            known.add(domain)
    return known


def _result_to_candidate(
    db: Session,
    result: dict,
    country: str,
    query: str,
    known: set[str],
    now: datetime,
) -> AcquisitionCandidate | None:
    """Turn one search result into a pending candidate, or None when
    it is blocked, already known, or has no usable domain."""
    url = (result.get("url") or "").strip()
    domain = normalize_domain(url)
    if not domain or is_blocked_domain(domain):
        return None
    if domain in known:
        return None
    title = (result.get("title") or "").strip()
    snippet = (result.get("snippet") or "").strip()
    candidate = AcquisitionCandidate(
        company_name=company_name_from_title(title, domain),
        website=f"https://{domain}",
        country=country,
        city="",
        source_query=query,
        snippet=snippet[:2000],
        score=score_result(title, snippet),
        status=CandidateStatus.PENDING,
        discovered_at=now,
        notes=f"来源：{url}" if url else "",
    )
    try:
        from app.services import icp

        icp.apply_score(candidate, icp.load_icp(db))
    except Exception:
        pass
    db.add(candidate)
    known.add(domain)
    return candidate


def mine_candidates(
    db: Session,
    provider=None,
    queries: list[tuple[str, str]] | None = None,
    sleep_fn=None,
    now: datetime | None = None,
) -> dict:
    """Run one mining pass: N queries, store only new candidates.

    `provider` defaults to the resolution chain from
    resolve_providers(db) (Serper DB keys, Serper env key, Tavily
    DB key, Tavily env key, Brave DB key, Brave env key, Google,
    DuckDuckGo); an explicitly passed provider is used exactly as
    given, with no failover. `queries`
    defaults to the next rotation slice. `sleep_fn` defaults to
    time.sleep (tests pass a no-op). Never raises: a failed query is
    recorded in stats["errors"] and the run continues; a run that
    fails on every query returns skipped=True. Nothing is imported
    and no mail is sent — candidates are pending until a human
    approves them.
    """
    now = now or datetime.utcnow()
    if not effective_mining_enabled(db):
        return {
            "queries_run": 0,
            "results": 0,
            "new_candidates": 0,
            "skipped": True,
            "errors": ["candidate mining disabled (see /settings/acquisition)"],
        }
    sleep_fn = sleep_fn or time.sleep
    # An explicitly passed provider is used exactly as given (tests);
    # otherwise resolve the failover chain (DB keys first, env keys
    # as fallback) from this run's session.
    chain = [provider] if provider is not None else resolve_providers(db)
    if queries is None:
        queries = next_queries(
            effective_mining_queries_per_run(db), effective_queries(db)
        )
    stats: dict = {
        "queries_run": 0,
        "results": 0,
        "new_candidates": 0,
        "ai_screened": 0,
        "ai_failed": 0,
        "skipped": False,
        "errors": [],
        # Label of the provider that served the first successful
        # query ("" when none did); per-provider failures below
        # carry labels only — key values are never recorded.
        "provider": "",
        "provider_failures": [],
    }
    if not queries:
        stats["skipped"] = True
        return stats
    known = _existing_domains(db)
    new_rows: list[AcquisitionCandidate] = []
    # Providers that failed once are skipped for the rest of the run
    # — but only when another provider remains after them (see the
    # loop below): a bad key fails every query the same way, so
    # retrying it would only burn the remaining queries' time, while
    # the last provider in the chain is retried every query exactly
    # as a single-provider run used to behave.
    dead: set[int] = set()
    for i, (country, query) in enumerate(queries):
        results = None
        for idx, candidate_provider in enumerate(chain):
            if idx in dead:
                continue
            try:
                results = candidate_provider.search(query)
                break
            except Exception as e:  # noqa: BLE001 — try the next provider
                # Only when another provider remains in the chain: a
                # failed provider is skipped for the rest of the run
                # (a bad key fails every query the same way; retrying
                # it would only burn the remaining queries' time).
                # The last provider is never marked dead, so a
                # single-provider run retries it every query exactly
                # as before.
                if idx < len(chain) - 1:
                    dead.add(idx)
                label = getattr(
                    candidate_provider, "label", type(candidate_provider).__name__
                )
                stats["provider_failures"].append(f"{label}: {e}")
        if results is None:
            stats["errors"].append(f"{query}: 全部搜索源失败")
            continue
        stats["queries_run"] += 1
        if not stats["provider"]:
            stats["provider"] = getattr(
                candidate_provider, "label", type(candidate_provider).__name__
            )
        stats["results"] += len(results)
        for result in results:
            row = _result_to_candidate(db, result, country, query, known, now)
            if row is not None:
                new_rows.append(row)
                stats["new_candidates"] += 1
        if i < len(queries) - 1:
            try:
                sleep_fn(QUERY_SLEEP_SECONDS)
            except Exception:  # noqa: BLE001 — sleeping must never fail the run
                pass
    if stats["queries_run"] == 0:
        stats["skipped"] = True
    # Agnes deep research (phase 2): crawl each new candidate's site
    # and ask Agnes once for a structured verdict. Screened first
    # are the highest keyword-scored new candidates; if slots
    # remain, top up with older pending candidates that were never
    # screened (ai_screened_at IS NULL). Fully wrapped: a screening
    # failure is recorded in stats and can never skip the commit
    # below or break the worker.
    try:
        from app.services import candidate_ai

        limit = max(0, candidate_ai.effective_screening_max_per_run(db))
        to_screen = sorted(
            new_rows, key=lambda c: (c.score or 0), reverse=True
        )[:limit]
        if len(to_screen) < limit:
            try:
                db.flush()
                seen_ids = {c.id for c in to_screen}
                backlog = (
                    db.query(AcquisitionCandidate)
                    .filter(
                        AcquisitionCandidate.status == CandidateStatus.PENDING,
                        AcquisitionCandidate.ai_screened_at.is_(None),
                    )
                    .order_by(
                        AcquisitionCandidate.score.desc(),
                        AcquisitionCandidate.discovered_at.desc(),
                    )
                    .limit(limit - len(to_screen))
                    .all()
                )
                to_screen += [c for c in backlog if c.id not in seen_ids]
            except Exception:
                pass
        ai_stats = candidate_ai.screen_new_candidates(
            db, to_screen, sleep_fn=sleep_fn
        )
        stats["ai_screened"] = ai_stats.get("screened", 0)
        stats["ai_failed"] = ai_stats.get("failed", 0)
    except Exception as e:  # noqa: BLE001 — screening must never break mining
        stats["errors"].append(f"AI 预审失败：{e}")
    db.commit()
    return stats


# ---------------------------------------------------------------------
# Review actions (called from the router)
# ---------------------------------------------------------------------

AUTO_APPROVE_MARKER = "自动通过（ICP≥70·邮箱已验证）"


def approve_candidate(
    db: Session,
    candidate: AcquisitionCandidate,
    now: datetime | None = None,
    auto_approved: bool = False,
) -> dict:
    """Approve a candidate: reuse the phase-1 import path to create
    Company + Person + Opportunity (stage 询盘) and a lead in status
    new. Candidates carry no contact email of their own; when AI deep
    research found one (ai_contact_email), it is carried into the
    import, so the lead gets a Person and the 3-step sequence starts
    at once. Without one, no sequence starts — the lead waits for a
    human to find the contact and start outreach.

    Idempotent: an already-imported candidate returns at once. When
    the company/lead already exists in the CRM, confirm_import skips
    it; the candidate is then marked rejected with a note (the queue
    must not keep offering it), not imported.
    """
    now = now or datetime.utcnow()
    if candidate.status == CandidateStatus.IMPORTED:
        return {
            "created": 0,
            "skipped_company": 0,
            "skipped_lead": 0,
            "batch": "",
            "already": True,
            "company_id": candidate.company_id,
            "opportunity_id": candidate.opportunity_id,
        }
    # Contact email priority for the import: a Hunter-verified
    # enriched email first, then the AI screening's contact email.
    # An unverified enriched email is shown to the reviewer only —
    # it is never written into a Person, so the lead waits for a
    # human to find the contact, as before. (Light sanity check
    # only — deliverability is never verified here.)
    enrich_email = (candidate.enrich_email or "").strip().lower()
    email_source = ""
    enrich_usable = (
        candidate.enrich_status == "verified"
        or (
            candidate.enrich_status == "mx_ok"
            and candidate.enrich_source in ("site", "ai", "hunter")
        )
    )
    if (
        enrich_usable
        and "@" in enrich_email
        and "." in enrich_email.split("@", 1)[1]
    ):
        contact_email = enrich_email
        email_source = (
            "enriched-verified"
            if candidate.enrich_status == "verified"
            else "enriched-mx"
        )
    else:
        ai_email = (candidate.ai_contact_email or "").strip().lower()
        if "@" not in ai_email or "." not in ai_email.split("@", 1)[1]:
            ai_email = ""
        contact_email = ai_email
        email_source = "ai" if ai_email else ""
    from app.services import icp as _icp

    notes = candidate.snippet or ""
    if auto_approved:
        notes = f"{notes}\n{AUTO_APPROVE_MARKER}" if notes else AUTO_APPROVE_MARKER
    row = {
        "company_name": candidate.company_name,
        "country": candidate.country,
        "city": candidate.city,
        "website": candidate.website,
        # Buyer segment rides onto the lead (2026-12-18).
        "lead_type": _icp.buyer_type_of_candidate(candidate),
        # Customs candidates keep their refined source key
        # (customs-importyeti etc.) onto the lead for funnel stats.
        "source": candidate.source or "search-mining",
        "lead_score": candidate.icp_score or candidate.score,
        "contact_name": "",
        "contact_email": contact_email,
        # Tailored first email drafted during research rides
        # along to the lead (empty = shared template).
        "custom_subject": candidate.custom_subject or "",
        "custom_body": candidate.custom_body or "",
        "notes": notes,
    }
    batch = new_batch_id(db)
    result = confirm_import(db, [row], batch, source_default=row["source"])
    if result["created"] >= 1:
        # Ecosystem bridge (batch4): remember the company/deal this
        # approval created so the card + result link straight there.
        from app.models import AcquisitionLead as _Lead

        lead = (
            db.query(_Lead)
            .filter(_Lead.batch == batch,
                    _Lead.company_name == candidate.company_name)
            .order_by(_Lead.id.desc())
            .first()
        )
        if lead is not None:
            candidate.company_id = lead.company_id
            candidate.opportunity_id = lead.opportunity_id
            result["lead_id"] = lead.id
            result["company_id"] = lead.company_id
            result["opportunity_id"] = lead.opportunity_id
        candidate.status = CandidateStatus.IMPORTED
        candidate.reviewed_at = now
        suffix = f"已导入为线索（批次 {batch}）。"
        if email_source == "enriched-verified":
            label = (
                "Hunter 已验证"
                if candidate.enrich_source == "hunter"
                else "已验证"
            )
            suffix += f"富化邮箱（{label}）{contact_email} 已带入。"
        elif email_source == "enriched-mx":
            suffix += f"富化邮箱（域名可收信）{contact_email} 已带入。"
        elif contact_email:
            suffix += f"联系邮箱 {contact_email} 已带入。"
        candidate.notes = f"{candidate.notes}\n{suffix}" if candidate.notes else suffix
    else:
        candidate.status = CandidateStatus.REJECTED
        candidate.reviewed_at = now
        suffix = "已存在于 CRM，未重复导入。"
        candidate.notes = f"{candidate.notes}\n{suffix}" if candidate.notes else suffix
    db.add(candidate)
    db.commit()
    return result


def reject_candidate(
    db: Session, candidate: AcquisitionCandidate, now: datetime | None = None
) -> AcquisitionCandidate:
    """Drop a candidate from the review queue (kept in the DB, so the
    same domain is never mined again). Already-reviewed rows are a
    no-op."""
    now = now or datetime.utcnow()
    if candidate.status in (CandidateStatus.REJECTED, CandidateStatus.IMPORTED):
        return candidate
    candidate.status = CandidateStatus.REJECTED
    candidate.reviewed_at = now
    db.add(candidate)
    db.commit()
    return candidate


# ---------------------------------------------------------------------
# Auto-approve (user decision 2026-12-18): candidates at/above the
# ICP threshold with a VERIFIED email import themselves as leads.
# Sequences stay PAUSED (confirm_import creates them paused),
# wave stays 待定， and the outreach switch is untouched — sending
# still needs the operator to start sequences. Daily cap guards
# against a mining burst flooding the workbench.
# ---------------------------------------------------------------------

AUTO_APPROVE_ENABLED_KEY = "auto_approve_enabled"
AUTO_APPROVE_MIN_ICP_KEY = "auto_approve_min_icp"
AUTO_APPROVE_DAILY_CAP_KEY = "auto_approve_daily_cap"
AUTO_APPROVE_DEFAULT_MIN_ICP = 70
AUTO_APPROVE_DEFAULT_DAILY_CAP = 20


def auto_approve_settings(db: Session) -> dict:
    from app.services import app_settings

    def _int(key: str, default: int) -> int:
        raw = app_settings.get_setting(db, key)
        try:
            return int(raw)
        except (TypeError, ValueError):
            return default

    return {
        # Default ON per the user's 2026-12-18 decision.
        "enabled": app_settings.get_setting(db, AUTO_APPROVE_ENABLED_KEY) != "0",
        "min_icp": _int(AUTO_APPROVE_MIN_ICP_KEY, AUTO_APPROVE_DEFAULT_MIN_ICP),
        "daily_cap": _int(
            AUTO_APPROVE_DAILY_CAP_KEY, AUTO_APPROVE_DEFAULT_DAILY_CAP
        ),
    }


def auto_approved_today(db: Session, now: datetime | None = None) -> int:
    from app.models import AcquisitionLead

    now = now or datetime.utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return (
        db.query(AcquisitionLead)
        .filter(
            AcquisitionLead.created_at >= day_start,
            AcquisitionLead.notes.contains(AUTO_APPROVE_MARKER),
        )
        .count()
    )


def run_auto_approve(db: Session, now: datetime | None = None) -> dict:
    """One auto-approve pass. Eligible: PENDING, icp_score >=
    threshold, enrich_status == "verified" (never accept_all /
    mx_ok / unverified), enrich_email present. Duplicates are
    marked rejected by approve_candidate's existing semantics.
    Returns {enabled, approved, skipped_duplicate, remaining_cap}."""
    now = now or datetime.utcnow()
    cfg = auto_approve_settings(db)
    if not cfg["enabled"]:
        return {"enabled": False, "approved": 0, "skipped_duplicate": 0,
                "remaining_cap": 0}
    remaining = max(0, cfg["daily_cap"] - auto_approved_today(db, now))
    if remaining == 0:
        return {"enabled": True, "approved": 0, "skipped_duplicate": 0,
                "remaining_cap": 0}
    eligible = (
        db.query(AcquisitionCandidate)
        .filter(
            AcquisitionCandidate.status == CandidateStatus.PENDING,
            AcquisitionCandidate.icp_score >= cfg["min_icp"],
            AcquisitionCandidate.enrich_status == "verified",
            AcquisitionCandidate.enrich_email != "",
        )
        .order_by(AcquisitionCandidate.icp_score.desc())
        .all()
    )
    approved = 0
    skipped = 0
    for cand in eligible:
        if approved >= remaining:
            break
        result = approve_candidate(db, cand, now=now, auto_approved=True)
        if result.get("created", 0) >= 1:
            approved += 1
        else:
            skipped += 1
    return {
        "enabled": True,
        "approved": approved,
        "skipped_duplicate": skipped,
        "remaining_cap": max(0, remaining - approved),
    }
