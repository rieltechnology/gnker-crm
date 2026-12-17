"""Customs enrichment — email finding + verification for high-fit
candidates (phase 2, customs pipeline).

Only candidates the AI screening already judged high-fit get
enriched, and only by a human pressing the button on the review
page (never scheduled, never automatic). The flow per candidate:

1. Crawl the company's own site (homepage + up to 2 contact/about
   pages, httpx first via page_fetch) and pull out email addresses
   and public LinkedIn links found there.
2. When a Hunter key is configured, verify the best address found
   (Email Verifier) — or find one first (Email Finder) when the
   site shows none. Hunter is the only provider wired in today;
   the provider protocol below leaves the slot for Snov.io later
   (same find/verify shape, no code change in the orchestrator).
3. Without a Hunter key the run still works: site crawl + role
   pattern guesses (info@/sales@/contact@/hello@/support@), all
   marked unverified. A missing key is never an error and never
   skips the candidate.
4. Public LinkedIn evidence: the existing search chain
   (Serper/Tavily) is asked for the company's LinkedIn page and
   possible procurement contacts; only the public result URLs are
   recorded for the reviewer to check. When one of them is a
   personal profile (/in/...), Bright Data's read-only dataset API
   (free 5,000 records/month, no login) fetches that one public
   profile to check the person is still at the company in that
   role; the verified name/position/city is recorded as evidence.
   Company pages are never fetched (different dataset). LinkedIn
   is never logged into, never automated, never messaged.

Honest limits (also in the full-automation report): Hunter itself
says verification is never 100% certain, and an accept-all domain
cannot confirm a specific address exists — so "accept_all" is its
own status, never treated as verified. An unverified address is
shown to the reviewer only; it is never written into a Person
(see mining.approve_candidate, which only carries a verified
enriched email).

Per-run cap: candidate_enrichment_max_per_run (default 5, same as
the AI screening cap), set on /settings/acquisition.
"""

import json
import re
from datetime import datetime
from urllib.parse import urlparse

from sqlalchemy import or_ as _or
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AcquisitionCandidate, CandidateAIFit
from app.services import candidate_ai, hunter, page_fetch

# ---------------------------------------------------------------------
# Provider abstraction (Hunter today, Snov.io later)
# ---------------------------------------------------------------------

class EnrichmentProvider:
    """find_email(domain) / verify_email(email) shape. A provider
    returns None when it found nothing (finder) or the check is
    still in progress (verifier, HTTP 202); it raises HunterError
    (or the provider's own error) on auth/quota/network failure."""

    label = "base"

    def find_email(self, domain: str, first_name: str = "", last_name: str = ""):
        raise NotImplementedError

    def verify_email(self, email: str):
        raise NotImplementedError


class HunterProvider(EnrichmentProvider):
    """Hunter (hunter.io, free 50 credits/month)."""

    label = "hunter"

    def find_email(self, domain: str, first_name: str = "", last_name: str = ""):
        return hunter.find_email(domain, first_name, last_name)

    def verify_email(self, email: str):
        return hunter.verify_email(email)


PROVIDERS = {"hunter": HunterProvider}


def resolve_provider(db: Session | None = None):
    """The enrichment provider for this run: Hunter when its key is
    configured, else None (the run continues without it, marking
    everything unverified)."""
    if hunter.is_configured():
        return HunterProvider()
    return None


def effective_enrichment_max_per_run(db: Session | None = None) -> int:
    """Per-run enrichment cap: the workbench override
    (candidate_enrichment_max_per_run, set on /settings/acquisition)
    wins; without one the env default
    (CANDIDATE_ENRICHMENT_MAX_PER_RUN, default 5) applies.
    Clamped to 0-20."""
    from app.services import app_settings

    return app_settings.get_int_setting(
        db, "candidate_enrichment_max_per_run",
        settings.candidate_enrichment_max_per_run, min_value=0, max_value=20,
    )


def is_high_fit(candidate: AcquisitionCandidate) -> bool:
    """High-fit means worth spending enrichment effort on: the AI
    screening judged it a likely distributor, its AI score is 80+
    (the screening's own clear-fit band), or its ICP score reaches
    the auto-enrich threshold (60)."""
    if candidate.ai_fit == CandidateAIFit.LIKELY:
        return True
    if (candidate.ai_score or 0) >= 80:
        return True
    return (getattr(candidate, "icp_score", 0) or 0) >= 60


# ---------------------------------------------------------------------
# Email extraction from crawled pages
# ---------------------------------------------------------------------

_EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"
)
_MAILTO_RE = re.compile(r"mailto:([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})", re.I)

# Local parts that are never a buyer contact.
_NOISE_LOCALS = {
    "noreply", "no-reply", "donotreply", "do-not-reply", "postmaster",
    "abuse", "webmaster", "mailer-daemon", "unsubscribe", "example",
    "test", "spam", "privacy", "legal", "dmca",
}
# Domains that are never a company contact address.
_NOISE_DOMAINS = {"example.com", "example.org", "example.net", "test.com", "localhost"}

# Role addresses, in the order they are guessed.
ROLE_LOCALS = ("info", "sales", "contact", "hello", "support")


def _valid_email(email: str) -> bool:
    """Shape check only (deliverability is Hunter's job, never
    assumed here)."""
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        return False
    local, _, domain = email.partition("@")
    if not local or not domain or "." not in domain:
        return False
    if local in _NOISE_LOCALS or domain in _NOISE_DOMAINS:
        return False
    return bool(_EMAIL_RE.fullmatch(email))


def extract_emails(html: str) -> list[str]:
    """Email addresses found in raw HTML (visible text + mailto:
    links), lowercased, deduped, noise filtered, in first-seen
    order."""
    found: list[str] = []
    seen: set[str] = set()
    for email in _MAILTO_RE.findall(html or ""):
        email = email.strip().lower()
        if _valid_email(email) and email not in seen:
            seen.add(email)
            found.append(email)
    for email in _EMAIL_RE.findall(html or ""):
        email = email.strip().lower()
        if _valid_email(email) and email not in seen:
            seen.add(email)
            found.append(email)
    return found


def _rank_site_emails(emails: list[str], domain: str) -> list[str]:
    """Best first: same-domain personal addresses, then same-domain
    role addresses, then anything else. A named person beats
    info@; info@ beats a Gmail address found on the site."""
    domain = (domain or "").lower()

    def rank(email: str) -> tuple[int, int]:
        local, _, host = email.partition("@")
        same = 0 if host.lower() == domain else 1
        role = 0 if local in ROLE_LOCALS else -1
        # Personal same-domain first (0, -1), role same-domain
        # second (0, 0), other-domain last (1, *).
        return (same, role)

    return sorted(emails, key=rank)


def extract_linkedin_links(html: str) -> list[str]:
    """Public LinkedIn URLs found in page HTML (company pages and
    personal profiles alike) — recorded as evidence only, never
    fetched. Deduped, capped at 5."""
    found: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(
        r"https?://(?:www\.)?linkedin\.com/[A-Za-z0-9\-_/%?=&.]+", html or ""
    ):
        url = match.group(0).rstrip(".,;\"'").split("#", 1)[0]
        try:
            host = urlparse(url).hostname or ""
        except ValueError:
            continue
        if "linkedin.com" not in host.lower():
            continue
        if url not in seen:
            seen.add(url)
            found.append(url)
        if len(found) >= 5:
            break
    return found


def crawl_site_emails(website: str) -> dict:
    """Crawl a company's own site for contact emails + LinkedIn
    links: homepage first, then up to 2 contact/about pages found
    on it (same-domain, contact links first). Returns
    {"emails": [...ranked...], "linkedin_links": [...]}. Never
    raises: a failed fetch just yields fewer pages."""
    out: dict = {"emails": [], "linkedin_links": []}
    website = (website or "").strip()
    if not website:
        return out
    try:
        from app.services.candidate_mining import normalize_domain

        domain = normalize_domain(website)
    except Exception:
        domain = ""
    pages_html: list[str] = []
    try:
        homepage_html, _text = page_fetch.fetch_homepage(website)
        pages_html.append(homepage_html)
    except Exception:
        return out
    try:
        links = candidate_ai.extract_internal_links(homepage_html, website)
        for url in candidate_ai.prioritize_links(links)[:2]:
            try:
                pages_html.append(page_fetch.fetch_html(url))
            except Exception:
                continue
    except Exception:
        pass
    emails: list[str] = []
    linkedin: list[str] = []
    for html in pages_html:
        for email in extract_emails(html):
            if email not in emails:
                emails.append(email)
        for url in extract_linkedin_links(html):
            if url not in linkedin:
                linkedin.append(url)
    out["emails"] = _rank_site_emails(emails, domain)
    out["linkedin_links"] = linkedin[:5]
    return out


# ---------------------------------------------------------------------
# LinkedIn public-search evidence (search results only, never login)
# ---------------------------------------------------------------------

def search_linkedin_public(
    db: Session | None, company_name: str, search_fn=None
) -> list[dict]:
    """Ask the existing search chain for the company's public
    LinkedIn presence: the company page and possible procurement
    contacts. Only the public result URLs are kept (title + url),
    for the reviewer to check by hand. LinkedIn is never logged
    into, never fetched, never automated. Returns [] on any
    failure. `search_fn(query)` (tests) replaces the provider
    chain; it must return result dicts with title/url keys."""
    name = (company_name or "").strip()
    if not name:
        return []
    queries = [f'"{name}" LinkedIn', f'"{name}" procurement manager LinkedIn']
    results: list[dict] = []
    if search_fn is not None:
        providers = [None]
    else:
        from app.services import candidate_mining

        providers = candidate_mining.resolve_providers(db)
    for query in queries:
        found = None
        for provider in providers:
            try:
                if search_fn is not None:
                    found = search_fn(query)
                else:
                    found = provider.search(query)
                break
            except Exception:
                continue
        if not found:
            continue
        for item in found:
            if not isinstance(item, dict):
                continue
            url = (item.get("url") or item.get("href") or "").strip()
            try:
                host = urlparse(url).hostname or ""
            except ValueError:
                continue
            if "linkedin.com" not in host.lower():
                continue
            entry = {
                "title": (item.get("title") or "").strip()[:200],
                "url": url[:500],
            }
            if entry not in results:
                results.append(entry)
            if len(results) >= 5:
                return results
    return results[:5]


def verify_linkedin_profile(links: list, fetch_fn=None) -> dict | None:
    """Read-only check of the first personal LinkedIn profile in
    `links` (dicts with a "url" key): Bright Data fetches that one
    public /in/ profile and returns {name, position, city, url}.
    Company pages (/company/...) and any non-/in/ link are never
    fetched; at most one profile is fetched per candidate. Returns
    None when there is no personal profile link, no Bright Data
    key, or the fetch fails. Never raises. `fetch_fn(url)`
    (tests) replaces brightdata.fetch_profile."""
    for entry in links or []:
        if not isinstance(entry, dict):
            continue
        url = (entry.get("url") or "").strip()
        if not url:
            continue
        try:
            path = urlparse(url).path or ""
            host = urlparse(url).hostname or ""
        except ValueError:
            continue
        if "linkedin.com" not in host.lower():
            continue
        if not path.startswith("/in/"):
            continue
        try:
            if fetch_fn is not None:
                return fetch_fn(url)
            from app.services import brightdata

            return brightdata.fetch_profile(url)
        except Exception:
            return None
    return None


# ---------------------------------------------------------------------
# Enrichment run
# ---------------------------------------------------------------------

def _pattern_guesses(domain: str) -> list[str]:
    """Role-address guesses for a domain (info@/sales@/contact@/
    hello@/support@). Unverified by definition — never sent to
    Hunter for verification, only shown to the reviewer."""
    domain = (domain or "").strip().lower()
    if not domain:
        return []
    return [f"{local}@{domain}" for local in ROLE_LOCALS]


def mx_accepts_mail(email: str, resolver=None) -> dict:
    """Built-in deliverability pre-check: does the email's domain
    publish MX records (or fall back to A/AAAA per RFC 5321)?

    This proves the domain accepts mail; it does NOT prove the
    specific mailbox exists, so callers must label the result
    mx_ok, never verified. Never raises; DNS failures return
    {"mx": False, "error": ...}. `resolver` is injectable for
    tests (an object with .resolve(name, rdtype)).
    """
    domain = (email or "").split("@")[-1].strip().lower()
    if not domain or "." not in domain:
        return {"mx": False, "error": "bad-domain"}
    try:
        if resolver is None:
            import dns.resolver

            resolver = dns.resolver
        try:
            answers = resolver.resolve(domain, "MX")
            hosts = [str(getattr(r, "exchange", r)).rstrip(".") for r in answers]
            if hosts:
                return {"mx": True, "hosts": hosts[:3]}
        except Exception:
            pass
        # No MX: RFC 5321 implicit MX via A/AAAA.
        for rdtype in ("A", "AAAA"):
            try:
                answers = resolver.resolve(domain, rdtype)
                if list(answers):
                    return {"mx": True, "hosts": [domain], "implicit": True}
            except Exception:
                continue
        return {"mx": False, "error": "no-mx"}
    except Exception as e:  # noqa: BLE001 — DNS trouble is data, not a crash
        return {"mx": False, "error": e.__class__.__name__}


def enrich_candidate(
    db: Session,
    candidate: AcquisitionCandidate,
    provider=None,
    search_fn=None,
    brightdata_fn=None,
) -> dict:
    """Enrich one pending, screened, high-fit candidate. Never
    raises: every step is wrapped; a failed step is recorded in
    enrich_notes and the run continues. Writes the enrichment
    fields onto the candidate and commits.

    Returns {"enriched": bool, "email": str, "status": str,
    "source": str, "hunter_configured": bool, "linkedin_links":
    [...], "error": str}. "enriched" is False when the guards
    refuse (not pending / not screened / not high-fit) or when
    nothing usable was found at all.
    """
    result: dict = {
        "enriched": False,
        "email": "",
        "status": "",
        "source": "",
        "hunter_configured": False,
        "linkedin_links": [],
        "error": "",
        "reason": "",
    }
    if candidate.status != "pending":
        result["error"] = "仅待审核候选可富化"
        result["reason"] = "not-pending"
        return result
    if candidate.ai_screened_at is None:
        result["error"] = "未做 AI 初筛，请先跑 AI 预审"
        result["reason"] = "not-screened"
        return result
    if not is_high_fit(candidate):
        result["error"] = "仅高分候选可富化（AI 认为是分销商或 AI 分数 ≥ 80）"
        result["reason"] = "not-high-fit"
        return result
    try:
        from app.services.candidate_mining import normalize_domain

        domain = normalize_domain(candidate.website)
    except Exception:
        domain = ""
    notes: dict = {"sources": [], "linkedin_links": []}
    if provider is None:
        provider = resolve_provider(db)
    result["hunter_configured"] = provider is not None

    # 1. Crawl the company's own site.
    site_emails: list[str] = []
    site_linkedin: list[str] = []
    try:
        crawled = crawl_site_emails(candidate.website)
        site_emails = crawled.get("emails") or []
        site_linkedin = crawled.get("linkedin_links") or []
        if site_emails:
            notes["sources"].append(f"site:{site_emails[0]}")
    except Exception as e:  # noqa: BLE001 — crawl failure never blocks enrichment
        notes["sources"].append(f"site:error:{e.__class__.__name__}")

    # 2. Public LinkedIn evidence (search results only).
    try:
        linkedin = search_linkedin_public(db, candidate.company_name, search_fn)
        result["linkedin_links"] = linkedin
        notes["linkedin_links"] = linkedin
    except Exception as e:  # noqa: BLE001 — search failure never blocks enrichment
        notes["linkedin_links"] = []
        notes["sources"].append(f"linkedin:error:{e.__class__.__name__}")
    for url in site_linkedin:
        entry = {"title": "", "url": url}
        if entry not in notes["linkedin_links"]:
            notes["linkedin_links"].append(entry)
    notes["linkedin_links"] = notes["linkedin_links"][:5]
    result["linkedin_links"] = notes["linkedin_links"]

    # 2b. Read-only check of the first personal profile link:
    # Bright Data fetches that one public /in/ profile; on success
    # the verified name/position/city is recorded as evidence
    # alongside the link. No key, no profile link, or a failed
    # fetch keeps the links-only evidence — never an error, and
    # the AI score/fit is never touched by this step.
    try:
        verified_profile = verify_linkedin_profile(
            notes["linkedin_links"], fetch_fn=brightdata_fn
        )
        if verified_profile:
            notes["linkedin_verified"] = verified_profile
    except Exception:
        pass

    # 3. Candidate emails in priority order: site, then the
    # screening's contact email, then role patterns (last resort).
    ordered: list[dict] = []
    seen: set[str] = set()
    for email in site_emails:
        if email not in seen:
            seen.add(email)
            ordered.append({"email": email, "source": "site"})
    # A previously recorded published email (e.g. from research
    # import) is evidence too: keep it in the running so a crawl
    # miss never downgrades it to a pattern guess.
    prior_email = (candidate.enrich_email or "").strip().lower()
    prior_source = (candidate.enrich_source or "").strip()
    if (
        _valid_email(prior_email)
        and prior_source in ("site", "ai", "hunter")
        and prior_email not in seen
    ):
        seen.add(prior_email)
        ordered.append({"email": prior_email, "source": prior_source})
    ai_email = (candidate.ai_contact_email or "").strip().lower()
    if _valid_email(ai_email) and ai_email not in seen:
        seen.add(ai_email)
        ordered.append({"email": ai_email, "source": "ai"})
    pattern_emails = _pattern_guesses(domain)
    for email in pattern_emails:
        if email not in seen:
            seen.add(email)
            ordered.append({"email": email, "source": "pattern"})

    # 4. Hunter verification (only when configured). Verify the
    # best found addresses first (up to 3 — each costs 0.5 credit);
    # when the site shows nothing, ask the Finder for one address
    # first (1 credit when found). A Hunter failure (bad key,
    # quota, network) is recorded and the run falls back to the
    # unverified path — it never fails the enrichment.
    hunter_error = ""
    hunter_score = None
    hunter_status = ""
    verified: dict | None = None
    accept_all_email: dict | None = None
    if provider is not None:
        to_verify = [c for c in ordered if c["source"] in ("site", "ai")][:3]
        if not to_verify:
            try:
                found = provider.find_email(domain)
                if found and _valid_email(found.get("email") or ""):
                    to_verify = [{
                        "email": found["email"].lower(),
                        "source": "hunter",
                        "finder": found,
                    }]
                    hunter_score = found.get("score")
                    notes["sources"].append("hunter:finder")
            except Exception as e:  # noqa: BLE001 — Hunter failure falls back
                hunter_error = str(e)[:200]
        for item in to_verify:
            try:
                verdict = provider.verify_email(item["email"])
            except Exception as e:  # noqa: BLE001 — Hunter failure falls back
                hunter_error = str(e)[:200]
                break
            if verdict is None:
                # Still in progress (HTTP 202): treat as unknown.
                continue
            hunter_score = verdict.get("score")
            hunter_status = verdict.get("status") or ""
            if verdict.get("status") == "valid" and not verdict.get("accept_all"):
                verified = item
                notes["sources"].append(f"hunter:verified:{item['email']}")
                break
            if verdict.get("status") == "accept_all" or verdict.get("accept_all"):
                # The domain accepts everything: this address cannot
                # be confirmed. Flag it, don't treat it as verified,
                # and don't burn more credits on the same domain.
                accept_all_email = item
                notes["sources"].append(f"hunter:accept_all:{item['email']}")
                break
            # invalid / unknown / webmail / disposable: try the next
            # address (a different local part may verify).
            notes["sources"].append(
                f"hunter:{verdict.get('status')}:{item['email']}"
            )
    if hunter_error:
        notes["hunter_error"] = hunter_error
    if hunter_score is not None:
        notes["hunter_score"] = hunter_score
    if hunter_status:
        notes["hunter_status"] = hunter_status

    # 5. Pick the result. Verified wins; accept-all is flagged on
    # its own; otherwise the best found address is kept unverified,
    # upgraded to mx_ok when the built-in MX check proves the
    # domain accepts mail (address existence stays unconfirmed).
    chosen: dict | None = None
    status = ""
    if verified is not None:
        chosen = verified
        status = "verified"
    elif accept_all_email is not None:
        chosen = accept_all_email
        status = "accept_all"
    elif ordered:
        chosen = ordered[0]
        status = "unverified"
        if chosen["source"] in ("site", "ai", "hunter"):
            mx = mx_accepts_mail(chosen["email"])
            notes["mx_check"] = mx
            if mx.get("mx"):
                status = "mx_ok"
    if chosen is None:
        candidate.enrich_email = ""
        candidate.enrich_status = "failed"
        candidate.enrich_source = ""
        candidate.enrich_verified_at = None
        notes["error"] = "未找到可用邮箱"
        candidate.enrich_notes = json.dumps(notes, ensure_ascii=False)
        try:
            db.add(candidate)
            db.commit()
        except Exception:
            db.rollback()
        result["status"] = "failed"
        result["error"] = "未找到可用邮箱"
        result["reason"] = "no-email"
        return result
    candidate.enrich_email = chosen["email"]
    candidate.enrich_status = status
    candidate.enrich_source = chosen["source"]
    candidate.enrich_verified_at = (
        datetime.utcnow() if status == "verified" else None
    )
    candidate.enrich_notes = json.dumps(notes, ensure_ascii=False)
    try:
        db.add(candidate)
        db.commit()
    except Exception:
        db.rollback()
        result["error"] = "保存富化结果失败"
        result["reason"] = "save-failed"
        return result
    result.update(
        {
            "enriched": True,
            "email": chosen["email"],
            "status": status,
            "source": chosen["source"],
            "reason": status,
        }
    )
    return result


def enrich_pending_candidates(
    db: Session, limit: int | None = None, provider=None, search_fn=None,
    brightdata_fn=None,
) -> dict:
    """Batch helper: enrich pending, screened, high-fit candidates
    (highest AI score first), up to the per-run cap. Human-triggered
    only — nothing here runs on a schedule. Returns counts."""
    cap = (
        limit
        if limit is not None
        else effective_enrichment_max_per_run(db)
    )
    todo = (
        db.query(AcquisitionCandidate)
        .filter(
            AcquisitionCandidate.status == "pending",
            AcquisitionCandidate.ai_screened_at.isnot(None),
            _or(
                AcquisitionCandidate.ai_fit == CandidateAIFit.LIKELY,
                AcquisitionCandidate.ai_score >= 80,
            ),
        )
        .order_by(
            AcquisitionCandidate.ai_score.desc().nulls_last(),
            AcquisitionCandidate.discovered_at.desc(),
        )
        .limit(max(0, cap))
        .all()
    )
    stats = {"total": len(todo), "enriched": 0, "failed": 0}
    for candidate in todo:
        outcome = enrich_candidate(
            db, candidate, provider=provider, search_fn=search_fn,
            brightdata_fn=brightdata_fn,
        )
        if outcome.get("enriched"):
            stats["enriched"] += 1
        else:
            stats["failed"] += 1
    return stats
