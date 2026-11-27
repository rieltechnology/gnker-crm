"""Sourcing module tests: SKU -> purchase link, candidates, best pick,
OG parsing and reverse-image-search link builders."""

from fastapi.testclient import TestClient

from app.main import app
from app.services.image_search import image_search_links
from app.services.og_fetch import parse_og_html

client = TestClient(app, raise_server_exceptions=False)


def _item(sku="SKU-1001"):
    resp = client.post(
        "/api/sourcing",
        json={
            "sku": sku,
            "title": "Demo Widget Pro",
            "source_platform": "Amazon",
            "source_url": "https://example.com/dp/demo-widget-pro",
            "source_price": 29.99,
            "image_urls": ["https://example.com/images/demo-widget-pro.jpg"],
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_sourcing_create_and_by_sku_lookup():
    item = _item()
    assert item["status"] == "待找货源"
    assert item["image_urls"] == ["https://example.com/images/demo-widget-pro.jpg"]

    # No supplier yet: the lookup answers honestly with an empty purchase URL.
    found = client.get(f"/api/sourcing/by-sku/{item['sku']}")
    assert found.status_code == 200
    assert found.json()["purchase_url"] == ""

    missing = client.get("/api/sourcing/by-sku/NO-SUCH-SKU")
    assert missing.status_code == 404

    # Duplicate SKUs are rejected.
    dup = client.post("/api/sourcing", json={"sku": item["sku"]})
    assert dup.status_code == 400


def test_candidate_best_pick_fills_purchase_link():
    item = _item("SKU-1002")

    cand1 = client.post(
        f"/api/sourcing/{item['id']}/candidates",
        json={
            "platform": "1688",
            "url": "https://example.com/supplier/a",
            "price": 15.00,
            "note": "Fictional supplier A.",
        },
    )
    assert cand1.status_code == 201, cand1.text
    cand1 = cand1.json()

    cand2 = client.post(
        f"/api/sourcing/{item['id']}/candidates",
        json={
            "platform": "拼多多",
            "url": "https://example.com/supplier/b",
            "price": 12.50,
            "note": "Fictional supplier B, cheaper.",
        },
    )
    assert cand2.status_code == 201, cand2.text
    cand2 = cand2.json()

    best = client.post(
        f"/api/sourcing/{item['id']}/candidates/{cand2['id']}/best"
    )
    assert best.status_code == 200, best.text
    data = best.json()
    assert data["supplier_platform"] == "拼多多"
    assert data["supplier_url"] == "https://example.com/supplier/b"
    assert data["supplier_price"] == 12.50
    assert data["status"] == "已找到"
    best_candidates = [c for c in data["candidates"] if c["is_best"]]
    assert len(best_candidates) == 1
    assert best_candidates[0]["id"] == cand2["id"]

    # The SKU lookup now returns the purchase link — the order flow.
    found = client.get("/api/sourcing/by-sku/SKU-1002")
    assert found.status_code == 200
    assert found.json()["purchase_url"] == "https://example.com/supplier/b"
    assert found.json()["purchase_platform"] == "拼多多"

    # Switching best to the other candidate replaces it (exactly one best).
    best2 = client.post(
        f"/api/sourcing/{item['id']}/candidates/{cand1['id']}/best"
    )
    assert best2.status_code == 200
    assert best2.json()["supplier_url"] == "https://example.com/supplier/a"
    assert len([c for c in best2.json()["candidates"] if c["is_best"]]) == 1


def test_sourcing_list_page_and_quick_lookup():
    item = _item("SKU-1003")
    page = client.get("/sourcing")
    assert page.status_code == 200
    assert "SKU-1003" in page.text

    quick = client.get("/sourcing/quick?sku=SKU-1003", follow_redirects=False)
    assert quick.status_code == 303
    assert quick.headers["location"] == f"/sourcing/{item['id']}"

    detail = client.get(f"/sourcing/{item['id']}")
    assert detail.status_code == 200
    assert "Google Lens" in detail.text
    assert "Bing Visual Search" in detail.text


def test_og_parser_extracts_title_and_image():
    html = """<html><head>
      <meta property="og:title" content="Demo Widget Pro — Buy Now">
      <meta property="og:image" content="https://example.com/images/main.jpg">
      <meta property="og:description" content="A fictional demo product.">
      <title>Fallback Title</title>
      </head><body></body></html>"""
    parsed = parse_og_html(html)
    assert parsed["title"] == "Demo Widget Pro — Buy Now"
    assert parsed["image"] == "https://example.com/images/main.jpg"
    assert parsed["description"] == "A fictional demo product."

    # No OG tags: falls back to <title>.
    assert parse_og_html("<title>Plain Title</title>")["title"] == "Plain Title"
    assert parse_og_html("<html></html>")["title"] == ""


def test_image_search_links_are_honest_about_kind():
    links = image_search_links(
        "https://example.com/images/demo.jpg", "Demo Widget Pro"
    )
    by_name = {link["name"]: link for link in links}
    lens = by_name["Google Lens"]
    assert lens["kind"] == "image"
    assert lens["url"].startswith("https://lens.google.com/uploadbyurl?url=")
    assert "example.com%2Fimages%2Fdemo.jpg" in lens["url"]
    bing = by_name["Bing Visual Search"]
    assert bing["kind"] == "image"
    assert bing["url"].startswith("https://www.bing.com/images/searchbyimage?")

    # 1688 / Pinduoduo are keyword links, labelled as such — they do not
    # pretend to carry the image.
    assert by_name["1688 搜同款"]["kind"] == "keyword"
    assert by_name["拼多多搜同款"]["kind"] == "keyword"

    # Without an image there is no Lens/Bing link at all.
    assert image_search_links("", "Demo Widget") == [
        link for link in image_search_links("", "Demo Widget")
        if link["kind"] == "keyword"
    ]


def test_fetch_og_endpoint_tolerates_bad_urls():
    resp = client.get("/api/sourcing/fetch-og", params={"url": "not-a-url"})
    assert resp.status_code == 200
    assert resp.json() == {"title": "", "image": "", "description": ""}
