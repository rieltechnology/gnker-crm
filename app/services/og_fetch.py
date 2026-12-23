"""Best-effort Open Graph / title extraction from a product page.

Used when the user pastes a marketplace link into a sourcing item: the
server tries to pull the page title and main image so the form can be
prefilled. This is intentionally light — one GET with a short timeout and a
read cap, following at most a few redirects. Many marketplaces block bots or
render with JavaScript, so a failure is normal: the caller falls back to the
user filling the title and image links by hand. Nothing here tries to work
around bot protection.
"""

from html.parser import HTMLParser
from urllib.parse import urljoin

import httpx

from app.services.security_guards import validate_public_http_url

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)
MAX_BYTES = 512 * 1024
TIMEOUT = 8.0


class _OgParser(HTMLParser):
    """Collect og:title / og:image / og:description and <title>."""

    def __init__(self) -> None:
        super().__init__()
        self.og: dict = {}
        self._title_parts: list = []
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
            return
        if tag == "meta":
            data = dict(attrs)
            prop = data.get("property", "") or data.get("name", "")
            content = (data.get("content") or "").strip()
            if prop in ("og:title", "og:image", "og:description") and content:
                self.og.setdefault(prop, content)

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self._title_parts.append(data.strip())


def parse_og_html(html: str) -> dict:
    """Pure function: extract title/image/description from page HTML."""
    parser = _OgParser()
    try:
        parser.feed(html[:MAX_BYTES])
    except Exception:
        return {}
    title = parser.og.get("og:title") or " ".join(parser._title_parts).strip()
    return {
        "title": title,
        "image": parser.og.get("og:image", ""),
        "description": parser.og.get("og:description", ""),
    }


def fetch_og(url: str) -> dict:
    """GET the URL and return {"title", "image", "description"}.

    Returns an empty dict on any failure (network error, timeout, non-HTML,
    blocked page). The caller treats that as "could not prefill".
    """
    # SSRF guard: only public http/https targets, and every redirect
    # hop is re-validated before it is followed (a public page must
    # not be able to bounce us onto a private/loopback address).
    try:
        current = validate_public_http_url(url or "")
    except ValueError:
        return {}
    try:
        with httpx.Client(
            headers={"User-Agent": USER_AGENT},
            timeout=TIMEOUT,
            follow_redirects=False,
        ) as client:
            for _hop in range(4):
                with client.stream("GET", current) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location", "")
                        if not location:
                            return {}
                        current = validate_public_http_url(
                            urljoin(current, location)
                        )
                        continue
                    if resp.status_code >= 400:
                        return {}
                    content_type = resp.headers.get("content-type", "")
                    if "text/html" not in content_type and "text/" not in content_type:
                        return {}
                    chunks = []
                    size = 0
                    for chunk in resp.iter_bytes(8192):
                        size += len(chunk)
                        chunks.append(chunk)
                        if size >= MAX_BYTES:
                            break
                    html = b"".join(chunks).decode("utf-8", errors="ignore")
                    return parse_og_html(html)
            return {}
    except Exception:
        return {}
