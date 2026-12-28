"""Workbench batch5 + Apple style (2026-12-28).

Batch5 consistency: shared list components (filter bar / empty
state / pagination) on the main list pages, company/person/product
typeahead wired into the create forms, one badge vocabulary, dead
templates marked, data pages converged onto one entry strip.
Apple style site-wide (owner approved, colours too): #F5F5F7 grey,
white cards, #0071E3 blue, system font stack, frosted topbar /
sidebar / tabbar / drawer, spring motion + press feedback,
reduced-motion zeroed. Nav structure/groups/badges/overview/
shortcuts all kept — 53 items, zero module loss.
"""

import html
from pathlib import Path

from app.database import SessionLocal
from app.models import Company, Person, Product
from app.services.badges import TONES, badge_class, badge_tone

ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / "app/static/css/style.css").read_text(encoding="utf-8")
BASE = (ROOT / "app/templates/base.html").read_text(encoding="utf-8")
APPLE = CSS[CSS.index("工作台第5批 + 苹果风全站"):]


def _t(resp):
    return html.unescape(resp.text)


# ---- nav zero loss ----

def test_nav_items_still_53(client):
    assert BASE.count('class="nav-item') == 53
    page = _t(client.get("/today"))
    assert page.count('class="nav-item') == 53
    # groups / badges / overview / shortcuts / tabbar all kept
    for needle in ("nav-group", "sidebar-panel", "sidebar-stat",
                   "sidebar-foot", "tabbar", "module-tabs",
                   "待处理概览", "今日行动中心", "使用手册"):
        assert needle in page, needle
    assert page.count('class="sidebar-stat') == 6
    assert page.count('class="module-tab') == 9  # 8 tabs + container


# ---- apple tokens in place ----

def test_apple_tokens_present():
    for token in ("#F5F5F7", "#0071E3", "-apple-system",
                  "BlinkMacSystemFont", "backdrop-filter: saturate(180%) blur(20px)",
                  "cubic-bezier(.32, .72, 0, 1)", "letter-spacing: -.022em",
                  "transform: scale(.97)"):
        assert token in APPLE, token
    # light frosted sidebar replaces Ydisks deep navy
    assert "rgba(255, 255, 255, .72)" in APPLE
    assert ".sidebar .nav-item.active" in APPLE
    assert "background: #0071E3" in APPLE
    # frosted topbar / tabbar / drawer
    assert ".topbar.module-bar" in APPLE and ".tabbar" in APPLE
    assert "body.nav-open .sidebar" in APPLE
    # theme-color follows the apple grey
    assert 'content="#F5F5F7"' in BASE


def test_reduced_motion_zeroed():
    tail = APPLE[APPLE.index("reduced-motion 归零"):]
    assert "prefers-reduced-motion: reduce" in tail
    assert "transition-duration: .01ms !important" in tail
    assert "transform: none !important" in tail


# ---- list common components ----

def test_list_components_on_main_lists(client):
    for path in ("/companies", "/people", "/opportunities",
                 "/quotes", "/samples", "/products"):
        page = _t(client.get(path))
        assert 'class="filter-bar list-filter"' in page, path
        assert "list-empty" in page, path  # empty state (no seed rows)


def test_list_filter_params_unchanged(client):
    page = _t(client.get("/companies?q=zzz"))
    assert 'action="/companies"' in page and 'name="q"' in page
    assert 'name="type"' in page and 'name="country"' in page


# ---- typeahead ----

def _seed_people_products():
    db = SessionLocal()
    company = Company(name="Berlin AV GmbH", country="Germany",
                      type="distributor")
    db.add(company)
    db.flush()
    db.add(Person(company_id=company.id, name="Carlos Rivera",
                  email="carlos@example.com"))
    db.add(Product(name="K400 wireless presenter", sku="K400"))
    db.commit()
    ids = company.id
    db.close()
    return ids


def test_typeahead_api_kinds(client):
    _seed_people_products()
    for kind, q, label in (("company", "Berlin", "Berlin AV GmbH"),
                           ("person", "Carlos", "Carlos Rivera"),
                           ("product", "K400", "K400 wireless presenter")):
        data = client.get(f"/api/typeahead?kind={kind}&q={q}").json()
        assert data["items"] and data["items"][0]["label"] == label, data
        assert data["items"][0]["id"]
    # unknown kind / empty query -> empty, never error
    assert client.get("/api/typeahead?kind=nope&q=x").json()["items"] == []
    assert client.get("/api/typeahead?kind=company&q=").json()["items"] == []


def test_typeahead_wired_into_create_forms(client):
    _seed_people_products()
    opp = _t(client.get("/opportunities/new"))
    assert 'data-typeahead="company"' in opp
    assert 'data-typeahead="person"' in opp
    assert 'name="company_id" required' in opp  # select stays source
    people = _t(client.get("/people/new"))
    assert 'data-typeahead="company"' in people
    samples = _t(client.get("/samples/new"))
    assert 'data-typeahead="product"' in samples
    quotes = _t(client.get("/quotes/new"))
    assert 'data-typeahead="product"' in quotes
    assert "/static/js/typeahead.js" in opp


# ---- badge vocabulary ----

def test_badge_vocab_single_source():
    assert set(TONES) == {"neutral", "info", "ok", "warn",
                          "danger", "accent"}
    assert badge_tone("quote", "accepted") == "ok"
    assert badge_tone("quote", "expired") == "warn"
    assert badge_tone("stage", "成交") == "ok"
    assert badge_tone("stage", "丢单") == "danger"
    assert badge_tone("quote", "whatever") == "neutral"
    assert badge_class("stage", "谈判") == "badge badge-tone-warn"
    for tone in TONES:
        assert f".badge-tone-{tone}" in APPLE, tone


def test_badge_macro_rendered(client):
    from app.models import Opportunity
    from app.models.opportunity import OpportunityStage
    company_id = _seed_people_products()
    db = SessionLocal()
    db.add(Opportunity(company_id=company_id, title="K400 OEM",
                       stage=OpportunityStage.WON, amount=12000,
                       currency="USD"))
    db.commit()
    db.close()
    page = _t(client.get("/opportunities"))
    assert "badge-tone-ok" in page and "成交" in page


# ---- dead templates marked, not deleted ----

def test_dead_templates_marked():
    dead = ["mail/detail.html", "mail/inbox.html",
            "misc/placeholder.html", "misc/plugins.html",
            "sourcing/list.html", "web_chat/detail.html",
            "web_chat/list.html", "whatsapp/chat.html",
            "whatsapp/detail.html"]
    for rel in dead:
        text = (ROOT / "app/templates" / rel).read_text(encoding="utf-8")
        assert "DEPRECATED（第5批死模板清理" in text, rel
        assert "待删" in text, rel


# ---- data pages converged ----

def test_data_nav_on_data_pages(client):
    for path, label in (("/reports", "销售报表"),
                        ("/dashboard", "流水线分析"),
                        ("/workbench/insights", "经营洞察"),
                        ("/visitors", "访客统计"),
                        ("/trends", "趋势面板")):
        page = _t(client.get(path))
        assert 'class="data-nav"' in page, path
        for href in ("/reports", "/dashboard", "/workbench/insights",
                     "/visitors", "/trends"):
            assert f'href="{href}"' in page, (path, href)
        assert label in page, path
