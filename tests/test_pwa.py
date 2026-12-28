"""PWA installability: manifest, icons, service worker, head tags."""
import json


def test_manifest_valid(client):
    resp = client.get("/static/manifest.webmanifest")
    assert resp.status_code == 200
    data = json.loads(resp.text)
    assert data["name"] == "GNKER 工作台"
    assert data["display"] == "standalone"
    assert data["theme_color"] == "#0a2138"
    assert data["start_url"] == "/today"  # batch2: single home
    sizes = {icon["sizes"] for icon in data["icons"]}
    assert {"192x192", "512x512"} <= sizes


def test_pwa_icons_are_png(client):
    for size in (192, 512):
        resp = client.get(f"/brand/icon-{size}.png")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("image/png")
        assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert client.get("/brand/icon-999.png").status_code == 404


def test_service_worker_root_scope_and_shell_only(client):
    resp = client.get("/sw.js")
    assert resp.status_code == 200
    assert "javascript" in resp.headers["content-type"]
    assert resp.headers.get("service-worker-allowed") == "/"
    # shell-only cache: manifest + icons, no page/API caching
    assert "manifest.webmanifest" in resp.text
    assert "/api/" not in resp.text


def test_head_tags_on_login_and_workbench(client):
    for path in ("/login", "/web-chat"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert 'rel="manifest"' in resp.text
        assert "apple-mobile-web-app-capable" in resp.text
        assert 'rel="apple-touch-icon"' in resp.text
        assert 'name="theme-color" content="#0a2138"' in resp.text
