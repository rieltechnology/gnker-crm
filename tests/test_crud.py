"""End-to-end CRUD flow: company -> person -> opportunity -> quote/sample/task,
plus the link-platform registry and the dashboard summary."""





def _company(client, name="Acme Trading Co."):
    resp = client.post(
        "/api/companies",
        json={"name": name, "country": "United States", "type": "Distributor"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _opportunity(client, company_id, title="Demo order — 500 units"):
    resp = client.post(
        "/api/opportunities",
        json={
            "company_id": company_id,
            "title": title,
            "amount": 12500,
            "currency": "USD",
            "probability": 60,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_company_person_opportunity_quote_flow(client):
    company = _company(client)
    assert company["name"] == "Acme Trading Co."

    person = client.post(
        "/api/people",
        json={
            "company_id": company["id"],
            "name": "John Doe",
            "email": "john.doe@example.com",
            "title": "Purchasing Manager",
        },
    )
    assert person.status_code == 201, person.text
    person = person.json()

    opp = _opportunity(client, company["id"])
    assert opp["stage"] == "询盘"
    assert opp["amount"] == 12500.0

    # Move the stage (kanban drag / detail page button).
    moved = client.put(
        f"/api/opportunities/{opp['id']}", json={"stage": "报价已发"}
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["stage"] == "报价已发"

    quote = client.post(
        "/api/quotes",
        json={
            "opportunity_id": opp["id"],
            "quote_number": "Q-2026-001",
            "amount": 12500,
            "currency": "USD",
            "incoterms": "FOB",
            "moq": 500,
            "payment_terms": "T/T",
        },
    )
    assert quote.status_code == 201, quote.text
    assert quote.json()["quote_number"] == "Q-2026-001"

    # Duplicate quote numbers are rejected.
    dup = client.post(
        "/api/quotes",
        json={"opportunity_id": opp["id"], "quote_number": "Q-2026-001"},
    )
    assert dup.status_code == 400

    sample = client.post(
        "/api/samples",
        json={
            "opportunity_id": opp["id"],
            "product_name": "Demo Widget",
            "quantity": 3,
            "tracking_number": "DEMO123456789",
        },
    )
    assert sample.status_code == 201, sample.text

    # Company detail page shows the linked records.
    page = client.get(f"/companies/{company['id']}")
    assert page.status_code == 200
    assert "Acme Trading Co." in page.text
    assert "John Doe" in page.text
    assert "Demo order" in page.text
    assert "Q-2026-001" in page.text


def test_task_follow_up_and_overdue_flag(client):
    company = _company(client)
    opp = _opportunity(client, company["id"])
    task = client.post(
        "/api/tasks",
        json={
            "title": "Follow up on the quote",
            "related_type": "opportunity",
            "related_id": opp["id"],
            "due_date": "2020-01-01",  # long past: must read as overdue
        },
    )
    assert task.status_code == 201, task.text
    task = task.json()
    assert task["overdue"] is True

    done = client.put(f"/api/tasks/{task['id']}", json={"status": "done"})
    assert done.status_code == 200
    assert done.json()["overdue"] is False

    # Task list page renders.
    page = client.get("/tasks")
    assert page.status_code == 200
    assert "Follow up on the quote" in page.text


def test_link_platform_registry_crud_and_filters(client):
    created = client.post(
        "/api/links",
        json={
            "name": "Example Directory",
            "url": "https://example.com/directory",
            "status": "待审核",
            "value": "高",
        },
    )
    assert created.status_code == 201, created.text
    platform = created.json()
    assert platform["status"] == "待审核"

    listed = client.get("/api/links?status=待审核")
    assert listed.status_code == 200
    assert any(p["id"] == platform["id"] for p in listed.json())

    filtered_out = client.get("/api/links?status=已上线")
    assert all(p["id"] != platform["id"] for p in filtered_out.json())

    updated = client.put(
        f"/api/links/{platform['id']}", json={"status": "已上线"}
    )
    assert updated.status_code == 200
    assert updated.json()["status"] == "已上线"

    deleted = client.delete(f"/api/links/{platform['id']}")
    assert deleted.status_code == 200
    assert client.get(f"/api/links/{platform['id']}").status_code == 404


def test_links_page_header_counts_stay_global_when_filtered(client):
    import re

    def _create(name, status):
        resp = client.post(
            "/api/links",
            json={"name": name, "url": f"https://example.com/{name}",
                  "status": status, "value": "中"},
        )
        assert resp.status_code == 201, resp.text

    _create("Live One", "已上线")
    _create("Pending One", "待审核")
    _create("Pending Two", "待审核")
    page = client.get("/links?status=已上线")
    assert page.status_code == 200
    # Only the live platform's card renders…
    assert "Live One" in page.text
    assert "Pending One" not in page.text
    assert "Pending Two" not in page.text
    # …but the header stat cards still show the global counts.
    def _stat(label):
        m = re.search(
            r'class="cand-stat-num">(\d+)</span>\s*<span class="cand-stat-label">'
            + re.escape(label) + r"</span>",
            page.text,
        )
        assert m, label
        return int(m.group(1))

    assert _stat("已上线") == 1
    assert _stat("待审核") == 2


def test_dashboard_summary_reflects_real_data(client):
    company = _company(client)
    _opportunity(client, company["id"])
    _opportunity(client, company["id"], title="Second inquiry")
    client.post(
        "/api/links",
        json={"name": "Example Directory", "status": "已上线", "value": "中"},
    )

    summary = client.get("/api/dashboard/summary")
    assert summary.status_code == 200
    data = summary.json()
    assert data["kpis"]["companies"] == 1
    assert data["kpis"]["opportunities"] == 2
    assert data["pipeline_by_stage"].get("询盘") == 2
    assert data["links_by_status"].get("已上线") == 1
    assert len(data["recent_opportunities"]) == 2


def test_company_create_via_html_form(client):
    resp = client.post(
        "/companies/new",
        data={"name": "Form Company", "country": "Germany", "type": "Retailer"},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    assert resp.headers["location"].startswith("/companies/")
    page = client.get(resp.headers["location"])
    assert page.status_code == 200
    assert "Form Company" in page.text


def test_all_list_pages_render(client):
    for path in (
        "/companies",
        "/people",
        "/opportunities",
        "/opportunities/board",
        "/quotes",
        "/samples",
        "/tasks",
        "/links",
        "/sourcing",
        "/mail",
        "/documents",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, path
