"""Board redesign + tasks grouping/quick-add (2026-12-23)."""

from datetime import date, timedelta

from app.routers.tasks import parse_natural_due


def _seed(client):
    company = client.post("/api/companies", json={
        "name": "Board Co", "country": "Germany"}).json()
    opp = client.post("/api/opportunities", json={
        "company_id": company["id"], "title": "K400 500pcs",
        "amount": 6250, "currency": "USD", "probability": 60}).json()
    return company, opp


def test_board_rich_cards_and_toolbar(client):
    company, opp = _seed(client)
    r = client.get("/opportunities/board")
    assert r.status_code == 200
    html = r.text
    for needle in ("view-switch", "filter-bar", "density-toggle",
                   "board-col-head", "kc-prob-bar", "lost-dialog",
                   "K400 500pcs", "Board Co", "USD 6,250", "60%",
                   "本阶段暂无商机"):
        assert needle in html, needle
    # Search filter narrows; unknown search empties columns.
    assert "K400 500pcs" in client.get(
        "/opportunities/board?q=K400").text
    assert "K400 500pcs" not in client.get(
        "/opportunities/board?q=zzz-none").text
    # Stage filter shows a single column.
    html = client.get("/opportunities/board?stage=询盘").text
    assert html.count('class="board-col ') == 1


def test_parse_natural_due():
    today = date(2026, 12, 23)  # Wednesday
    assert parse_natural_due("明天跟进 K400 报价 高优先", today) == (
        "跟进 K400 报价", date(2026, 12, 24), "high")
    assert parse_natural_due("3天后寄样品", today)[1] == date(2026, 12, 26)
    assert parse_natural_due("下周一开会", today)[1] == date(2026, 12, 28)
    assert parse_natural_due("12-25 跟进", today)[1] == date(2026, 12, 25)
    title, due, prio = parse_natural_due("普通跟进", today)
    assert (title, due, prio) == ("普通跟进", None, "normal")


def test_tasks_grouping_quick_postpone_stats(client):
    company, opp = _seed(client)
    today = date.today()
    client.post("/tasks/quick", data={"text": "今天跟进报价 高优先"})
    client.post("/api/tasks", json={
        "title": "逾期任务",
        "due_date": (today - timedelta(days=2)).isoformat(),
        "related_type": "opportunity", "related_id": opp["id"]})
    r = client.get("/tasks")
    assert r.status_code == 200
    html = r.text
    for needle in ("quick-add", "task-group-overdue", "task-group-today",
                   "prio-badge high", "完成率", "延期1天",
                   f"/opportunities/{opp['id']}"):
        assert needle in html, needle
    tasks = client.get("/api/tasks").json()
    overdue = [t for t in tasks if t["title"] == "逾期任务"][0]
    assert overdue["priority"] == "normal"
    client.post(f"/tasks/{overdue['id']}/postpone", data={"days": "7"})
    moved = client.get(f"/api/tasks/{overdue['id']}").json()
    assert moved["due_date"] == (today + timedelta(days=7)).isoformat()
    client.post(f"/tasks/{overdue['id']}/toggle")
    done = client.get(f"/api/tasks/{overdue['id']}").json()
    assert done["status"] == "done" and done["completed_at"]


def test_company_and_list_layouts(client):
    company, opp = _seed(client)
    detail = client.get(f"/companies/{company['id']}").text
    for needle in ("company-hero", "company-avatar", "company-actions",
                   "timeline-list"):
        assert needle in detail, needle
    assert "filter-bar" in client.get("/companies").text
    assert "view-switch" in client.get("/opportunities").text
    today_html = client.get("/today").text
    assert "follow-grid" in today_html
    # Follow-up zone comes before quote review.
    assert today_html.index("<h2>逾期 + 今日任务</h2>") < today_html.index(
        "<h2>报价审核</h2>")
