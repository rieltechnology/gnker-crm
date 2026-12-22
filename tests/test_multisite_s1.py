"""S1 multi-site foundation: isolation, switcher, stamping."""

from app.database import SessionLocal
from app.models import Company, User, UserRole, WhatsappAccount
from app.models.site import Site, UserSite
from app.services.passwords import hash_password
from app.services.sessions import COOKIE_NAME, make_session_cookie
from app.services.whatsapp_sync import get_or_create_conversation


def _seed_two_sites():
    db = SessionLocal()
    db.add(Site(id=1, name="GNKER", brand_name="GNKER", domain="www.gnker.com"))
    db.add(Site(id=2, name="TestB2B", brand_name="TestB2B", domain="example.com"))
    db.add(Company(name="GNKER Customer GmbH", country="Germany", site_id=1))
    c2 = Company(name="OtherSite Customer Ltd", country="France", site_id=2)
    db.add(c2)
    member = User(email="member@example.com",
                  password_hash=hash_password("member-password"),
                  display_name="Member", role=UserRole.MEMBER, is_active=True)
    db.add(member)
    db.commit()
    db.refresh(c2); db.refresh(member)
    db.add(UserSite(user_id=member.id, site_id=1))
    db.commit()
    ids = (c2.id, member.id)
    db.close()
    return ids


def _as_member(client, member_id, site=None):
    client.cookies.set(COOKIE_NAME, make_session_cookie(member_id))
    if site is not None:
        client.cookies.set("gnker_site", str(site))
    return client


def test_member_list_isolation(client):
    _seed_two_sites()
    _, member_id = _seed_ids()
    _as_member(client, member_id)
    r = client.get("/companies")
    assert r.status_code == 200
    assert "GNKER Customer" in r.text
    assert "OtherSite Customer" not in r.text


def _seed_ids():
    db = SessionLocal()
    c2 = db.query(Company).filter(Company.site_id == 2).first()
    member = db.query(User).filter(User.email == "member@example.com").first()
    ids = (c2.id, member.id)
    db.close()
    return ids


def test_member_search_and_today_isolation(client):
    _seed_two_sites()
    _, member_id = _seed_ids()
    _as_member(client, member_id)
    r = client.get("/search", params={"q": "OtherSite"})
    assert "OtherSite Customer" not in r.text
    r = client.get("/today")
    assert r.status_code == 200
    assert "OtherSite Customer" not in r.text


def test_cross_site_detail_blocked_for_member(client):
    _seed_two_sites()
    c2_id, member_id = _seed_ids()
    _as_member(client, member_id)
    r = client.get(f"/companies/{c2_id}", follow_redirects=False)
    assert r.status_code in (303, 403, 404)
    if r.status_code == 200:
        assert "OtherSite Customer" not in r.text


def test_member_cannot_switch_to_ungranted_site(client):
    _seed_two_sites()
    _, member_id = _seed_ids()
    _as_member(client, member_id)
    r = client.post("/site/switch", data={"site_id": "2", "next": "/companies"},
                    follow_redirects=False)
    assert "gnker_site=2" not in r.headers.get("set-cookie", "")
    r = client.get("/companies")
    assert "OtherSite Customer" not in r.text


def test_admin_all_sites_and_switcher(client):
    _seed_two_sites()
    r = client.get("/companies")
    assert "site-switcher" in r.text  # two sites accessible to admin
    assert "全部站点" in r.text
    assert "GNKER Customer" in r.text
    assert "OtherSite Customer" not in r.text  # default current = GNKER
    client.cookies.set("gnker_site", "all")
    r = client.get("/companies")
    assert "GNKER Customer" in r.text and "OtherSite Customer" in r.text
    client.cookies.set("gnker_site", "2")
    r = client.get("/companies")
    assert "OtherSite Customer" in r.text and "GNKER Customer" not in r.text


def test_single_site_no_switcher(client):
    db = SessionLocal()
    db.add(Company(name="Solo Customer", site_id=1))
    db.commit(); db.close()
    r = client.get("/companies")
    assert r.status_code == 200
    assert "Solo Customer" in r.text
    assert "site-switcher" not in r.text


def test_channel_stamping_whatsapp(client):
    _seed_two_sites()
    db = SessionLocal()
    acct = WhatsappAccount(name="Site2 WA", phone_number="123",
                           phone_number_id="pnid-site2", site_id=2)
    db.add(acct); db.commit(); db.refresh(acct)
    conv = get_or_create_conversation(db, acct.id, "4915112345678")
    assert conv.site_id == 2
    db.close()


def test_new_record_stamped_current_site(client):
    _seed_two_sites()
    client.cookies.set("gnker_site", "2")
    r = client.post("/companies/new", data={"name": "Stamped Co"},
                    follow_redirects=False)
    assert r.status_code in (200, 303)
    db = SessionLocal()
    row = db.query(Company).filter(Company.name == "Stamped Co").first()
    assert row is not None and row.site_id == 2
    db.close()
