"""Product catalogue sync from the public website.

The website (gnker.com, WordPress) is the source of truth for the
sellable catalogue: the user publishes a new product there by adding
its page and a card on the product listing page. The CRM keeps a local
copy in the products table so quote line items can pick it; this
service pulls the listing pages and upserts by SKU, on a schedule in
the worker — nothing to update by hand when a product is added.

Source: the public WordPress REST API — no auth, no DB credentials,
no WooCommerce (the site has none; products are pages + listing
cards). One request fetches both listing pages:
    GET {PRODUCT_SYNC_URL}?slug=products,all-in-one-pcs&per_page=2
        &_fields=slug,content
Each page's content.rendered holds <article class="product-card">
cards: the first <span> of .product-meta is the series/model code
("K400", "Prime Slim"), the <h3> is the model name on the AIO page
("Prime Slim 24") or a descriptive title on the remotes page, and the
first <p> after the <h3> is the one-line description.

Rules:
- upsert by SKU: update name/category/spec when changed, else no-op;
- the card link's last path segment becomes wp_slug on insert and
  fills an empty wp_slug on update (a slug edited in the CRM is
  never overwritten); specs/binding IDs are CRM-maintained only;
- never delete rows the site no longer lists (quotes may reference
  them) — a removed product simply stops being updated;
- if the fetch parses zero products, raise and change nothing: a
  broken page layout must never wipe the catalogue;
- prices: the site publishes no prices, so default_price stays NULL
  on insert and is never overwritten on update (the user sets prices
  in the CRM product library or at quote time).
"""

import re
from html.parser import HTMLParser

import httpx

from app.config import settings
from app.models import Product

LISTING_SLUGS = "products,all-in-one-pcs"
# Category labels shown in the CRM product library.
CATEGORIES = {
    "products": "Remote",
    "all-in-one-pcs": "All-in-One PC",
}

_SKU_CLEAN = re.compile(r"[^A-Z0-9]+")


def _sku(name: str) -> str:
    return _SKU_CLEAN.sub("-", name.upper()).strip("-")


class _CardParser(HTMLParser):
    """Extract product cards from one listing page's rendered HTML.

    A card looks like:
        <article class="product-card [featured-card]">
          <a class="product-card-image" href="/products/k400/">…
          <div class="product-card-body">
            <span class="product-number">01 / ESSENTIAL</span>
            <div class="product-meta"><span>K400</span><span>…</span></div>
            <h3>Wireless Presentation Remote with Red Laser</h3>
            <p>Compact wireless presenter …</p>
    Only the fields the sync needs are captured; everything else in
    the card (tags, card-link) is ignored.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[dict] = []
        self._card: dict | None = None
        self._in_meta = False
        self._meta_spans: list[str] = []
        self._capture: str | None = None  # "meta" | "h3" | "desc"
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_d = dict(attrs)
        if tag == "article" and "product-card" in (attrs_d.get("class") or ""):
            self._card = {"meta": "", "title": "", "desc": "", "href": ""}
            self._meta_spans = []
            return
        if self._card is None:
            return
        if tag == "a" and not self._card.get("href"):
            href = (attrs_d.get("href") or "").strip()
            if href:
                self._card["href"] = href
        if tag == "div" and attrs_d.get("class") == "product-meta":
            self._in_meta = True
            return
        if tag == "span" and self._in_meta and not self._meta_spans:
            self._capture = "meta"
            self._buf = []
            return
        if tag == "h3":
            self._capture = "h3"
            self._buf = []
            return
        # The first <p> after the <h3> is the one-line description.
        if tag == "p" and self._card.get("title") and not self._card.get("desc"):
            self._capture = "desc"
            self._buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "article" and self._card is not None:
            self.cards.append(self._card)
            self._card = None
            self._capture = None
            return
        if self._card is None:
            return
        if tag == "div" and self._in_meta:
            self._in_meta = False
            if self._meta_spans:
                self._card["meta"] = self._meta_spans[0]
            return
        if tag == "span" and self._capture == "meta":
            self._meta_spans.append("".join(self._buf).strip())
            self._capture = None
            return
        if tag == "h3" and self._capture == "h3":
            self._card["title"] = "".join(self._buf).strip()
            self._capture = None
            return
        if tag == "p" and self._capture == "desc":
            self._card["desc"] = "".join(self._buf).strip()
            self._capture = None

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._buf.append(data)


def parse_listing_page(slug: str, html: str) -> list[dict]:
    """Parse one listing page into catalogue rows.

    Remotes page ("products"): the <h3> is a descriptive title, so the
    product name is the meta code ("K400"). AIO page: the <h3> is the
    model name ("Prime Slim 24") — it starts with the meta series
    ("Prime Slim"). Anything without a usable name is skipped, never
    invented.
    """
    parser = _CardParser()
    parser.feed(html)
    rows = []
    for card in parser.cards:
        meta = (card.get("meta") or "").strip()
        title = (card.get("title") or "").strip()
        if slug == "products":
            name = meta
        elif title and meta and title.startswith(meta):
            name = title
        else:
            name = title or meta
        if not name:
            continue
        sku = _sku(name)
        if not sku:
            continue
        href = (card.get("href") or "").strip().strip("/")
        wp_slug = href.rsplit("/", 1)[-1] if href else ""
        rows.append(
            {
                "sku": sku,
                "name": name,
                "category": CATEGORIES.get(slug, ""),
                "spec": (card.get("desc") or title or "").strip(),
                "wp_slug": wp_slug,
            }
        )
    return rows


def fetch_catalog() -> list[dict]:
    """Fetch both listing pages from the site and parse the cards."""
    url = settings.product_sync_url
    resp = httpx.get(
        url,
        params={
            "slug": LISTING_SLUGS,
            "per_page": 2,
            "_fields": "slug,content",
        },
        headers={"User-Agent": "gnker-crm product-sync"},
        timeout=20,
    )
    resp.raise_for_status()
    pages = resp.json()
    if not isinstance(pages, list):
        raise ValueError(f"unexpected product listing response: {type(pages)}")
    rows: list[dict] = []
    for page in pages:
        slug = (page or {}).get("slug") or ""
        html = ((page or {}).get("content") or {}).get("rendered") or ""
        rows.extend(parse_listing_page(slug, html))
    return rows


def sync_products(db, fetch=None) -> dict:
    """Upsert the fetched catalogue into products by SKU.

    Returns {"fetched", "added", "updated"}. Raises and changes
    nothing when the fetch parses zero products (fail-safe).
    """
    items = (fetch or fetch_catalog)()
    if not items:
        raise ValueError("product sync parsed 0 products; catalogue untouched")
    seen: set[str] = set()
    added = updated = 0
    for item in items:
        if item["sku"] in seen:
            continue
        seen.add(item["sku"])
        row = db.query(Product).filter(Product.sku == item["sku"]).first()
        if row is None:
            db.add(
                Product(
                    name=item["name"],
                    sku=item["sku"],
                    category=item["category"],
                    spec=item["spec"],
                    unit="pc",
                    currency="USD",
                    wp_slug=(item.get("wp_slug") or "").strip(),
                    # No public price on the site; filled in the CRM
                    # or at quote time. Never default to a guess.
                    default_price=None,
                )
            )
            added += 1
            continue
        changed = False
        for field in ("name", "category", "spec"):
            if getattr(row, field) != item[field]:
                setattr(row, field, item[field])
                changed = True
        # Fill an empty website slug from the card link; an edited
        # slug (and wp_page_id / specs) is the user's own master data.
        slug = (item.get("wp_slug") or "").strip()
        if slug and not (row.wp_slug or "").strip():
            row.wp_slug = slug
            changed = True
        # default_price / notes / unit are the user's own data in the
        # CRM — the site has no prices, so the sync never touches them.
        if changed:
            updated += 1
    db.commit()
    # Exact-model registry follows the catalogue automatically:
    # new models enter the quote dropdown/template, delisted ones
    # deactivate (tiers kept). Never blocks the catalogue sync.
    try:
        from app.services.quote_requests import sync_exact_models

        registry = sync_exact_models(db, items)
    except Exception:
        db.rollback()
        registry = {}
    return {"fetched": len(seen), "added": added, "updated": updated,
            "exact_models": registry}
