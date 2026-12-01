"""Agnes AI client (free, OpenAI-compatible).

Agnes.ai offers a free OpenAI-compatible API; the CRM reuses the
existing Twenty-CRM Agnes key, which lives ONLY in the deployment
.env (AGNES_API_KEY) and is never stored in the repo. When the key is
absent every AI button degrades gracefully (disabled with a hint) and
the API endpoints answer 503 — nothing here ever crashes a page.

Design: the HTTP layer is one function, ``complete()``. The draft
prompt builders (mail reply, product description, WhatsApp reply /
template wording) live in app/services/ai_chain.py — they run
through the AI chain, not Agnes directly, so a rate-limited Agnes
no longer kills drafting. Tests mock ``complete()`` (endpoint
level) or ``httpx.post`` (service level) — the live Agnes API is
never called from tests.

Every AgnesError carries a ``status_code`` attribute (the HTTP
status, None for a network error, 200 for an unparseable 200 body)
so the AI chain can tell a rate limit (429) or server error (5xx)
— worth trying the next provider — from a bad key (401) or bad
request (400), which must surface immediately instead of silently
burning the next provider.
"""

import httpx

from app.config import settings

AGNES_DEFAULT_BASE = "https://apihub.agnes-ai.com/v1"
AGNES_DEFAULT_MODEL = "agnes-3.0-flash"


class AgnesError(Exception):
    """Agnes call failed. The message is user-facing (Chinese).

    ``status_code`` is the HTTP status (None for a network error,
    200 for an unparseable 200 body)."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def is_configured() -> bool:
    """True when an Agnes API key is present in the environment."""
    return bool((settings.agnes_api_key or "").strip())


def complete(messages: list[dict], max_tokens: int = 800, temperature: float = 0.7) -> str:
    """Call the Agnes chat-completions endpoint once.

    ``messages`` is an OpenAI-style list of {role, content}. Raises
    AgnesError with a user-friendly message on any failure. The API
    key is only ever sent in the Authorization header, never logged
    and never included in an error message.
    """
    key = (settings.agnes_api_key or "").strip()
    if not key:
        raise AgnesError("未配置 Agnes API Key：请在服务器 .env 里设置 AGNES_API_KEY 后重启。")
    base = (settings.agnes_api_base or AGNES_DEFAULT_BASE).rstrip("/")
    model = settings.agnes_model or AGNES_DEFAULT_MODEL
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
        raise AgnesError(
            f"Agnes 请求失败（网络错误：{e.__class__.__name__}），请稍后重试。"
        ) from e
    if resp.status_code != 200:
        try:
            detail = (resp.json().get("error") or {}).get("message") or ""
        except ValueError:
            detail = ""
        suffix = f"：{detail[:200]}" if detail else "，请稍后重试。"
        raise AgnesError(
            f"Agnes 返回错误（HTTP {resp.status_code}）{suffix}",
            status_code=resp.status_code,
        )
    try:
        data = resp.json()
        text = (data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError, ValueError):
        raise AgnesError("Agnes 返回了无法解析的结果，请稍后重试。", status_code=200)
    if not text:
        raise AgnesError("Agnes 返回了空内容，请稍后重试。", status_code=200)
    return text
