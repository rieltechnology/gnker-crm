"""Page fetching layer for candidate deep research (phase 2).

Two layers, deliberately separated:

- Static fetch (httpx): fast, no browser, the default. Reads raw
  HTML and extracts visible text.
- Browser provider slot: a callable plugged in later that renders
  a page (e.g. the user's own browser, once we know what it is) and
  returns its HTML. Until a provider is registered the slot is
  empty and every fetch is static-only.

Strategy: fetch statically first; when the visible text is very
short (under SHORT_TEXT_CHARS — very likely a JS-rendered site),
try the browser once. When the browser is disabled, or the browser
fetch fails, the static result is used as-is and the miss is
logged — fetching never raises into the mining run.

The built-in browser provider is Playwright + Chromium (the user
decided 2026-11-30: ego lite has no Linux build and cannot run on
the server; the effect is the same — a real browser rendering).
One BrowserSession is shared by a research batch: launch once,
render many pages, close after.
"""

import re
from html.parser import HTMLParser

import httpx

from app.config import settings

FETCH_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
FETCH_TIMEOUT = 10.0
BROWSER_TIMEOUT = 15.0
# Visible text shorter than this is treated as "probably JS-rendered".
SHORT_TEXT_CHARS = 500
MAX_CHARS_PER_PAGE = 3000
MAX_RESPONSE_BYTES = 1_000_000


class FetchError(Exception):
    """One page fetch could not be done."""


# ---------------------------------------------------------------------
# Browser provider slot (pluggable) + built-in Playwright provider
# ---------------------------------------------------------------------

# A provider is a callable (url, timeout) -> visible page text.
# Registered once at startup (or in tests) via
# register_browser_provider(); when no provider is registered, the
# built-in Playwright provider (below) is used instead.
_BROWSER_PROVIDER = None


def register_browser_provider(fn) -> None:
    """Plug in a browser renderer. `fn` takes (url, timeout) and
    returns the rendered page's visible text."""
    global _BROWSER_PROVIDER
    _BROWSER_PROVIDER = fn


def clear_browser_provider() -> None:
    """Test helper / disconnect: empty the slot again."""
    global _BROWSER_PROVIDER
    _BROWSER_PROVIDER = None


class BrowserSession:
    """One headless Chromium instance (Playwright), shared by a
    research batch: launch once, render many pages, close after.

    The launch is lazy — creating the session costs nothing and the
    browser only starts on the first page that actually needs it
    (a site whose static text is too short). Any launch/navigation
    failure raises FetchError; the caller falls back to the static
    result, so a broken browser can never interrupt mining or mail
    sync. Use as a context manager; close() is safe to call twice.
    """

    def __init__(self, timeout: float = BROWSER_TIMEOUT):
        self.timeout = timeout
        self._playwright = None
        self._browser = None
        self._page = None
        self._failed = False

    def __enter__(self):
        return self

    def _launch(self):
        if not settings.candidate_browser_enabled:
            raise FetchError("浏览器抓取已关闭（CANDIDATE_BROWSER_ENABLED=false）")
        try:
            from playwright.sync_api import sync_playwright

            self._playwright = sync_playwright().start()
            self._browser = self._playwright.chromium.launch(
                headless=True, args=["--no-sandbox"]
            )
            self._page = self._browser.new_page()
        except Exception as e:
            self._failed = True
            self.close()
            raise FetchError(f"浏览器启动失败：{e}") from e

    def fetch_text(self, url: str) -> str:
        """Visible text of one rendered page. Launches the browser on
        first use. Raises FetchError on any failure."""
        if self._failed:
            raise FetchError("浏览器启动失败（已记录），不再重试")
        if self._page is None:
            self._launch()
        try:
            self._page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=int(self.timeout * 1000),
            )
            # Let client-side JS finish rendering before reading text.
            self._page.wait_for_timeout(2000)
            return self._page.inner_text("body") or ""
        except Exception as e:
            raise FetchError(f"浏览器抓取失败 {url}：{e}") from e

    def close(self):
        for obj, method in (
            (self._page, "close"),
            (self._browser, "close"),
            (self._playwright, "stop"),
        ):
            if obj is not None:
                try:
                    getattr(obj, method)()
                except Exception:
                    pass
        self._page = None
        self._browser = None
        self._playwright = None

    def __exit__(self, *exc):
        self.close()
        return False


def fetch_with_browser(
    url: str, timeout: float = BROWSER_TIMEOUT, session=None
) -> str:
    """Render one page in headless Chromium (Playwright) and return
    its visible text. Pass a BrowserSession to reuse its instance
    across pages; without one a throwaway session is created.
    Raises FetchError when the browser is disabled or fails."""
    if session is not None:
        return session.fetch_text(url)
    with BrowserSession(timeout=timeout) as s:
        return s.fetch_text(url)


def fetch_text_browser(
    url: str, timeout: float = BROWSER_TIMEOUT, browser=None
) -> str:
    """Visible text of one page through a browser renderer.

    A registered provider (see register_browser_provider) wins;
    otherwise the built-in Playwright provider is used (optionally
    reusing the given BrowserSession). Raises FetchError when the
    browser is disabled, no renderer is available, or the render
    fails — the caller falls back to the static result.
    """
    if not settings.candidate_browser_enabled:
        raise FetchError("浏览器抓取已关闭（CANDIDATE_BROWSER_ENABLED=false）")
    if _BROWSER_PROVIDER is not None:
        try:
            text = _BROWSER_PROVIDER(url, timeout)
        except Exception as e:
            raise FetchError(f"浏览器抓取失败 {url}：{e}") from e
        if not text or not str(text).strip():
            raise FetchError(f"浏览器抓取失败 {url}：空页面")
        return str(text)
    if browser is None:
        raise FetchError("未提供浏览器会话，无法做浏览器抓取")
    return fetch_with_browser(url, timeout=timeout, session=browser)


# ---------------------------------------------------------------------
# Static fetch (httpx) + text extraction
# ---------------------------------------------------------------------

class _TextExtractor(HTMLParser):
    """Collect visible text, skipping script/style/noscript blocks."""

    SKIP_TAGS = {"script", "style", "noscript"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP_TAGS:
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in self.SKIP_TAGS and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if self._skip:
            return
        text = data.strip()
        if text:
            self._chunks.append(text)

    def text(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self._chunks)).strip()


def html_to_text(html: str, limit: int = MAX_CHARS_PER_PAGE) -> str:
    """Visible text of an HTML document, whitespace-collapsed."""
    extractor = _TextExtractor()
    try:
        extractor.feed(html or "")
    except Exception:
        return ""
    return extractor.text()[:limit]


def normalize_url(url: str) -> str:
    """Prepend https:// when a stored website is a bare domain
    (research imports store domains without a scheme; httpx
    refuses scheme-less URLs, which silently failed every
    screening fetch for those candidates)."""
    u = (url or "").strip()
    if u and not u.lower().startswith(("http://", "https://")):
        return "https://" + u
    return u


def fetch_html(url: str, timeout: float = FETCH_TIMEOUT) -> str:
    """Raw HTML of one page via httpx. Raises FetchError on any
    failure (network error, non-200, empty body)."""
    url = normalize_url(url)
    try:
        resp = httpx.get(
            url, headers={"User-Agent": FETCH_UA}, timeout=timeout,
            follow_redirects=True,
        )
    except httpx.HTTPError as e:
        raise FetchError(f"抓取失败 {url}：{e.__class__.__name__}") from e
    if resp.status_code != 200:
        raise FetchError(f"抓取失败 {url}：HTTP {resp.status_code}")
    try:
        content = resp.content
    except Exception as e:
        raise FetchError(f"抓取失败 {url}：无法读取内容") from e
    if not content:
        raise FetchError(f"抓取失败 {url}：空页面")
    if len(content) > MAX_RESPONSE_BYTES:
        content = content[:MAX_RESPONSE_BYTES]
    return content.decode("utf-8", errors="replace")


def fetch_page_text(
    url: str, timeout: float = FETCH_TIMEOUT, browser=None
) -> str:
    """Visible text of one page (truncated to MAX_CHARS_PER_PAGE).

    Static fetch first. When the text is very short (likely a
    JS-rendered site), try the browser once and keep whichever text
    is longer; when the browser is disabled or fails, the static
    text is returned as-is. `browser` is a BrowserSession shared by
    the research batch (launch once, many pages).
    """
    url = normalize_url(url)
    text = html_to_text(fetch_html(url, timeout=timeout))
    if len(text) >= SHORT_TEXT_CHARS:
        return text
    try:
        browser_text = fetch_text_browser(
            url, timeout=BROWSER_TIMEOUT, browser=browser
        )
    except FetchError as e:
        print(f"[page_fetch] {e}，使用静态抓取结果", flush=True)
        return text
    return browser_text if len(browser_text) > len(text) else text


def fetch_homepage(
    url: str, timeout: float = FETCH_TIMEOUT, browser=None
) -> tuple[str, str]:
    """(html, text) of a homepage: static fetch first, browser once
    when the static text is very short. Raises FetchError when
    both fail or the page has no visible text. The returned html is
    always the static one (used for link extraction); the text is
    whichever is longer."""
    url = normalize_url(url)
    html = fetch_html(url, timeout=timeout)
    text = html_to_text(html)
    if len(text) >= SHORT_TEXT_CHARS:
        return html, text
    try:
        browser_text = fetch_text_browser(
            url, timeout=BROWSER_TIMEOUT, browser=browser
        )
    except FetchError as e:
        print(f"[page_fetch] {e}，使用静态抓取结果", flush=True)
        return html, text
    if len(browser_text) > len(text):
        return html, browser_text
    return html, text
