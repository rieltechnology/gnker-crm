"""Candidate AI deep research: multi-page crawl, Agnes/DeepSeek
verdicts, engine switching, rescreen endpoint, migration.

All buyer data here is fake (example.com / test companies) — the
real buyer lists are never written into code or tests. No real API
keys appear anywhere: "test-key" is used for both engines. No
Playwright is imported or needed: the browser provider slot is
tested with a plain fake callable.
"""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

import httpx

from app.config import settings
from app.models import AcquisitionCandidate, CandidateStatus
from app.services import agnes, candidate_ai, deepseek, page_fetch
from app.services.page_fetch import FetchError


# ---------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------

def _db():
    """A throwaway session on the test database (same pattern as
    test_candidate_mining.py: every session is tracked and closed by
    the autouse fixture below)."""
    from app.database import SessionLocal

    session = SessionLocal()
    _OPEN_SESSIONS.append(session)
    return session


_OPEN_SESSIONS: list = []


@pytest.fixture(autouse=True)
def close_test_sessions():
    yield
    for session in _OPEN_SESSIONS:
        try:
            session.close()
        except Exception:
            pass
    _OPEN_SESSIONS.clear()


@pytest.fixture(autouse=True)
def clear_browser_slot():
    page_fetch.clear_browser_provider()
    yield
    page_fetch.clear_browser_provider()


def _candidate(db, **kw):
    data = {
        "company_name": "Test Candidate Ltd",
        "website": "https://candidate.example.com",
        "country": "Brazil",
        "city": "",
        "source_query": "wireless presentation remote distributor Brazil",
        "snippet": "Wholesale distributor of presentation remotes.",
        "score": 8,
        "status": CandidateStatus.PENDING,
        "discovered_at": datetime.utcnow(),
        "notes": "来源：https://candidate.example.com/products/r500s",
    }
    data.update(kw)
    candidate = AcquisitionCandidate(**data)
    db.add(candidate)
    db.commit()
    db.refresh(candidate)
    return candidate


def _long_text(prefix, words=25):
    """Fake page text comfortably over the 500-char short-text line,
    but short enough that five pages still fit the ~12000-char
    evidence budget (5 x ~700 chars)."""
    return prefix + " " + ("lorem ipsum dolor sit amet " * words)


# Fake site for crawl tests: homepage links to product/about/contact/
# random pages, plus an external link, a PDF and a mailto link.
HOME_HTML = """
<html><head><title>Test Distributor Ltd</title></head><body>
<nav>
<a href="/products">Products</a>
<a href="/about">About us</a>
<a href="/contact">Contact</a>
<a href="/random-page">Random</a>
<a href="https://external.example.org/">External</a>
<a href="/catalog.pdf">Catalog PDF</a>
<a href="mailto:sales@testco.example.com">Email us</a>
</nav>
<h1>Test Distributor Ltd</h1>
<p>{body}</p>
</body></html>
""".format(body=_long_text("We distribute Logitech presentation remotes to offices."))

PRODUCTS_HTML = """
<html><body><h1>Products</h1>
<p>Logitech R500s $99.00 In stock. Logitech Spotlight $129.00 In stock.</p>
<p>{body}</p>
</body></html>
""".format(body=_long_text("Our catalogue of wireless presentation remotes."))

ABOUT_HTML = "<html><body><h1>About</h1><p>{}</p></body></html>".format(
    _long_text("Family-owned distributor since 2010, serving corporate clients.")
)
CONTACT_HTML = "<html><body><h1>Contact</h1><p>{}</p></body></html>".format(
    _long_text("Email sales@testco.example.com for bulk orders.")
)
RANDOM_HTML = "<html><body><h1>Random</h1><p>{}</p></body></html>".format(
    _long_text("Some other page with no product information.")
)

SITE = {
    "https://testco.example.com": HOME_HTML,
    "https://testco.example.com/products": PRODUCTS_HTML,
    "https://testco.example.com/about": ABOUT_HTML,
    "https://testco.example.com/contact": CONTACT_HTML,
    "https://testco.example.com/random-page": RANDOM_HTML,
    "https://testco.example.com/products/r500s": PRODUCTS_HTML,
}


def _fake_get_factory(pages=None, fail_urls=()):
    """httpx.get replacement serving canned HTML per URL."""
    pages = SITE if pages is None else pages

    def fake_get(url, headers=None, timeout=None, follow_redirects=None):
        if url in fail_urls:
            raise httpx.ConnectError("connection refused", request=None)
        html = pages.get(url)
        if html is None:
            raise httpx.ConnectError("unknown test url: " + url, request=None)
        return SimpleNamespace(status_code=200, content=html.encode("utf-8"))

    return fake_get


AI_JSON = {
    "fit": "likely_distributor",
    "score": 88,
    "company_name": "Test Distributor Ltd",
    "country": "Brazil",
    "contact_email": "sales@testco.example.com",
    "products_found": [
        {"model": "Logitech R500s", "price": "$99.00", "stock": "In stock"}
    ],
    "b2b_signals": ["Bulk pricing", "Corporate accounts"],
    "evidence": [
        {
            "url": "https://testco.example.com/products",
            "quote": "We distribute Logitech presentation remotes.",
        }
    ],
    "risks": ["No prices on some pages"],
    "reason": "网站明确展示分销演示器并提供批量价。",
}


def _fake_agnes_complete(messages, max_tokens=800, temperature=0.7):
    return json.dumps(AI_JSON, ensure_ascii=False)


# ---------------------------------------------------------------------
# page_fetch: static fetch + browser provider slot
# ---------------------------------------------------------------------

def test_html_to_text_strips_script_and_style():
    html = (
        "<html><head><style>.x{color:red}</style></head><body>"
        "<script>var x = 1;</script><h1>Hello</h1>"
        "<p>  visible   text </p></body></html>"
    )
    text = page_fetch.html_to_text(html)
    assert text == "Hello visible text"
    assert "var x" not in text
    assert "color:red" not in text


def test_fetch_html_ok_and_errors(monkeypatch):
    monkeypatch.setattr(httpx, "get", _fake_get_factory())
    html = page_fetch.fetch_html("https://testco.example.com")
    assert "Test Distributor Ltd" in html

    def fake_404(url, headers=None, timeout=None, follow_redirects=None):
        return SimpleNamespace(status_code=404, content=b"")

    monkeypatch.setattr(httpx, "get", fake_404)
    with pytest.raises(FetchError, match="404"):
        page_fetch.fetch_html("https://testco.example.com")

    def boom(url, headers=None, timeout=None, follow_redirects=None):
        raise httpx.ConnectError("down", request=None)

    monkeypatch.setattr(httpx, "get", boom)
    with pytest.raises(FetchError):
        page_fetch.fetch_html("https://testco.example.com")


def test_fetch_page_text_short_triggers_browser_slot(monkeypatch):
    short_html = "<html><body><div id='app'></div><p>tiny</p></body></html>"
    rich_text = "Full catalogue " + _long_text(
        "Rendered product list with Logitech R500s."
    )
    monkeypatch.setattr(
        httpx, "get",
        lambda *a, **k: SimpleNamespace(status_code=200, content=short_html.encode()),
    )
    calls = []

    def fake_provider(url, timeout):
        calls.append(url)
        return rich_text

    page_fetch.register_browser_provider(fake_provider)
    text = page_fetch.fetch_page_text("https://testco.example.com")
    assert "Full catalogue" in text
    assert calls == ["https://testco.example.com"]


def test_fetch_page_text_no_provider_returns_static(monkeypatch):
    short_html = "<html><body><p>tiny static text</p></body></html>"
    monkeypatch.setattr(
        httpx, "get",
        lambda *a, **k: SimpleNamespace(status_code=200, content=short_html.encode()),
    )
    assert page_fetch.fetch_page_text("https://testco.example.com") == "tiny static text"


def test_fetch_page_text_browser_failure_falls_back(monkeypatch):
    short_html = "<html><body><p>tiny static text</p></body></html>"
    monkeypatch.setattr(
        httpx, "get",
        lambda *a, **k: SimpleNamespace(status_code=200, content=short_html.encode()),
    )

    def broken_provider(url, timeout):
        raise RuntimeError("browser crashed")

    page_fetch.register_browser_provider(broken_provider)
    assert page_fetch.fetch_page_text("https://testco.example.com") == "tiny static text"


def test_fetch_page_text_long_static_skips_browser(monkeypatch):
    monkeypatch.setattr(httpx, "get", _fake_get_factory())
    calls = []

    def fake_provider(url, timeout):
        calls.append(url)
        return "<html><body><p>should not be used</p></body></html>"

    page_fetch.register_browser_provider(fake_provider)
    text = page_fetch.fetch_page_text("https://testco.example.com")
    assert "Test Distributor Ltd" in text
    assert calls == []  # static text was long enough; no browser call


# ---------------------------------------------------------------------
# Link extraction + priority
# ---------------------------------------------------------------------

def test_extract_internal_links_filters():
    links = candidate_ai.extract_internal_links(
        HOME_HTML, "https://testco.example.com"
    )
    assert links == [
        "https://testco.example.com/products",
        "https://testco.example.com/about",
        "https://testco.example.com/contact",
        "https://testco.example.com/random-page",
    ]


def test_prioritize_links_product_first():
    links = [
        "https://testco.example.com/random-page",
        "https://testco.example.com/about",
        "https://testco.example.com/products",
        "https://testco.example.com/contact",
    ]
    assert candidate_ai.prioritize_links(links) == [
        "https://testco.example.com/products",
        "https://testco.example.com/about",
        "https://testco.example.com/contact",
        "https://testco.example.com/random-page",
    ]


# ---------------------------------------------------------------------
# Evidence gathering (multi-page crawl)
# ---------------------------------------------------------------------

def test_gather_evidence_multi_page(monkeypatch):
    monkeypatch.setattr(httpx, "get", _fake_get_factory())
    sleeps: list[float] = []
    evidence = candidate_ai.gather_evidence(
        "https://testco.example.com", sleep_fn=sleeps.append
    )
    assert evidence["homepage_ok"] is True
    assert evidence["pages_checked"] == 5  # homepage + 4 more
    urls = [p["url"] for p in evidence["pages"]]
    assert urls[0] == "https://testco.example.com"
    assert urls[1] == "https://testco.example.com/products"
    assert "https://testco.example.com/about" in urls
    assert "https://testco.example.com/contact" in urls
    assert "https://external.example.org/" not in urls
    assert not any(u.endswith(".pdf") for u in urls)
    assert sleeps == [2, 2, 2, 2]  # 2 s before each extra page
    assert "Logitech R500s" in evidence["pages"][1]["text"]


def test_gather_evidence_search_url_first(monkeypatch):
    monkeypatch.setattr(httpx, "get", _fake_get_factory())
    evidence = candidate_ai.gather_evidence(
        "https://testco.example.com",
        search_url="https://testco.example.com/products/r500s",
        sleep_fn=lambda s: None,
    )
    urls = [p["url"] for p in evidence["pages"]]
    assert urls[0] == "https://testco.example.com"
    assert urls[1] == "https://testco.example.com/products/r500s"
    assert evidence["pages_checked"] == 5


def test_gather_evidence_homepage_failure(monkeypatch):
    monkeypatch.setattr(
        httpx, "get", _fake_get_factory(fail_urls=("https://testco.example.com",))
    )
    evidence = candidate_ai.gather_evidence(
        "https://testco.example.com", sleep_fn=lambda s: None
    )
    assert evidence["homepage_ok"] is False
    assert evidence["pages_checked"] == 0
    assert evidence["pages"] == []


def test_gather_evidence_skips_failing_pages(monkeypatch):
    monkeypatch.setattr(
        httpx,
        "get",
        _fake_get_factory(fail_urls=("https://testco.example.com/about",)),
    )
    evidence = candidate_ai.gather_evidence(
        "https://testco.example.com", sleep_fn=lambda s: None
    )
    assert evidence["homepage_ok"] is True
    urls = [p["url"] for p in evidence["pages"]]
    assert "https://testco.example.com/about" not in urls
    assert "https://testco.example.com/products" in urls
    assert evidence["pages_checked"] == 4


def test_gather_evidence_caps_at_five_pages(monkeypatch):
    many_links = "".join(
        f'<a href="/page{i}">Page {i}</a>' for i in range(8)
    )
    home = "<html><body><h1>Home</h1><p>{}</p>{}</body></html>".format(
        _long_text("Home page."), many_links
    )
    pages = {"https://testco.example.com": home}
    for i in range(8):
        pages[f"https://testco.example.com/page{i}"] = (
            "<html><body><p>{}</p></body></html>".format(_long_text(f"Page {i}."))
        )
    monkeypatch.setattr(httpx, "get", _fake_get_factory(pages=pages))
    evidence = candidate_ai.gather_evidence(
        "https://testco.example.com", sleep_fn=lambda s: None
    )
    assert evidence["pages_checked"] == 5


# ---------------------------------------------------------------------
# Analysis JSON parsing
# ---------------------------------------------------------------------

def test_parse_analysis_ok():
    parsed = candidate_ai._parse_analysis(json.dumps(AI_JSON, ensure_ascii=False))
    assert parsed is not None
    assert parsed["fit"] == "likely_distributor"
    assert parsed["score"] == 88
    assert parsed["company_name"] == "Test Distributor Ltd"
    assert parsed["contact_email"] == "sales@testco.example.com"
    assert parsed["products_found"][0]["model"] == "Logitech R500s"
    assert parsed["b2b_signals"] == ["Bulk pricing", "Corporate accounts"]
    assert parsed["evidence"][0]["url"] == "https://testco.example.com/products"
    assert parsed["risks"] == ["No prices on some pages"]
    assert "批量价" in parsed["reason"]


def test_parse_analysis_fenced_and_wrapped():
    raw = "Here is the verdict:\n```json\n" + json.dumps(AI_JSON) + "\n```"
    parsed = candidate_ai._parse_analysis(raw)
    assert parsed is not None
    assert parsed["score"] == 88


def test_parse_analysis_rejects_bad_input():
    assert candidate_ai._parse_analysis("not json at all") is None
    assert candidate_ai._parse_analysis('{"fit": "maybe", "score": 50}') is None
    assert candidate_ai._parse_analysis(
        '{"fit": "likely_distributor", "score": "high"}'
    ) is None
    assert candidate_ai._parse_analysis('["a", "list"]') is None
    # Score is clamped, not rejected.
    parsed = candidate_ai._parse_analysis(
        '{"fit": "unclear", "score": 150}'
    )
    assert parsed is not None and parsed["score"] == 100


# ---------------------------------------------------------------------
# screen_candidate: engines
# ---------------------------------------------------------------------

def _enable_agnes(monkeypatch):
    monkeypatch.setattr(settings, "agnes_api_key", "test-key")
    monkeypatch.setattr(settings, "deepseek_api_key", "")


def test_screen_candidate_happy_path_agnes(monkeypatch):
    monkeypatch.setattr(httpx, "get", _fake_get_factory())
    monkeypatch.setattr(agnes, "complete", _fake_agnes_complete)
    _enable_agnes(monkeypatch)
    prompts = []

    def spy_complete(messages, max_tokens=800, temperature=0.7):
        prompts.append(messages)
        return _fake_agnes_complete(messages, max_tokens, temperature)

    monkeypatch.setattr(agnes, "complete", spy_complete)
    result = candidate_ai.screen_candidate(
        "https://testco.example.com",
        "Wholesale distributor of presentation remotes.",
        search_url="https://testco.example.com/products/r500s",
        sleep_fn=lambda s: None,
    )
    assert result["screened"] is True
    assert result["engine"] == "agnes"
    assert result["fit"] == "likely_distributor"
    assert result["score"] == 88
    assert result["company_name"] == "Test Distributor Ltd"
    assert result["contact_email"] == "sales@testco.example.com"
    assert result["products_found"][0]["model"] == "Logitech R500s"
    assert result["pages_checked"] == 5
    # The evidence pack reached the prompt (page URL + page text).
    user_text = prompts[0][1]["content"]
    assert "https://testco.example.com/products" in user_text
    assert "Logitech R500s" in user_text


def test_screen_candidate_deepseek_engine(monkeypatch):
    monkeypatch.setattr(httpx, "get", _fake_get_factory())
    monkeypatch.setattr(settings, "agnes_api_key", "test-key")
    monkeypatch.setattr(settings, "deepseek_api_key", "test-key")
    monkeypatch.setattr(settings, "deepseek_api_base", "https://api.deepseek.com/v1")
    monkeypatch.setattr(settings, "deepseek_model", "deepseek-chat")
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        import json as _json  # the `json` parameter shadows the module

        calls.append({"url": url, "headers": headers, "json": json})
        payload = {"choices": [{"message": {"content": _json.dumps(AI_JSON)}}]}
        return SimpleNamespace(status_code=200, json=lambda: payload)

    monkeypatch.setattr(httpx, "post", fake_post)
    result = candidate_ai.screen_candidate(
        "https://testco.example.com", sleep_fn=lambda s: None, engine="deepseek"
    )
    assert result["screened"] is True
    assert result["engine"] == "deepseek"
    assert result["score"] == 88
    assert len(calls) == 1
    assert calls[0]["url"] == "https://api.deepseek.com/v1/chat/completions"
    assert calls[0]["headers"]["Authorization"] == "Bearer test-key"
    assert calls[0]["json"]["model"] == "deepseek-chat"


def test_screen_candidate_deepseek_no_key_falls_back_to_agnes(monkeypatch):
    monkeypatch.setattr(httpx, "get", _fake_get_factory())
    monkeypatch.setattr(settings, "agnes_api_key", "test-key")
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    agnes_calls = []
    deepseek_calls = []

    def fake_agnes(messages, max_tokens=800, temperature=0.7):
        agnes_calls.append(messages)
        return json.dumps(AI_JSON)

    def fake_post(url, headers=None, json=None, timeout=None):
        deepseek_calls.append(url)
        raise AssertionError("DeepSeek must not be called without a key")

    monkeypatch.setattr(agnes, "complete", fake_agnes)
    monkeypatch.setattr(httpx, "post", fake_post)
    result = candidate_ai.screen_candidate(
        "https://testco.example.com", sleep_fn=lambda s: None, engine="deepseek"
    )
    assert result["screened"] is True
    assert result["engine"] == "agnes"
    assert len(agnes_calls) == 1
    assert deepseek_calls == []


def test_screen_candidate_fetch_failure(monkeypatch):
    monkeypatch.setattr(
        httpx, "get", _fake_get_factory(fail_urls=("https://testco.example.com",))
    )
    _enable_agnes(monkeypatch)
    result = candidate_ai.screen_candidate(
        "https://testco.example.com", sleep_fn=lambda s: None
    )
    assert result["screened"] is False
    assert "首页抓取失败" in result["error"]
    assert result["pages_checked"] == 0


def test_screen_candidate_agnes_failure(monkeypatch):
    monkeypatch.setattr(httpx, "get", _fake_get_factory())
    _enable_agnes(monkeypatch)

    def boom(messages, max_tokens=800, temperature=0.7):
        raise agnes.AgnesError("Agnes 返回错误（HTTP 500），请稍后重试。")

    monkeypatch.setattr(agnes, "complete", boom)
    result = candidate_ai.screen_candidate(
        "https://testco.example.com", sleep_fn=lambda s: None
    )
    assert result["screened"] is False
    assert "Agnes" in result["error"]
    assert result["pages_checked"] == 5  # pages were fetched; the AI call failed


def test_screen_candidate_bad_json(monkeypatch):
    monkeypatch.setattr(httpx, "get", _fake_get_factory())
    _enable_agnes(monkeypatch)
    monkeypatch.setattr(
        agnes, "complete",
        lambda messages, max_tokens=800, temperature=0.7: "not json at all",
    )
    result = candidate_ai.screen_candidate(
        "https://testco.example.com", sleep_fn=lambda s: None
    )
    assert result["screened"] is False
    assert "无法解析" in result["error"]


def test_screen_candidate_never_raises(monkeypatch):
    monkeypatch.setattr(
        candidate_ai, "gather_evidence",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    result = candidate_ai.screen_candidate("https://testco.example.com")
    assert result["screened"] is False


def test_deepseek_complete_errors(monkeypatch):
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    with pytest.raises(deepseek.DeepSeekError, match="DEEPSEEK_API_KEY"):
        deepseek.complete([{"role": "user", "content": "hi"}])
    monkeypatch.setattr(settings, "deepseek_api_key", "test-key")
    monkeypatch.setattr(
        httpx, "post",
        lambda *a, **k: SimpleNamespace(status_code=401, json=lambda: {"error": {"message": "bad key"}}),
    )
    with pytest.raises(deepseek.DeepSeekError, match="401"):
        deepseek.complete([{"role": "user", "content": "hi"}])


# ---------------------------------------------------------------------
# screen_new_candidates: cap, switches, failure handling
# ---------------------------------------------------------------------

def _success_screen(website_url, search_snippet="", search_url="", sleep_fn=None, engine=None):
    return {
        "screened": True,
        "fit": "likely_distributor",
        "score": 88,
        "company_name": "Test Candidate Ltd",
        "country": "Brazil",
        "contact_email": "sales@testco.example.com",
        "products_found": [],
        "b2b_signals": [],
        "evidence": [],
        "risks": [],
        "reason": "网站明确展示分销演示器。",
        "analysis": dict(AI_JSON),
        "pages_checked": 3,
        "engine": engine or "agnes",
        "error": "",
    }


def test_screen_new_candidates_cap_and_sleep(monkeypatch):
    db = _db()
    _enable_agnes(monkeypatch)
    monkeypatch.setattr(settings, "candidate_ai_max_per_run", 5)
    candidates = [
        _candidate(db, website=f"https://cand{i}.example.com",
                   company_name=f"Cand {i}")
        for i in range(7)
    ]
    monkeypatch.setattr(candidate_ai, "screen_candidate", _success_screen)
    sleeps: list[float] = []
    stats = candidate_ai.screen_new_candidates(
        db, candidates, sleep_fn=sleeps.append
    )
    assert stats["screened"] == 5
    assert stats["failed"] == 0
    assert sleeps == [2, 2, 2, 2]  # 2 s between AI calls, not after the last
    screened = [
        c for c in db.query(AcquisitionCandidate).all() if c.ai_screened_at
    ]
    assert len(screened) == 5
    assert all(c.ai_engine == "auto" for c in screened)
    assert all(c.ai_score == 88 for c in screened)


def test_screen_new_candidates_disabled(monkeypatch):
    db = _db()
    _enable_agnes(monkeypatch)
    monkeypatch.setattr(settings, "candidate_ai_screening_enabled", False)
    candidate = _candidate(db)
    calls = []
    monkeypatch.setattr(
        candidate_ai, "screen_candidate",
        lambda *a, **k: calls.append(1) or _success_screen(*a, **k),
    )
    stats = candidate_ai.screen_new_candidates(db, [candidate])
    assert stats["skipped"] is True
    assert calls == []
    assert candidate.ai_screened_at is None


def test_screen_new_candidates_no_engine_configured(monkeypatch):
    db = _db()
    monkeypatch.setattr(settings, "agnes_api_key", "")
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    candidate = _candidate(db)
    stats = candidate_ai.screen_new_candidates(db, [candidate])
    assert stats["skipped"] is True
    assert candidate.ai_screened_at is None


def test_screen_new_candidates_failure_keeps_keyword_score(monkeypatch):
    db = _db()
    _enable_agnes(monkeypatch)
    candidate = _candidate(db, score=8)
    monkeypatch.setattr(
        candidate_ai, "screen_candidate",
        lambda *a, **k: {"screened": False, "error": "boom", "pages_checked": 0},
    )
    stats = candidate_ai.screen_new_candidates(db, [candidate])
    assert stats["screened"] == 0
    assert stats["failed"] == 1
    db.refresh(candidate)
    assert candidate.ai_score is None
    assert candidate.ai_screened_at is None
    assert candidate.score == 8  # keyword score kept


def test_apply_result_writes_engine_and_analysis():
    db = _db()
    candidate = _candidate(db)
    result = _success_screen("https://candidate.example.com", engine="deepseek")
    candidate_ai.apply_result(candidate, result)
    db.commit()
    db.refresh(candidate)
    assert candidate.ai_score == 88
    assert candidate.ai_fit == "likely_distributor"
    assert candidate.ai_engine == "deepseek"
    assert candidate.ai_pages_checked == 3
    assert candidate.ai_screened_at is not None
    assert candidate.ai_analysis_parsed["company_name"] == "Test Distributor Ltd"
    assert candidate.ai_analysis_parsed["products_found"][0]["model"] == "Logitech R500s"


def test_default_max_per_run_is_five():
    assert settings.candidate_ai_max_per_run == 5
    assert settings.candidate_ai_engine == "auto"


# ---------------------------------------------------------------------
# Mining integration: screening runs after the search, never breaks it
# ---------------------------------------------------------------------

def test_mine_candidates_screens_new(monkeypatch):
    from app.services import candidate_mining as mining

    db = _db()
    _enable_agnes(monkeypatch)
    monkeypatch.setattr(settings, "candidate_ai_max_per_run", 5)

    class FakeProvider:
        def search(self, query):
            return [
                {
                    "title": "Test Distributor Ltd | Office Supplies",
                    "url": "https://www.testdistributor.example.com/remotes",
                    "snippet": "Wholesale distributor of presentation remotes.",
                }
            ]

    monkeypatch.setattr(candidate_ai, "screen_candidate", _success_screen)
    stats = mining.mine_candidates(
        db,
        provider=FakeProvider(),
        queries=[("Brazil", "wireless presentation remote distributor Brazil")],
        sleep_fn=lambda s: None,
    )
    assert stats["new_candidates"] == 1
    assert stats["ai_screened"] == 1
    assert stats["ai_failed"] == 0
    row = db.query(AcquisitionCandidate).first()
    assert row is not None
    assert row.ai_score == 88
    assert row.ai_engine == "auto"
    assert row.ai_screened_at is not None


def test_mine_candidates_screening_failure_does_not_break_mining(monkeypatch):
    from app.services import candidate_mining as mining

    db = _db()
    _enable_agnes(monkeypatch)

    class FakeProvider:
        def search(self, query):
            return [
                {
                    "title": "Test Distributor Ltd",
                    "url": "https://www.testdistributor.example.com/remotes",
                    "snippet": "Wholesale distributor.",
                }
            ]

    def boom(*a, **k):
        raise RuntimeError("screening exploded")

    monkeypatch.setattr(candidate_ai, "screen_candidate", boom)
    stats = mining.mine_candidates(
        db,
        provider=FakeProvider(),
        queries=[("Brazil", "q1")],
        sleep_fn=lambda s: None,
    )
    assert stats["new_candidates"] == 1
    assert stats["ai_failed"] == 1
    assert db.query(AcquisitionCandidate).count() == 1


# ---------------------------------------------------------------------
# Router: review page + rescreen endpoint
# ---------------------------------------------------------------------

def test_candidates_page_shows_ai_analysis(client):
    db = _db()
    candidate = _candidate(db)
    candidate_ai.apply_result(candidate, _success_screen("", engine="deepseek"))
    db.commit()
    resp = client.get("/acquisition/candidates")
    assert resp.status_code == 200
    assert "88 分" in resp.text
    assert "可能是分销商" in resp.text
    assert "DeepSeek" in resp.text
    assert "Logitech R500s" in resp.text
    assert "Bulk pricing" in resp.text
    assert "We distribute Logitech presentation remotes." in resp.text
    assert "Agnes 重跑" in resp.text
    assert "DeepSeek 重跑" in resp.text


def test_candidates_page_ai_filter(client):
    db = _db()
    likely = _candidate(
        db, company_name="Likely Co", website="https://likely.example.com"
    )
    candidate_ai.apply_result(likely, _success_screen("", engine="agnes"))
    _candidate(
        db, company_name="Not Fit Co", website="https://notfit.example.com",
        ai_fit="not_fit", ai_score=10, ai_reason="卖家具的。",
    )
    db.commit()
    resp = client.get("/acquisition/candidates?ai=likely")
    assert resp.status_code == 200
    assert "Likely Co" in resp.text
    assert "Not Fit Co" not in resp.text


def test_candidates_page_sorts_by_ai_score(client):
    db = _db()
    low = _candidate(db, company_name="Low Co", website="https://low.example.com")
    candidate_ai.apply_result(
        low, dict(_success_screen("", engine="agnes"), score=50)
    )
    high = _candidate(db, company_name="High Co", website="https://high.example.com")
    candidate_ai.apply_result(
        high, dict(_success_screen("", engine="agnes"), score=95)
    )
    _candidate(db, company_name="Unscreened Co", website="https://none.example.com")
    db.commit()
    resp = client.get("/acquisition/candidates")
    assert resp.status_code == 200
    text = resp.text
    assert text.index("High Co") < text.index("Low Co") < text.index("Unscreened Co")


def test_rescreen_endpoint_agnes(client, monkeypatch):
    db = _db()
    candidate = _candidate(db)
    monkeypatch.setattr(candidate_ai, "screen_candidate", _success_screen)
    resp = client.post(
        f"/acquisition/candidates/{candidate.id}/rescreen",
        data={"engine": "agnes"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "notice=rescreened" in resp.headers["location"]
    db.refresh(candidate)
    assert candidate.ai_score == 88
    assert candidate.ai_engine == "agnes"


def test_rescreen_endpoint_deepseek(client, monkeypatch):
    db = _db()
    candidate = _candidate(db)

    def fake_screen(*a, **k):
        k["engine"] = "deepseek"
        return _success_screen(*a, **k)

    monkeypatch.setattr(candidate_ai, "screen_candidate", fake_screen)
    resp = client.post(
        f"/acquisition/candidates/{candidate.id}/rescreen",
        data={"engine": "deepseek"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "notice=rescreened" in resp.headers["location"]
    db.refresh(candidate)
    assert candidate.ai_engine == "deepseek"


def test_rescreen_failure_keeps_old_analysis(client, monkeypatch):
    db = _db()
    candidate = _candidate(db)
    candidate_ai.apply_result(candidate, _success_screen("", engine="agnes"))
    db.commit()
    monkeypatch.setattr(
        candidate_ai, "screen_candidate",
        lambda *a, **k: {"screened": False, "error": "boom", "pages_checked": 0},
    )
    resp = client.post(
        f"/acquisition/candidates/{candidate.id}/rescreen",
        data={"engine": "deepseek"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "重跑失败" in resp.text
    db.refresh(candidate)
    assert candidate.ai_score == 88  # old analysis untouched
    assert candidate.ai_engine == "agnes"


def test_rescreen_non_pending_ignored(client, monkeypatch):
    db = _db()
    candidate = _candidate(db, status=CandidateStatus.REJECTED)
    calls = []
    monkeypatch.setattr(
        candidate_ai, "screen_candidate",
        lambda *a, **k: calls.append(1) or _success_screen(*a, **k),
    )
    resp = client.post(
        f"/acquisition/candidates/{candidate.id}/rescreen",
        data={"engine": "agnes"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert calls == []
    db.refresh(candidate)
    assert candidate.ai_screened_at is None


# ---------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------

def test_migration_adds_ai_columns(tmp_path, monkeypatch):
    """Upgrade to head, single head, and a downgrade/upgrade round trip
    on a throwaway SQLite file. Head is now b8e4f2a6c913 (presenter spec fields)."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine, inspect

    db_url = f"sqlite:///{tmp_path}/ai-mig.sqlite3"
    monkeypatch.setenv("DATABASE_URL", db_url)
    cfg = Config(str(Path(__file__).resolve().parent.parent / "alembic.ini"))
    assert ScriptDirectory.from_config(cfg).get_heads() == ["c9d8e7f6a501"]  # messenger channel migration
    command.upgrade(cfg, "head")
    inspector = inspect(create_engine(db_url))
    assert "acquisition_candidates" in inspector.get_table_names()
    cols = {c["name"] for c in inspector.get_columns("acquisition_candidates")}
    assert {
        "ai_score", "ai_fit", "ai_reason", "ai_contact_email", "ai_engine",
        "ai_analysis", "ai_pages_checked", "ai_screened_at",
    } <= cols
    command.downgrade(cfg, "a7bc76c900c2")
    cols = {
        c["name"]
        for c in inspect(create_engine(db_url)).get_columns("acquisition_candidates")
    }
    assert "ai_score" not in cols
    assert "ai_engine" not in cols
    assert "company_name" in cols
    command.upgrade(cfg, "head")
    cols = {
        c["name"]
        for c in inspect(create_engine(db_url)).get_columns("acquisition_candidates")
    }
    assert "ai_score" in cols


# ---------------------------------------------------------------------
# Browser provider: Playwright + Chromium (mocked sync_playwright)
# ---------------------------------------------------------------------

import sys
import types


class _FakePage:
    def __init__(self, text, fail_goto=False):
        self._text = text
        self.fail_goto = fail_goto
        self.goto_calls = []

    def goto(self, url, wait_until=None, timeout=None):
        self.goto_calls.append((url, wait_until, timeout))
        if self.fail_goto:
            raise RuntimeError("navigation timeout")

    def wait_for_timeout(self, ms):
        pass

    def inner_text(self, selector):
        return self._text

    def close(self):
        pass


class _FakeBrowser:
    def __init__(self, page):
        self._page = page
        self.closed = False

    def new_page(self):
        return self._page

    def close(self):
        self.closed = True


class _FakeChromium:
    def __init__(self, browser, fail_launch=False):
        self._browser = browser
        self.fail_launch = fail_launch
        self.launch_calls = []

    def launch(self, headless=True, args=None):
        self.launch_calls.append({"headless": headless, "args": args})
        if self.fail_launch:
            raise RuntimeError("chromium binary missing")
        return self._browser


class _FakePlaywright:
    def __init__(self, chromium):
        self.chromium = chromium
        self.stopped = False

    def start(self):
        return self

    def stop(self):
        self.stopped = True


def _install_fake_playwright(monkeypatch, page_text, fail_launch=False, fail_goto=False):
    """Inject a fake `playwright.sync_api` module so the browser
    code can be tested without a real Chromium installed."""
    page = _FakePage(page_text, fail_goto=fail_goto)
    browser = _FakeBrowser(page)
    chromium = _FakeChromium(browser, fail_launch=fail_launch)
    pw = _FakePlaywright(chromium)

    def sync_playwright():
        return pw

    sync_api = types.ModuleType("playwright.sync_api")
    sync_api.sync_playwright = sync_playwright
    pkg = types.ModuleType("playwright")
    pkg.sync_api = sync_api
    monkeypatch.setitem(sys.modules, "playwright", pkg)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    return {
        "launches": chromium.launch_calls,
        "gotos": page.goto_calls,
        "browser": browser,
        "pw": pw,
    }


def test_fetch_with_browser_success(monkeypatch):
    rendered = _long_text("Rendered catalogue with Logitech R500s.")
    calls = _install_fake_playwright(monkeypatch, rendered)
    text = page_fetch.fetch_with_browser("https://testco.example.com")
    assert text == rendered
    assert len(calls["launches"]) == 1
    assert calls["launches"][0] == {
        "headless": True, "args": ["--no-sandbox"],
    }
    assert calls["gotos"] == [
        ("https://testco.example.com", "domcontentloaded", 15000)
    ]
    assert calls["browser"].closed is True  # throwaway session closed
    assert calls["pw"].stopped is True


def test_fetch_with_browser_reuses_session(monkeypatch):
    rendered = _long_text("Rendered page.")
    calls = _install_fake_playwright(monkeypatch, rendered)
    with page_fetch.BrowserSession() as session:
        assert page_fetch.fetch_with_browser(
            "https://testco.example.com/a", session=session
        ) == rendered
        assert page_fetch.fetch_with_browser(
            "https://testco.example.com/b", session=session
        ) == rendered
    assert len(calls["launches"]) == 1  # launched once, two pages
    assert len(calls["gotos"]) == 2
    assert calls["browser"].closed is True


def test_fetch_with_browser_launch_failure(monkeypatch):
    _install_fake_playwright(monkeypatch, "x", fail_launch=True)
    with pytest.raises(FetchError, match="浏览器启动失败"):
        page_fetch.fetch_with_browser("https://testco.example.com")


def test_fetch_with_browser_goto_failure_falls_back(monkeypatch):
    _install_fake_playwright(monkeypatch, "x", fail_goto=True)
    short_html = "<html><body><p>tiny static text</p></body></html>"
    monkeypatch.setattr(
        httpx, "get",
        lambda *a, **k: SimpleNamespace(status_code=200, content=short_html.encode()),
    )
    with page_fetch.BrowserSession() as session:
        text = page_fetch.fetch_page_text(
            "https://testco.example.com", browser=session
        )
    assert text == "tiny static text"  # static result kept


def test_browser_disabled_skips_browser(monkeypatch):
    monkeypatch.setattr(settings, "candidate_browser_enabled", False)
    _install_fake_playwright(monkeypatch, _long_text("Rendered page."))
    with pytest.raises(FetchError, match="已关闭"):
        page_fetch.fetch_with_browser("https://testco.example.com")
    short_html = "<html><body><p>tiny static text</p></body></html>"
    monkeypatch.setattr(
        httpx, "get",
        lambda *a, **k: SimpleNamespace(status_code=200, content=short_html.encode()),
    )
    with page_fetch.BrowserSession() as session:
        assert page_fetch.fetch_page_text(
            "https://testco.example.com", browser=session
        ) == "tiny static text"


def test_registered_provider_wins_over_playwright(monkeypatch):
    calls = _install_fake_playwright(
        monkeypatch, _long_text("Playwright rendered text.")
    )
    page_fetch.register_browser_provider(
        lambda url, timeout: _long_text("Provider rendered text.")
    )
    short_html = "<html><body><p>tiny</p></body></html>"
    monkeypatch.setattr(
        httpx, "get",
        lambda *a, **k: SimpleNamespace(status_code=200, content=short_html.encode()),
    )
    text = page_fetch.fetch_page_text("https://testco.example.com")
    assert "Provider rendered text." in text
    assert calls["launches"] == []  # Playwright never started


def test_gather_evidence_uses_browser_for_short_pages(monkeypatch):
    rendered = _long_text("Rendered catalogue with Logitech R500s $99.00.")
    calls = _install_fake_playwright(monkeypatch, rendered)
    short_home = (
        "<html><body><nav>"
        "<a href='/products'>Products</a>"
        "<a href='/about'>About</a>"
        "<a href='/contact'>Contact</a>"
        "<a href='/random-page'>Random</a>"
        "</nav><p>tiny</p></body></html>"
    )
    short_page = "<html><body><p>tiny</p></body></html>"
    pages = {
        "https://testco.example.com": short_home,
        "https://testco.example.com/products": short_page,
        "https://testco.example.com/about": short_page,
        "https://testco.example.com/contact": short_page,
        "https://testco.example.com/random-page": short_page,
    }
    monkeypatch.setattr(httpx, "get", _fake_get_factory(pages=pages))
    evidence = candidate_ai.gather_evidence(
        "https://testco.example.com", sleep_fn=lambda s: None
    )
    assert evidence["homepage_ok"] is True
    assert evidence["pages_checked"] == 5
    # Every page's text came from the browser (static text was tiny).
    assert all("Rendered catalogue" in p["text"] for p in evidence["pages"])
    assert len(calls["launches"]) == 1  # one browser, five pages
    assert len(calls["gotos"]) == 5
    assert calls["browser"].closed is True


def test_gather_evidence_browser_failure_falls_back_to_static(monkeypatch):
    _install_fake_playwright(monkeypatch, "x", fail_goto=True)
    short_home = (
        "<html><body><nav><a href='/products'>Products</a></nav>"
        "<p>tiny home</p></body></html>"
    )
    short_page = "<html><body><p>tiny product</p></body></html>"
    pages = {
        "https://testco.example.com": short_home,
        "https://testco.example.com/products": short_page,
    }
    monkeypatch.setattr(httpx, "get", _fake_get_factory(pages=pages))
    evidence = candidate_ai.gather_evidence(
        "https://testco.example.com", sleep_fn=lambda s: None
    )
    assert evidence["homepage_ok"] is True  # static text kept, no raise
    assert evidence["pages_checked"] == 2
    assert evidence["pages"][0]["text"] == "Products tiny home"
