"""DeepSeek client (paid, OpenAI-compatible) — optional engine for
candidate deep research.

Agnes stays the built-in default (free). DeepSeek exists so the user
can run precision tests later: the same candidate can be researched
once per engine and the two verdicts compared on the review page.

The API key is read from the workbench settings store first
(`deepseek_api_key`, filled in on the /settings/search-keys page),
with the deployment .env (DEEPSEEK_API_KEY) as fallback. It is never
stored in the repo, never logged, and only ever sent in the
Authorization header. When the key is absent the engine is treated
as unconfigured and screening falls back to Agnes automatically.

`complete()` mirrors app/services/agnes.py::complete() exactly
(messages, max_tokens, temperature) -> text, so either engine can
be dropped into the same screening call.
"""

import httpx

from app.config import settings

DEEPSEEK_DEFAULT_BASE = "https://api.deepseek.com/v1"
DEEPSEEK_DEFAULT_MODEL = "deepseek-chat"


class DeepSeekError(Exception):
    """DeepSeek call failed. The message is user-facing (Chinese).

    ``status_code`` is the HTTP status (None for a network error,
    200 for an unparseable 200 body)."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _resolve_key() -> str:
    """DeepSeek API key: DB setting first, .env fallback.

    The DB read uses its own short-lived session so this works from
    the worker and from screening calls that carry no session. Any
    DB failure (missing table, unreachable DB in tests) falls back
    to the env key instead of raising.
    """
    db_key = ""
    try:
        from app.database import SessionLocal
        from app.services import app_settings

        session = SessionLocal()
        try:
            db_key = app_settings.get_setting(session, "deepseek_api_key")
        finally:
            session.close()
    except Exception:
        db_key = ""
    return (db_key or settings.deepseek_api_key or "").strip()


def is_configured() -> bool:
    """True when a DeepSeek API key is present (settings page or env)."""
    return bool(_resolve_key())


def complete(messages: list[dict], max_tokens: int = 800, temperature: float = 0.7) -> str:
    """Call the DeepSeek chat-completions endpoint once.

    ``messages`` is an OpenAI-style list of {role, content}. Raises
    DeepSeekError with a user-friendly message on any failure. The
    API key is only ever sent in the Authorization header, never
    logged and never included in an error message.
    """
    key = _resolve_key()
    if not key:
        raise DeepSeekError("未配置 DeepSeek API Key：请在设置页填 DeepSeek Key，或在服务器 .env 里设置 DEEPSEEK_API_KEY。")
    base = (settings.deepseek_api_base or DEEPSEEK_DEFAULT_BASE).rstrip("/")
    model = settings.deepseek_model or DEEPSEEK_DEFAULT_MODEL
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
        raise DeepSeekError(
            f"DeepSeek 请求失败（网络错误：{e.__class__.__name__}），请稍后重试。"
        ) from e
    if resp.status_code != 200:
        try:
            detail = (resp.json().get("error") or {}).get("message") or ""
        except ValueError:
            detail = ""
        suffix = f"：{detail[:200]}" if detail else "，请稍后重试。"
        raise DeepSeekError(
            f"DeepSeek 返回错误（HTTP {resp.status_code}）{suffix}",
            status_code=resp.status_code,
        )
    try:
        data = resp.json()
        text = (data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError, ValueError):
        raise DeepSeekError("DeepSeek 返回了无法解析的结果，请稍后重试。", status_code=200)
    if not text:
        raise DeepSeekError("DeepSeek 返回了空内容，请稍后重试。", status_code=200)
    return text
