"""Link platform registration account: vault reference only, no password."""


def test_vault_ref_roundtrip_and_status(client):
    resp = client.post("/api/links", json={
        "name": "Vault Dir", "url": "https://example.com/v",
        "site": "csomall.com", "reg_email": "a@example.com",
        "reg_username": "csomall", "vault_ref": "vault:csomall-dir",
        "password": "should-never-store",
    })
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["reg_email"] == "a@example.com"
    assert data["password_status"] == "已存保险库"
    assert "password" not in data
    page = client.get("/links").text
    assert "should-never-store" not in page


def test_no_vault_ref_status_unstored(client):
    resp = client.post("/api/links", json={
        "name": "NoVault Dir", "url": "https://example.com/n",
        "site": "gnker.com",
    })
    assert resp.json()["password_status"] == "未存"
    form = client.get(f"/links/{resp.json()['id']}/edit").text
    assert "外链注册账号" in form
    page = client.get("/links").text
    assert "保险库引用标识" in page
    assert "Secure Vault" in page
