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
