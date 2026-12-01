"""Custom AI client (generic OpenAI-compatible) — a third engine for
candidate deep research.

Agnes stays the built-in default (free) and DeepSeek is the paid
option. This entry exists so the user can point screening at any
other OpenAI-compatible provider later without a code change: the
admin fills in key + base URL + model on /settings/search-keys
("自定义 AI（OpenAI 兼容）" card). Defaults point at OpenAI
(https://api.openai.com/v1, gpt-4o-mini); the base URL and model can
be pointed at any OpenAI-compatible endpoint instead.

There are five identical slots (slot 1 is the original entry,
slots 2-5 were added for the AI chain): every function here takes
``slot`` (1-5, default 1). Slot 1 keeps the original setting keys
and env vars; slot N uses ``custom_ai_{N}_api_key`` /
``custom_ai_{N}_base_url`` / ``custom_ai_{N}_model`` and env vars
``CUSTOM_AI_{N}_API_KEY`` / ``CUSTOM_AI_{N}_BASE_URL`` /
``CUSTOM_AI_{N}_MODEL``. A slot with no key is unconfigured.

Values resolve DB-first (workbench setting) with the deployment
.env as fallback. The key is never stored in the repo, never logged,
and only ever sent in the Authorization header. When the key is absent
the engine is treated as unconfigured and screening falls back to
Agnes automatically.

``complete()`` mirrors app/services/deepseek.py::complete() exactly
(messages, max_tokens, temperature) -> text, so any engine can be
dropped into the same screening call. Every CustomAIError carries a
``status_code`` attribute (the HTTP status, None for a network
error, 200 for an unparseable 200 body) so the AI chain can tell a
rate limit (429) or server error (5xx) — worth trying the next
provider — from a bad key (401) or bad request (400), which must
surface immediately instead of silently burning the next provider.
"""

import httpx

from app.config import settings

CUSTOM_AI_DEFAULT_BASE = "https://api.openai.com/v1"
CUSTOM_AI_DEFAULT_MODEL = "gpt-4o-mini"

CUSTOM_AI_SLOTS = (1, 2, 3, 4, 5)


class CustomAIError(Exception):
    """Custom AI call failed. The message is user-facing (Chinese).

    ``status_code`` is the HTTP status (None for a network error,
    200 for an unparseable 200 body)."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def slot_label(slot: int) -> str:
    """Display name for a slot: slot 1 is the original "自定义 AI"."""
    return "自定义 AI" if slot == 1 else f"自定义 AI {slot}"


def slot_keys(slot: int) -> tuple[str, str, str]:
    """(key, base_url, model) setting names for a slot."""
    if slot == 1:
        return ("custom_ai_api_key", "custom_ai_base_url", "custom_ai_model")
    return (
        f"custom_ai_{slot}_api_key",
        f"custom_ai_{slot}_base_url",
        f"custom_ai_{slot}_model",
    )


def slot_env(slot: int) -> tuple[str, str, str]:
    """(key, base_url, model) env values for a slot."""
    if slot == 1:
        return (
            settings.custom_ai_api_key or "",
            settings.custom_ai_base_url or "",
            settings.custom_ai_model or "",
        )
    return (
        getattr(settings, f"custom_ai_{slot}_api_key", "") or "",
        getattr(settings, f"custom_ai_{slot}_base_url", "") or "",
        getattr(settings, f"custom_ai_{slot}_model", "") or "",
    )


def _resolve_with_db(db, key: str) -> str:
    """One custom-AI value: DB setting first, env fallback.

    With `db` given the caller's session is used; without one a
    short-lived session is opened (like deepseek._resolve_key) so
    this works from the worker and from screening calls that carry
    no session. Any DB failure falls back to env instead of
    raising. The returned value is stripped, never logged.
    """
    db_value = ""
    try:
        from app.services import app_settings

        if db is None:
            from app.database import SessionLocal

            session = SessionLocal()
            try:
                db_value = app_settings.get_setting(session, key)
            finally:
                session.close()
        else:
            db_value = app_settings.get_setting(db, key)
    except Exception:
        db_value = ""
    return (db_value or "").strip()


def resolve_key(db=None, slot: int = 1) -> str:
    """Effective Custom AI API key for a slot (DB setting, else env)."""
    key_setting, _, _ = slot_keys(slot)
    env_key, _, _ = slot_env(slot)
    return _resolve_with_db(db, key_setting) or env_key.strip()


def resolve_base_url(db=None, slot: int = 1) -> str:
    """Effective Custom AI base URL for a slot (DB setting, else env,
    else the OpenAI default). Always ends without a trailing slash."""
    _, base_setting, _ = slot_keys(slot)
    _, env_base, _ = slot_env(slot)
    value = _resolve_with_db(db, base_setting) or env_base.strip()
    return (value or CUSTOM_AI_DEFAULT_BASE).rstrip("/")


def resolve_model(db=None, slot: int = 1) -> str:
    """Effective Custom AI model name for a slot (DB setting, else
    env, else the OpenAI default)."""
    _, _, model_setting = slot_keys(slot)
    _, _, env_model = slot_env(slot)
    value = _resolve_with_db(db, model_setting) or env_model.strip()
    return value or CUSTOM_AI_DEFAULT_MODEL


def is_configured(db=None, slot: int = 1) -> bool:
    """True when a Custom AI API key is present for a slot (settings
    page or env). The base URL and model always have defaults, so
    only the key decides."""
    return bool(resolve_key(db, slot=slot))


def complete(messages: list[dict], max_tokens: int = 800, temperature: float = 0.7,
             db=None, slot: int = 1) -> str:
    """Call the configured OpenAI-compatible chat-completions
    endpoint once, for one slot.

    ``messages`` is an OpenAI-style list of {role, content}. Raises
    CustomAIError with a user-friendly message on any failure. The
    API key is only ever sent in the Authorization header, never
    logged and never included in an error message. The raised error
    carries ``status_code`` (see the class docstring) so the AI
    chain can decide whether to try the next provider.
    """
    label = slot_label(slot)
    key = resolve_key(db, slot=slot)
    if not key:
        env_name = "CUSTOM_AI_API_KEY" if slot == 1 else f"CUSTOM_AI_{slot}_API_KEY"
        raise CustomAIError(
            f"未配置{label} Key：请在设置页填{label}的 Key，"
            f"或在服务器 .env 里设置 {env_name}。"
        )
    base = resolve_base_url(db, slot=slot)
    model = resolve_model(db, slot=slot)
    try:
        resp = httpx.post(
            f"{base}/chat/completions",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": temperature,
            },
            timeout=60,
        )
    except httpx.HTTPError as e:
        raise CustomAIError(
            f"{label}请求失败（网络错误：{e.__class__.__name__}），请稍后重试。"
        ) from e
    if resp.status_code != 200:
        try:
            detail = (resp.json().get("error") or {}).get("message") or ""
        except ValueError:
            detail = ""
        suffix = f"：{detail[:200]}" if detail else "，请稍后重试。"
        raise CustomAIError(
            f"{label}返回错误（HTTP {resp.status_code}）{suffix}",
            status_code=resp.status_code,
        )
    try:
        data = resp.json()
        text = (data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError, ValueError):
        raise CustomAIError(
            f"{label}返回了无法解析的结果，请稍后重试。", status_code=200
        )
    if not text:
        raise CustomAIError(f"{label}返回了空内容，请稍后重试。", status_code=200)
    return text
