from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / "app/static/css/style.css").read_text()
BASE = (ROOT / "app/templates/base.html").read_text()

def test_ydisks_tokens():
    assert "Ydisks" in CSS
    assert "#062544" in CSS and "#e9f1fa" in CSS
    assert ".topbar.module-bar" in CSS.split("Ydisks")[1]
    assert "nav-item-strong" in CSS.split("Ydisks")[1]

def test_nav_modules_kept():
    assert BASE.count('class="nav-item') == 53  # +候选/导入/分群/设置首页 (batch1)
    assert BASE.count('class="nav-group') == 8
    for href in ["/mail","/whatsapp","/messenger","/web-chat","/internal-chat",
                 "/today","/companies","/opportunities/board","/acquisition",
                 "/products","/reports","/help"]:
        assert f'href="{href}"' in BASE

def test_console_splitters_kept():
    assert "console-splitter" in CSS
    assert "console--list-collapsed" in CSS

def test_ydisks_v2_matches_wagnest_panel():
    v2 = CSS.split("Ydisks v2")[1]
    for token in ["#1677FF", "#123A6D", "#08203F", "#F0F7FF", "#D6E8FF",
                  "border-radius:20px", "0 10px 28px rgba(30,80,150,.09)",
                  "width:248px", "height:37px", "#9FC3EE"]:
        assert token in v2, token
