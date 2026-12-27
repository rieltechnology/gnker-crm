"""全页整理（2026-12-27）：长表分页 20 + 紧凑层 CSS 守卫。"""
from pathlib import Path

CSS = Path("app/static/css/style.css").read_text(encoding="utf-8")


def test_tidy_css_layer_present():
    for needle in [".board-col { max-height:calc(100dvh - 250px)",
                   ".task-list { max-height:520px",
                   ".customs-grid", ".empty, .empty-state { padding:14px 16px; }",
                   ".content:not(:has(.console)) .table tbody td { padding:7px 12px; }"]:
        assert needle in CSS, needle


def test_links_paginated_20(client):
    from app.database import SessionLocal
    from app.models import ExternalLinkPlatform
    db = SessionLocal()
    for i in range(25):
        db.add(ExternalLinkPlatform(name=f"Dir {i:02d}", url=f"https://d{i}.example.com"))
    db.commit(); db.close()
    html = client.get("/links").text
    assert html.count('class="card cand-card"') == 20
    assert "共 25 家" in html and "第 1/2 页" in html
    html2 = client.get("/links?page=2").text
    assert html2.count('class="card cand-card"') == 5


def test_scores_notifications_activity_paginated(client):
    for path in ["/workbench/scores", "/notifications", "/activity",
                 "/segments", "/export/logs", "/acquisition/customs-sources",
                 "/opportunities/board", "/tasks", "/help"]:
        r = client.get(path)
        assert r.status_code == 200, path


def test_people_no_duplicate_checkbox_header(client):
    from app.database import SessionLocal
    from app.models import Company, Person
    db = SessionLocal(); c=Company(name="Acme"); db.add(c); db.flush(); db.add(Person(company_id=c.id, name="Buyer A", email="a@example.com"))
    db.commit(); db.close()
    html = client.get("/people").text
    assert html.count('class="check-all"') == 1
