"""Custom AI client (generic OpenAI-compatible) — a third engine for
candidate deep research.

Agnes stays the built-in default (free) and DeepSeek is the paid
option. This entry exists so the user can point screening at any
other OpenAI-compatible provider later without a code change: the
admin fills in key + base URL + model on /settings/search-keys
("自定义 AI（OpenAI 兼容）" card). Defaults point at OpenAI
(https://api.openai.com/v1, gpt-4o-mini); the base URL and model can
be pointed at any OpenAI-compatible endpoint instead.

Values resolve DB-first (workbench setting) with the deployment
.env (CUSTOM_AI_API_KEY / CUSTOM_AI_BASE_URL / CUSTOM_AI_MODEL) as
fallback. The key is never stored in the repo, never logged, and
only ever sent in the Authorization header. When the key is absent
the engine is treated as unconfigured and screening falls back to
Agnes automatically.

`complete()` mirrors app/services/deepseek.py::complete() exactly
(messages, max_tokens, temperature) -> text, so any engine can be
dropped into the same screening call.
"""

import httpx

from app.config import settings

CUSTOM_AI_DEFAULT_BASE = "https://api.openai.com/v1"
CUSTOM_AI_DEFAULT_MODEL = "gpt-4o-mini"


class CustomAIError(Exception):
    """Custom AI call failed. The message is user-facing (Chinese)."""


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


def resolve_key(db=None) -> str:
    """Effective Custom AI API key (DB setting, else env)."""
    return _resolve_with_db(db, "custom_ai_api_key") or (
        settings.custom_ai_api_key or ""
    ).strip()


def resolve_base_url(db=None) -> str:
    """Effective Custom AI base URL (DB setting, else env, else the
    OpenAI default). Always ends without a trailing slash."""
    value = _resolve_with_db(db, "custom_ai_base_url") or (
        settings.custom_ai_base_url or ""
    ).strip()
    return (value or CUSTOM_AI_DEFAULT_BASE).rstrip("/")


def resolve_model(db=None) -> str:
    """Effective Custom AI model name (DB setting, else env, else
    the OpenAI default)."""
    value = _resolve_with_db(db, "custom_ai_model") or (
        settings.custom_ai_model or ""
    ).strip()
    return value or CUSTOM_AI_DEFAULT_MODEL


def is_configured(db=None) -> bool:
    """True when a Custom AI API key is present (settings page or
    env). The base URL and model always have defaults, so only the
    key decides."""
    return bool(resolve_key(db))


def complete(messages: list[dict], max_tokens: int = 800, temperature: float = 0.7) -> str:
    """Call the configured OpenAI-compatible chat-completions
    endpoint once.

    ``messages`` is an OpenAI-style list of {role, content}. Raises
    CustomAIError with a user-friendly message on any failure. The
    API key is only ever sent in the Authorization header, never
    logged and never included in an error message.
    """
    key = resolve_key()
    if not key:
        raise CustomAIError(
            "未配置自定义 AI Key：请在设置页填自定义 AI 的 Key，"
            "或在服务器 .env 里设置 CUSTOM_AI_API_KEY。"
        )
    base = resolve_base_url()
    model = resolve_model()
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
            f"自定义 AI 请求失败（网络错误：{e.__class__.__name__}），请稍后重试。"
        ) from e
    if resp.status_code != 200:
        try:
            detail = (resp.json().get("error") or {}).get("message") or ""
        except ValueError:
            detail = ""
        suffix = f"：{detail[:200]}" if detail else "，请稍后重试。"
        raise CustomAIError(f"自定义 AI 返回错误（HTTP {resp.status_code}）{suffix}")
    try:
        data = resp.json()
        text = (data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError, ValueError):
        raise CustomAIError("自定义 AI 返回了无法解析的结果，请稍后重试。")
    if not text:
        raise CustomAIError("自定义 AI 返回了空内容，请稍后重试。")
    return text
