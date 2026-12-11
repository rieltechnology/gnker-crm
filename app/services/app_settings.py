"""App settings — a small key/value store for values the admin edits
in the workbench (search-source API keys today, other settings later).

Keys are stored in plain text (the same values that used to live
only in the deployment .env): the database is only reachable from
the server itself, and the settings page is admin-only. Even so, a
stored value is never logged and never rendered in full — the
settings page shows only a mask (see mask_key).
"""

from datetime import datetime

from sqlalchemy.orm import Session

from app.models import AppSetting

# The only keys the workbench manages today. Anything else must be
# added here deliberately — arbitrary keys are not writable from the
# settings page.
SEARCH_SETTING_KEYS = (
    "serper_api_key",
    "serper_api_key_2",
    "tavily_api_key",
    "brave_api_key",
)

# AI-engine keys, managed on the same settings page but kept apart
# from the search keys: DeepSeek is a screening engine, not a
# search source. deepseek_api_key is read by app/services/deepseek.py
# (DB setting first, .env DEEPSEEK_API_KEY as fallback).
AI_SETTING_KEYS = (
    "deepseek_api_key",
)

# Custom AI (generic OpenAI-compatible entry), also managed on
# /settings/search-keys: key + base URL + model. The key is a
# secret (masked like the others); base URL and model are plain
# text with built-in defaults (OpenAI). Read by
# app/services/custom_ai.py (DB setting first, env fallback).
CUSTOM_AI_SETTING_KEYS = (
    "custom_ai_api_key",
    "custom_ai_base_url",
    "custom_ai_model",
)

# Custom AI slots 2-5 — four more generic OpenAI-compatible
# entries for the AI chain, same shape as slot 1 (key + base URL +
# model each). Read by app/services/custom_ai.py with slot=2..5
# (DB setting first, CUSTOM_AI_{N}_* env fallback).
CUSTOM_AI_EXTRA_SETTING_KEYS = (
    "custom_ai_2_api_key",
    "custom_ai_2_base_url",
    "custom_ai_2_model",
    "custom_ai_3_api_key",
    "custom_ai_3_base_url",
    "custom_ai_3_model",
    "custom_ai_4_api_key",
    "custom_ai_4_base_url",
    "custom_ai_4_model",
    "custom_ai_5_api_key",
    "custom_ai_5_base_url",
    "custom_ai_5_model",
)

# Enrichment keys, managed on the same settings page: Hunter is
# the email-finding + verification provider for the customs
# enrichment pipeline (free 50 credits/month). hunter_api_key is
# read by app/services/hunter.py (DB setting first, .env
# HUNTER_API_KEY as fallback). brightdata_api_key is the read-only
# LinkedIn profile check (free 5,000 records/month, no card), read
# by app/services/brightdata.py (DB setting first, .env
# BRIGHTDATA_API_KEY as fallback).
ENRICHMENT_SETTING_KEYS = (
    "hunter_api_key",
    "brightdata_api_key",
)

# Acquisition settings, managed on /settings/acquisition. These are
# plain values (no secrets — the sender mailbox is visible), so the
# page shows the effective value and an empty input clears the
# override (falling back to the env default or the shipped default).
ACQUISITION_SETTING_KEYS = (
    "acquisition_from_email",
    "candidate_mining_enabled",
    "candidate_mining_interval_hours",
    "candidate_mining_queries_per_run",
    "candidate_mining_queries",
    "candidate_ai_screening_enabled",
    "candidate_ai_engine",
    "candidate_ai_max_per_run",
    "candidate_enrichment_max_per_run",
)

# WordPress connection for the product-assets sync (Phase 2),
# managed on /settings/wordpress (admin only). Site URL and username
# are plain values; the Application Password is stored Fernet-
# encrypted (app/services/crypto.py, same mechanism as mail-account
# credentials) under wp_app_password, shown masked, and an empty
# submit keeps the stored value. Read by app/services/wp_sync.py.
WP_SETTING_KEYS = (
    "wp_site_url",
    "wp_username",
    "wp_app_password",
)

SEARCH_KEY_LABELS = {
    "serper_api_key": "Serper 主 key",
    "serper_api_key_2": "Serper 备用 key",
    "tavily_api_key": "Tavily key",
    "brave_api_key": "Brave key",
}


def get_setting(db: Session | None, key: str) -> str:
    """Stored value for `key`, or "" when unset. Never raises: a
    missing table (e.g. a worker running before the migration) or
    any other read failure falls back to "" so mining keeps using
    the env keys. The session is rolled back after a failed read so
    the caller can keep using it."""
    if db is None:
        return ""
    try:
        row = db.get(AppSetting, key)
    except Exception:
        db.rollback()
        return ""
    if row is None:
        return ""
    return row.value or ""


def set_setting(db: Session, key: str, value: str) -> AppSetting:
    """Store `value` under `key` (insert or update) and commit."""
    value = (value or "").strip()
    row = db.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key, value=value)
        db.add(row)
    else:
        row.value = value
        row.updated_at = datetime.utcnow()
    db.commit()
    return row


def delete_setting(db: Session, key: str) -> bool:
    """Remove the stored override for `key` (falls back to the env
    or shipped default). True when a row was deleted."""
    row = db.get(AppSetting, key)
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True


def has_setting(db: Session | None, key: str) -> bool:
    """True when a non-empty value is stored for `key` (i.e. the
    page overrides the env/shipped default for this key)."""
    return bool(get_setting(db, key).strip())


def get_bool_setting(db: Session | None, key: str, default: bool) -> bool:
    """Boolean setting: a stored "true"/"false" (also 1/0, yes/no,
    on/off) wins over the env default; an unset or unparseable
    value falls back to `default`. Never raises."""
    raw = get_setting(db, key).strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def get_int_setting(
    db: Session | None, key: str, default: int,
    min_value: int | None = None, max_value: int | None = None,
) -> int:
    """Integer setting: a stored integer wins over the env default;
    an unset or unparseable value falls back to `default`. The
    result is clamped to [min_value, max_value] when given. Never
    raises."""
    raw = get_setting(db, key).strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if min_value is not None:
        value = max(min_value, value)
    if max_value is not None:
        value = min(max_value, value)
    return value


def get_json_setting(db: Session | None, key: str):
    """Parsed JSON for `key`, or None when unset or unparseable.
    Never raises."""
    raw = get_setting(db, key).strip()
    if not raw:
        return None
    try:
        import json

        return json.loads(raw)
    except (ValueError, TypeError):
        return None


def mask_key(value: str) -> str:
    """Masked display for a stored key: eight dots + last 4 chars.
    Empty stays empty (the page renders 未设置); short values show
    only dots, never the value itself."""
    value = (value or "").strip()
    if not value:
        return ""
    if len(value) <= 4:
        return "••••••••"
    return "••••••••" + value[-4:]
