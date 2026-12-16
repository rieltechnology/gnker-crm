"""The in-app user manual renders and is linked from the nav."""


def test_help_page_renders_all_sections(client):
    resp = client.get("/help")
    assert resp.status_code == 200
    for marker in [
        "使用手册",
        "每天怎么用",
        "销售流水线",
        "渠道漏斗",
        "发给客户",
        "自动化一览",
        "常见问题",
    ]:
        assert marker in resp.text, marker


def test_nav_links_to_help(client):
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    assert 'href="/help"' in resp.text
    assert "使用手册" in resp.text
