"""Unified link registration account: one set per site, top of /links."""


def test_unified_account_panel_and_card_badge(client):
    client.post("/api/links", json={
        "name": "Dir A", "url": "https://example.com/a", "site": "csomall.com"})
    client.post("/api/links", json={
        "name": "Dir B", "url": "https://example.com/b", "site": "gnker.com"})
    resp = client.post("/links/account", data={
        "site": "csomall.com", "reg_email": "reg@example.com",
        "reg_username": "csomall", "vault_ref": "vault:csomall-links",
    }, follow_redirects=False)
    assert resp.status_code == 303
    page = client.get("/links?account_site=csomall.com").text
    assert "外链注册账号" in page
    assert "reg@example.com" in page
    assert "密码已存保险库" in page
    # GNKER card has no account yet: its badge stays 未存/未填.
    assert "账号：未填" in page
    assert "密码未存" in page


def test_account_api_upsert_and_password_ignored(client):
    resp = client.put("/api/links/account", json={
        "site": "wagnestco.com", "reg_email": "w@example.com",
        "reg_username": "wagnest", "vault_ref": "vault:wagnest-links",
        "password": "should-never-store",
    })
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["site"] == "wagnestco.com"
    assert data["password_status"] == "已存保险库"
    assert "password" not in data
    got = client.get("/api/links/account?site=wagnestco.com").json()
    assert got["reg_email"] == "w@example.com"
    page = client.get("/links?account_site=wagnestco.com").text
    assert "WagNest" in page
    assert "should-never-store" not in page
    # Update in place, still one row for the site.
    client.put("/api/links/account", json={
        "site": "wagnestco.com", "reg_email": "w2@example.com",
        "reg_username": "wagnest", "vault_ref": ""})
    got = client.get("/api/links/account?site=wagnestco.com").json()
    assert got["reg_email"] == "w2@example.com"
    assert got["password_status"] == "未存"


def test_platform_form_has_no_per_card_account_fields(client):
    resp = client.post("/api/links", json={
        "name": "Dir C", "url": "https://example.com/c", "site": "csomall.com"})
    form = client.get(f"/links/{resp.json()['id']}/edit").text
    assert 'name="reg_email"' not in form
    assert 'name="vault_ref"' not in form
    assert "外链注册账号" in form
