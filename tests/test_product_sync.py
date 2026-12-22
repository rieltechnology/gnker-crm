"""Product catalogue sync tests — parse the site's listing pages and
upsert by SKU (app/services/product_sync.py).

The fixtures are verbatim shapes from the live gnker.com listing
pages, including their quirks: the remotes page has stray </p> tags
and a featured-card variant, the AIO page's <h3> is the model name
while the remotes page's <h3> is a descriptive title.
"""

import time

import pytest

import app.worker as worker
from app.database import SessionLocal
from app.models import Product
from app.services import product_sync
from app.services.product_sync import parse_listing_page, sync_products

# One AIO card + one remote card, copied from the live listing HTML.
AIO_HTML = """
<div class="catalog"><article class="product-card" id="prime"><a class="product-card-image" href="/all-in-one-pcs/prime-slim/"><img loading="lazy" decoding="async" src="https://www.gnker.com/wp-content/uploads/2026/11/gnker-aio-prime-slim-24-hero-400.webp" alt="GNKER AIO Prime Slim 24 inch all-in-one PC, front three-quarter view, black" width="400" height="225"></a><div class="product-card-body"><span class="product-number">01 / PRIME SLIM</span><div class="product-meta"><span>Prime Slim</span><span>24\u2033 \u00b7 1K/2K/4K</span></div><h3>Prime Slim 24</h3><p>The flagship slim all-in-one \u2014 48.7 mm thin with a 10 mm bezel, up to 4K.</p><p><a class="card-link" href="/all-in-one-pcs/prime-slim/">Explore Prime Slim 24 <span>\u2192</span></a></div></article><article class="product-card"><a class="product-card-image" href="/all-in-one-pcs/go/"><img loading="lazy" src="https://www.gnker.com/wp-content/uploads/2026/11/go-22.webp" alt="Go 22"></a><div class="product-card-body"><span class="product-number">08 / GO</span><div class="product-meta"><span>Go</span><span>22\u2033 \u00b7 Full HD</span></div><h3>Go 22</h3><p>The compact entry-level all-in-one \u2014 the lowest-cost way into the range.</p></div></article></div>
"""

REMOTE_HTML = """
<div class="catalog"><article class="product-card"><a class="product-card-image" href="/products/k400/"><img loading="lazy" decoding="async" src="https://www.gnker.com/wp-content/uploads/2026/11/home-k400-cutout.webp" alt="K400 wireless presentation remote with red laser pointer" width="246" height="720"></a></p><div class="product-card-body"><span class="product-number">01 / ESSENTIAL</span></p><div class="product-meta"><span>K400</span><span>39 ft wireless \u00b7 328 ft laser</span></div><h3>Wireless Presentation Remote with Red Laser</h3><p>Compact wireless presenter with slide controls, a red laser pointer, and a receiver stored inside the remote. Plug-and-play setup makes it easy to start presenting.</p><div class="product-tags"><span>Up to 39 ft / 12 m wireless</span><span>Red laser up to 328 ft / 100 m</span><span>USB receiver stores inside presenter</span></div><p><a class="card-link" href="/products/k400/">Explore K400 <span>\u2192</span></a></div></article><article class="product-card featured-card"><a class="product-card-image" href="/products/k500/"><img loading="lazy" src="https://www.gnker.com/wp-content/uploads/2026/11/home-k500-cutout.webp" alt="Black K500 wireless presenter"></a></p><div class="product-card-body"><span class="product-number">02 / WIRELESS PRESENTER</span></p><div class="product-meta"><span>K500</span><span>2.4 GHz \u00b7 Red laser \u00b7 Volume control</span></div><h3>Wireless Presentation Clicker with Volume Control</h3><p>A plug-and-play 2.4 GHz presenter with slide navigation, volume control, a red laser pointer, and screen switching.</p></div></article></div>
"""


def _rows():
    return [
        {"sku": "K400", "name": "K400", "category": "Remote", "spec": "Remote spec"},
        {"sku": "PRIME-SLIM-24", "name": "Prime Slim 24", "category": "All-in-One PC", "spec": "Slim spec"},
    ]


# ---- parsing ----

def test_parse_aio_cards_model_name_from_h3():
    rows = parse_listing_page("all-in-one-pcs", AIO_HTML)
    assert [r["sku"] for r in rows] == ["PRIME-SLIM-24", "GO-22"]
    assert rows[0]["name"] == "Prime Slim 24"
    assert rows[0]["category"] == "All-in-One PC"
    assert rows[0]["spec"].startswith("The flagship slim all-in-one")
    assert rows[1]["name"] == "Go 22"


def test_parse_remote_cards_name_is_meta_code_not_h3():
    rows = parse_listing_page("products", REMOTE_HTML)
    assert [r["sku"] for r in rows] == ["K400", "K500"]
    assert rows[0]["name"] == "K400"
    assert rows[0]["category"] == "Remote"
    assert rows[0]["spec"].startswith("Compact wireless presenter")
    assert rows[1]["name"] == "K500"


def test_parse_ignores_non_card_content():
    html = "<div><h3>Not a product</h3><p>Some page text.</p></div>"
    assert parse_listing_page("products", html) == []
    assert parse_listing_page("all-in-one-pcs", "") == []


# ---- upsert ----

def test_sync_inserts_new_products_with_no_price():
    db = SessionLocal()
    stats = sync_products(db, fetch=lambda: _rows())
    assert {k: stats[k] for k in {"fetched": 2, "added": 2, "updated": 0}} == {"fetched": 2, "added": 2, "updated": 0}  # + exact_models registry stats
    saved = db.query(Product).order_by(Product.sku).all()
    assert [p.sku for p in saved] == ["K400", "PRIME-SLIM-24"]
    assert saved[0].default_price is None  # site publishes no prices
    assert saved[0].currency == "USD"
    db.close()


def test_sync_updates_changed_name_and_counts_only_changes():
    db = SessionLocal()
    sync_products(db, fetch=lambda: _rows())
    renamed = _rows()
    renamed[0] = dict(renamed[0], name="K400 Pro")
    stats = sync_products(db, fetch=lambda: renamed)
    assert {k: stats[k] for k in {"fetched": 2, "added": 0, "updated": 1}} == {"fetched": 2, "added": 0, "updated": 1}  # + exact_models registry stats
    assert db.query(Product).filter(Product.sku == "K400").first().name == "K400 Pro"
    # Re-running the same feed is a no-op.
    stats = sync_products(db, fetch=lambda: renamed)
    assert {k: stats[k] for k in {"fetched": 2, "added": 0, "updated": 0}} == {"fetched": 2, "added": 0, "updated": 0}  # + exact_models registry stats
    db.close()


def test_sync_never_deletes_products_missing_from_the_feed():
    db = SessionLocal()
    sync_products(db, fetch=lambda: _rows())
    stats = sync_products(db, fetch=lambda: [_rows()[0]])
    assert {k: stats[k] for k in {"fetched": 1, "added": 0, "updated": 0}} == {"fetched": 1, "added": 0, "updated": 0}  # + exact_models registry stats
    assert db.query(Product).filter(Product.sku == "PRIME-SLIM-24").first() is not None
    db.close()


def test_sync_keeps_user_set_price():
    db = SessionLocal()
    sync_products(db, fetch=lambda: _rows())
    row = db.query(Product).filter(Product.sku == "K400").first()
    row.default_price = 19.99
    db.commit()
    sync_products(db, fetch=lambda: _rows())
    assert float(db.query(Product).filter(Product.sku == "K400").first().default_price) == 19.99
    db.close()


def test_sync_empty_feed_raises_and_changes_nothing():
    db = SessionLocal()
    sync_products(db, fetch=lambda: _rows())
    with pytest.raises(ValueError):
        sync_products(db, fetch=lambda: [])
    assert db.query(Product).count() == 2
    db.close()


def test_sync_dedups_repeated_skus_in_one_feed():
    db = SessionLocal()
    stats = sync_products(db, fetch=lambda: _rows() + [_rows()[0]])
    assert {k: stats[k] for k in {"fetched": 2, "added": 2, "updated": 0}} == {"fetched": 2, "added": 2, "updated": 0}  # + exact_models registry stats
    db.close()


# ---- worker scheduling ----

@pytest.fixture(autouse=True)
def _reset_worker_timer():
    worker._last_product_sync_at = None
    yield
    worker._last_product_sync_at = None


def test_worker_runs_product_sync_when_due(monkeypatch):
    monkeypatch.setattr(product_sync, "fetch_catalog", lambda: _rows())
    worker.sync_all_once()
    db = SessionLocal()
    assert db.query(Product).count() == 2
    db.close()


def test_worker_skips_product_sync_when_not_due(monkeypatch):
    monkeypatch.setattr(product_sync, "fetch_catalog", lambda: _rows())
    worker._last_product_sync_at = time.monotonic()  # just ran
    worker.sync_all_once()
    db = SessionLocal()
    assert db.query(Product).count() == 0
    db.close()


def test_worker_product_sync_failure_does_not_break_the_cycle(monkeypatch):
    def _boom():
        raise RuntimeError("site unreachable")

    monkeypatch.setattr(product_sync, "fetch_catalog", _boom)
    worker.sync_all_once()  # must not raise
    db = SessionLocal()
    assert db.query(Product).count() == 0
    db.close()
    # And the timer was not moved, so the next cycle retries.
    assert worker._last_product_sync_at is None
