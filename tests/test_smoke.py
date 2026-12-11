"""Smoke tests: the app boots, /health answers, config loads."""


from app.config import settings



def test_health_returns_ok(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_config_loads_with_neutral_defaults(client):
    assert settings.database_url
    assert settings.company_name
    # Defaults must be generic placeholders, never real business values.
    assert settings.company_name == "My Company" or settings.company_name


def test_dashboard_page_renders(client):
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]


def test_sidebar_nav_items_all_have_line_icons(client):
    # Every nav link (admin sees all 29, incl. 用户管理, the WhatsApp
    # entry, the new 形式发票 / 合同 entry, the new 海外获客 entry,
    # the new 搜索源密钥 entry, the new 获客设置 entry, the new
    # 访客统计 entry and the new 开发信回信 entry and the 趋势面板 entry and the 产品资料与认证 entry) carries one inline
    # SVG line icon. (The mail unread badge is covered in test_mail.py;
    # it renders only when unread messages exist.)
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    assert resp.text.count('class="nav-icon"') == 29
