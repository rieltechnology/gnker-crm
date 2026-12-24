"""产品库规格列缩短：两行截断+悬停全文，编辑操作不被挤出。"""


def test_products_list_spec_truncated_with_title(client):
    from app.database import SessionLocal
    from app.models import Product

    db = SessionLocal()
    long_spec = "Wireless presentation remote, " * 20
    db.add(Product(name="K400 Long", sku="K400L", category="演示遥控器",
                   spec=long_spec, unit="pc", currency="USD"))
    db.commit()
    db.close()

    r = client.get("/products")
    assert r.status_code == 200
    assert 'class="spec-cell"' in r.text
    assert f'title="{long_spec}"' in r.text
    assert "编辑" in r.text and "资料与认证" in r.text
    assert 'class="table products-table"' in r.text


def test_spec_column_css():
    css = open("app/static/css/style.css", encoding="utf-8").read()
    assert ".products-table .spec-cell { max-width: 260px; }" in css
    assert "-webkit-line-clamp: 2" in css


def test_links_grid(client):
    r = client.get("/links")
    assert r.status_code == 200
    css = open("app/static/css/style.css", encoding="utf-8").read()
    assert ".link-grid { display: grid;" in css
    assert "grid-template-columns: 1fr" in css


def test_links_card_url_horizontal_ellipsis():
    css = open("app/static/css/style.css", encoding="utf-8").read()
    assert ".link-card-head { display: flex; flex-direction: column;" in css
    assert ".link-grid .cand-url {" in css
    assert "white-space: nowrap; overflow: hidden; text-overflow: ellipsis;" in css
    assert "word-break: normal;" in css
