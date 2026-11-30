"""DeepSeek client (paid, OpenAI-compatible) — optional engine for
candidate deep research.

Agnes stays the built-in default (free). DeepSeek exists so the user
can run precision tests later: the same candidate can be researched
once per engine and the two verdicts compared on the review page.

The API key lives only in the deployment .env (DEEPSEEK_API_KEY) and
is never stored in the repo, never logged, and only ever sent in the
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
    """DeepSeek call failed. The message is user-facing (Chinese)."""


def is_configured() -> bool:
    """True when a DeepSeek API key is present in the environment."""
    return bool((settings.deepseek_api_key or "").strip())


def complete(messages: list[dict], max_tokens: int = 800, temperature: float = 0.7) -> str:
    """Call the DeepSeek chat-completions endpoint once.

    ``messages`` is an OpenAI-style list of {role, content}. Raises
    DeepSeekError with a user-friendly message on any failure. The
    API key is only ever sent in the Authorization header, never
    logged and never included in an error message.
    """
    key = (settings.deepseek_api_key or "").strip()
    if not key:
        raise DeepSeekError("未配置 DeepSeek API Key：请在服务器 .env 里设置 DEEPSEEK_API_KEY 后重启。")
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
        raise DeepSeekError(f"DeepSeek 返回错误（HTTP {resp.status_code}）{suffix}")
    try:
        data = resp.json()
        text = (data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError, ValueError):
        raise DeepSeekError("DeepSeek 返回了无法解析的结果，请稍后重试。")
    if not text:
        raise DeepSeekError("DeepSeek 返回了空内容，请稍后重试。")
    return text
