"""Bright Data client — read-only LinkedIn profile lookup for the
customs enrichment pipeline.

Bright Data Free is 5,000 records/month, no card required, reset on
the 1st (verified on brightdata.com/pricing 2026-11-30): the free
allowance covers the LinkedIn Scraper API. Only high-fit
candidates are enriched, a few to a dozen a month, so the free
tier covers the volume many times over.

The API key is read from the workbench settings store first
(`brightdata_api_key`, filled in on the /settings/search-keys
page), with the deployment .env (BRIGHTDATA_API_KEY) as fallback.
It is never stored in the repo, never logged, and only ever sent
as a Bearer token. When the key is absent the client is
unconfigured and enrichment keeps recording LinkedIn links only
(no verified profile, no error).

Endpoint (LinkedIn profile dataset, dataset id verified against
Bright Data's own marketplace listing 2026-11-30):
- POST /datasets/v3/scrape?dataset_id=gd_l1viktl72bvl7bjuj0&format=json
  with body [{"url": "<profile url>"}]. `format=json` is
  mandatory: without it the API answers 400. A fast call returns
  the records as a JSON list; a slow one returns a snapshot_id and
  the caller polls GET /datasets/v3/snapshot/{snapshot_id} until
  the records arrive (a few minutes at most).
- Only public personal profile URLs (/in/...) are fetched, one
  per candidate. Company pages (/company/...) use a different
  dataset and are never fetched here.
- Any failure (no key, 400, 401, quota exhausted, timeout) returns
  None — never raises, never interrupts enrichment. When the free
  quota is exhausted and the account holds no prepaid funds the
  API errors out instead of charging, so a failure here can never
  spend money.
"""

import time

import httpx

from app.config import settings

BRIGHTDATA_API_BASE = "https://api.brightdata.com"
LINKEDIN_PROFILE_DATASET_ID = "gd_l1viktl72bvl7bjuj0"
_POLL_INTERVAL_S = 5.0
_POLL_MAX_ATTEMPTS = 30  # ~150s, inside the ~3 minute budget


class BrightDataError(Exception):
    """Bright Data call failed. The message is user-facing (Chinese)."""


def _resolve_key() -> str:
    """Bright Data API token: DB setting first, .env fallback.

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
            db_key = app_settings.get_setting(session, "brightdata_api_key")
        finally:
            session.close()
    except Exception:
        db_key = ""
    return (db_key or settings.brightdata_api_key or "").strip()


def is_configured() -> bool:
    """True when a Bright Data API token is present (settings page or env)."""
    return bool(_resolve_key())


def _first_str(record: dict, *keys: str) -> str:
    """First non-empty string among the given field names."""
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _extract_profile(record: dict, url: str) -> dict | None:
    """A Bright Data profile record reduced to the evidence the
    review page shows: name, current position, city, profile URL.
    Returns None when the record carries no usable name (identity
    unverifiable). Field names are looked up tolerantly — the
    dataset returns several spellings across records."""
    if not isinstance(record, dict):
        return None
    name = _first_str(record, "name", "full_name", "profile_name")
    if not name:
        return None
    position = _first_str(
        record, "position", "current_title", "headline", "title"
    )
    if not position:
        # Current job is usually the first experience entry.
        experience = record.get("experience")
        if isinstance(experience, list) and experience:
            first = experience[0]
            if isinstance(first, dict):
                position = _first_str(first, "title", "position")
    city = _first_str(record, "city", "location", "city_and_country")
    return {
        "name": name[:200],
        "position": position[:200],
        "city": city[:200],
        "url": (record.get("url") or url or "")[:500],
    }


def _records_from(payload) -> list | None:
    """Records from a scrape/snapshot response payload: a list is
    the records themselves; a dict with a "data" list carries them.
    Anything else means "not records" (None)."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            return data
    return None


def _poll_snapshot(snapshot_id: str, key: str, _get=None, _sleep=None):
    """Poll a snapshot until its records arrive. Returns the first
    record, or None (not ready in time / error / empty). Never
    raises."""
    get = _get or httpx.get
    sleep = _sleep or time.sleep
    url = f"{BRIGHTDATA_API_BASE}/datasets/v3/snapshot/{snapshot_id}"
    for _ in range(_POLL_MAX_ATTEMPTS):
        try:
            resp = get(
                url,
                headers={"Authorization": f"Bearer {key}"},
                timeout=30.0,
            )
        except httpx.HTTPError:
            return None
        if resp.status_code == 202:
            sleep(_POLL_INTERVAL_S)
            continue
        if resp.status_code != 200:
            return None
        try:
            payload = resp.json()
        except ValueError:
            return None
        records = _records_from(payload)
        if records:
            return records[0]
        if isinstance(payload, dict):
            status = str(payload.get("status") or "").lower()
            if status in ("running", "pending", "in_progress", "processing"):
                sleep(_POLL_INTERVAL_S)
                continue
        return None
    return None


def fetch_profile(url: str, _post=None, _get=None, _sleep=None) -> dict | None:
    """Fetch one public LinkedIn personal profile by URL through
    Bright Data (read-only, no login). Returns the extracted
    {name, position, city, url} dict, or None on any failure: no
    key, non-/in/ URL, 400/401/quota, timeout, empty result.
    Never raises. `_post`/`_get`/`_sleep` are test hooks (same
    shape as httpx.post/get and time.sleep)."""
    url = (url or "").strip()
    if not url:
        return None
    from urllib.parse import urlparse

    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if "linkedin.com" not in (parsed.hostname or "").lower():
        return None
    if not parsed.path.startswith("/in/"):
        return None
    key = _resolve_key()
    if not key:
        return None
    post = _post or httpx.post
    try:
        resp = post(
            f"{BRIGHTDATA_API_BASE}/datasets/v3/scrape",
            params={
                "dataset_id": LINKEDIN_PROFILE_DATASET_ID,
                "format": "json",
            },
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            json=[{"url": url}],
            timeout=60.0,
        )
    except httpx.HTTPError:
        return None
    if resp.status_code == 202:
        # Accepted but not finished inline: poll the snapshot.
        try:
            payload = resp.json()
        except ValueError:
            return None
        snapshot_id = (
            payload.get("snapshot_id") if isinstance(payload, dict) else None
        )
        if not snapshot_id:
            return None
        record = _poll_snapshot(str(snapshot_id), key, _get=_get, _sleep=_sleep)
        return _extract_profile(record, url) if record else None
    if resp.status_code != 200:
        return None
    try:
        payload = resp.json()
    except ValueError:
        return None
    records = _records_from(payload)
    if records:
        return _extract_profile(records[0], url)
    if isinstance(payload, dict) and payload.get("snapshot_id"):
        record = _poll_snapshot(
            str(payload["snapshot_id"]), key, _get=_get, _sleep=_sleep
        )
        return _extract_profile(record, url) if record else None
    return None
