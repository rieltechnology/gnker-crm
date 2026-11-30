"""Hunter client (hunter.io, free tier) — email finding + verification
for the customs enrichment pipeline.

Hunter Free is 50 credits/month, no card required: Email Finder costs
1 credit when an address is found, Email Verifier 0.5 credit. Only
high-fit candidates are enriched, a few to a dozen a month, so the
free tier covers the volume (about 30 enriched candidates/month
would hit the cap).

The API key is read from the workbench settings store first
(`hunter_api_key`, filled in on the /settings/search-keys page),
with the deployment .env (HUNTER_API_KEY) as fallback. It is never
stored in the repo, never logged, and only ever sent as the
`api_key` query parameter, as in Hunter's own API examples. When
the key is absent the client is unconfigured and enrichment runs
without Hunter (site crawl + pattern guesses, marked unverified).

Endpoints verified against Hunter's API Reference V2
(hunter.io/api-documentation/v2, 2026-11-30):
- Email Finder: GET /v2/email-finder?domain=<domain>&api_key=<key>
  (optional first_name/last_name). data: {email, score,
  accept_all, position, linkedin_url, company, provenance,
  verification: {status}}. No email found -> data.email empty.
- Email Verifier: GET /v2/email-verifier?email=<email>&api_key=<key>.
  data.status: valid | invalid | accept_all | webmail | disposable |
  unknown; data.result: deliverable | undeliverable | risky.
  HTTP 202 means the verification is still in progress (polling the
  same endpoint counts once) — the caller treats it as unknown
  instead of polling in a loop.
"""

import httpx

from app.config import settings

HUNTER_API_BASE = "https://api.hunter.io/v2"


class HunterError(Exception):
    """Hunter call failed. The message is user-facing (Chinese)."""


def _resolve_key() -> str:
    """Hunter API key: DB setting first, .env fallback.

    The DB read uses its own short-lived session so this works from
    the worker and from enrichment calls that carry no session. Any
    DB failure (missing table, unreachable DB in tests) falls back
    to the env key instead of raising.
    """
    db_key = ""
    try:
        from app.database import SessionLocal
        from app.services import app_settings

        session = SessionLocal()
        try:
            db_key = app_settings.get_setting(session, "hunter_api_key")
        finally:
            session.close()
    except Exception:
        db_key = ""
    return (db_key or settings.hunter_api_key or "").strip()


def is_configured() -> bool:
    """True when a Hunter API key is present (settings page or env)."""
    return bool(_resolve_key())


def _get(path: str, params: dict) -> dict:
    """One Hunter GET. Returns the parsed `data` dict. Raises
    HunterError with a user-friendly message on any failure. The
    API key is only ever sent as the api_key query parameter, never
    logged and never included in an error message."""
    key = _resolve_key()
    if not key:
        raise HunterError(
            "未配置 Hunter API Key：请在设置页填 Hunter Key，"
            "或在服务器 .env 里设置 HUNTER_API_KEY。"
        )
    try:
        resp = httpx.get(
            f"{HUNTER_API_BASE}{path}",
            params={**params, "api_key": key},
            timeout=30.0,
        )
    except httpx.HTTPError as e:
        raise HunterError(
            f"Hunter 请求失败（网络错误：{e.__class__.__name__}），请稍后重试。"
        ) from e
    if resp.status_code == 202:
        # Verifier only: still in progress. The caller treats it
        # as unknown instead of polling in a loop.
        return {"__in_progress__": True}
    if resp.status_code == 401:
        raise HunterError("Hunter Key 无效：请检查设置页填的 Key 是否正确。")
    if resp.status_code == 429:
        raise HunterError(
            "Hunter 额度已用完（免费档每月 50 次）：等下月重置，或升级套餐。"
        )
    if resp.status_code != 200:
        try:
            errors = resp.json().get("errors") or []
            detail = (errors[0].get("details") or "") if errors else ""
        except ValueError:
            detail = ""
        suffix = f"：{detail[:200]}" if detail else "，请稍后重试。"
        raise HunterError(f"Hunter 返回错误（HTTP {resp.status_code}）{suffix}")
    try:
        data = resp.json().get("data") or {}
    except ValueError as e:
        raise HunterError("Hunter 返回了无法解析的结果，请稍后重试。") from e
    if not isinstance(data, dict):
        raise HunterError("Hunter 返回了无法解析的结果，请稍后重试。")
    return data


def find_email(
    domain: str, first_name: str = "", last_name: str = ""
) -> dict | None:
    """Hunter Email Finder: the most likely address for a domain.

    Returns None when Hunter found no address (data.email empty).
    Otherwise a dict: email, score, accept_all, position,
    linkedin_url, company, provenance ("found" = seen on the web,
    anything else = inferred), sources (list of source URLs),
    verification_status (Hunter's own last check, may be empty).
    """
    domain = (domain or "").strip()
    if not domain:
        return None
    params: dict = {"domain": domain}
    if first_name.strip():
        params["first_name"] = first_name.strip()
    if last_name.strip():
        params["last_name"] = last_name.strip()
    data = _get("/email-finder", params)
    email = (data.get("email") or "").strip().lower()
    if not email:
        return None
    sources = []
    for item in (data.get("sources") or []):
        if isinstance(item, dict) and item.get("uri"):
            sources.append(str(item["uri"])[:500])
    verification = data.get("verification") or {}
    return {
        "email": email,
        "score": data.get("score"),
        "accept_all": bool(data.get("accept_all")),
        "position": str(data.get("position") or "")[:200],
        "linkedin_url": str(data.get("linkedin_url") or "")[:500],
        "company": str(data.get("company") or "")[:255],
        "provenance": str(data.get("provenance") or ""),
        "sources": sources[:5],
        "verification_status": str(verification.get("status") or "")
        if isinstance(verification, dict)
        else "",
    }


def verify_email(email: str) -> dict | None:
    """Hunter Email Verifier: deliverability signals for one address.

    Returns None when the verification is still in progress (HTTP
    202) — the caller treats it as unknown. Otherwise a dict:
    status (valid | invalid | accept_all | webmail | disposable |
    unknown), result (deliverable | undeliverable | risky), score,
    accept_all, regexp, gibberish, disposable, webmail,
    mx_records, smtp_check, block, sources (list of source URLs).
    """
    email = (email or "").strip().lower()
    if not email:
        return None
    data = _get("/email-verifier", {"email": email})
    if data.get("__in_progress__"):
        return None
    sources = []
    for item in (data.get("sources") or []):
        if isinstance(item, dict) and item.get("uri"):
            sources.append(str(item["uri"])[:500])
    return {
        "status": str(data.get("status") or "unknown"),
        "result": str(data.get("result") or ""),
        "score": data.get("score"),
        "accept_all": bool(data.get("accept_all")),
        "regexp": bool(data.get("regexp")),
        "gibberish": bool(data.get("gibberish")),
        "disposable": bool(data.get("disposable")),
        "webmail": bool(data.get("webmail")),
        "mx_records": bool(data.get("mx_records")),
        "smtp_check": bool(data.get("smtp_check")),
        "block": bool(data.get("block")),
        "sources": sources[:5],
    }
