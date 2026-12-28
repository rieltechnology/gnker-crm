"""Workbench rearrangement batch 1 (2026-12-28): entries + guardrails.

1. /settings index (five groups + live status), top 设置 tab points
   there, manual keeps its own entry; orphan pages join the nav
   (segments→customer, candidates/import→acquire, ai-draft/audit-log
   →settings-home 系统 group).
2. Confirm dialogs on bulk/full discard, ICP approve-all, start-all
   sequences, segment delete, Atlas manual pull — with impact counts.
3. Test mail goes to the current user's email, never hardcoded.
4. Candidate cards keep exactly one primary button （通过）.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = (ROOT / "app/templates/base.html").read_text(encoding="utf-8")


def _seed_candidate(db, name, **kw):
    from app.models import AcquisitionCandidate, CandidateStatus

    data = {
        "company_name": name,
        "website": f"https://{name.lower().replace(' ', '')}.example.com",
        "country": "Germany",
        "status": CandidateStatus.PENDING,
        "icp_score": 50,
    }
    data.update(kw)
    cand = AcquisitionCandidate(**data)
    db.add(cand)
    db.commit()
    return cand


# ---- 1. settings home + nav entries ----

def test_settings_tab_points_to_settings_home():
    assert "('settings', '设置', '/settings')" in BASE
    assert "('settings', '设置', '/help')" not in BASE
    # Manual keeps independent entries (sidebar + foot), not admin-only.
    assert BASE.count('href="/help"') >= 2


def test_orphan_pages_in_nav_with_modules():
    assert 'href="/segments" data-module="customer"' in BASE
    assert 'href="/acquisition/candidates" data-module="acquire"' in BASE
    assert 'href="/acquisition/import" data-module="acquire"' in BASE
    assert 'href="/settings" data-module="settings"' in BASE
    # Short-screen current-module mode knows the new active keys.
    assert "'acquisition_candidates': 'acquire'" in BASE
    assert "'acquisition_import': 'acquire'" in BASE
    assert "'segments': 'customer'" in BASE


def test_settings_home_groups_and_status(client):
    resp = client.get("/settings")
    assert resp.status_code == 200
    for group in ["账号与权限", "获客引擎", "报价与费率", "连接与密钥", "系统"]:
        assert group in resp.text
    # Live status summaries on an empty seed.
    assert "价格表为空" in resp.text
    assert "Company Atlas 未连接" in resp.text
    assert "WordPress 同步未配置" in resp.text
    # Orphan settings pages live in the 系统 group here.
    assert 'href="/settings/ai-draft"' in resp.text
    assert 'href="/settings/audit-log"' in resp.text
    assert 'href="/help"' in resp.text
    # Sidebar settings-home item is the active one.
    assert 'href="/settings" data-module="settings" class="nav-item active"' \
        in resp.text


def test_settings_home_non_admin_sees_own_entries(client):
    from app.database import SessionLocal
    from app.models import User, UserRole
    from app.services.passwords import hash_password
    from app.services.sessions import COOKIE_NAME, make_session_cookie

    db = SessionLocal()
    sales = User(email="sales@example.com",
                 password_hash=hash_password("x"), display_name="Sales",
                 role=UserRole.SALES, is_active=True)
    db.add(sales)
    db.commit()
    db.refresh(sales)
    client.cookies.set(COOKIE_NAME, make_session_cookie(sales.id))
    resp = client.get("/settings")
    assert resp.status_code == 200  # not a 403 dead end
    assert "修改我的密码" in resp.text
    assert "用户管理" not in resp.text
    assert "价格表" not in resp.text


def test_candidates_and_import_nav_active(client):
    resp = client.get("/acquisition/candidates")
    assert resp.status_code == 200
    assert ('href="/acquisition/candidates" data-module="acquire" '
            'class="nav-item active"') in resp.text
    resp = client.get("/acquisition/import")
    assert resp.status_code == 200
    assert ('href="/acquisition/import" data-module="acquire" '
            'class="nav-item active"') in resp.text
    resp = client.get("/segments")
    assert resp.status_code == 200
    assert ('href="/segments" data-module="customer" '
            'class="nav-item active"') in resp.text


# ---- 2. confirm dialogs with impact counts ----

def test_candidate_bulk_confirms_show_counts(client):
    from app.database import SessionLocal

    db = SessionLocal()
    _seed_candidate(db, "High One", icp_score=95)
    _seed_candidate(db, "High Two", icp_score=90)
    _seed_candidate(db, "Low Notfit", icp_score=5, ai_fit="not_fit")
    db.close()
    resp = client.get("/acquisition/candidates")
    assert resp.status_code == 200
    # ICP approve-all: 2 high candidates (default threshold 70).
    assert "全部 2 家候选吗" in resp.text
    # Full discard: 1 low not-fit candidate.
    assert "全部 1 家候选吗" in resp.text
    # Bulk discard counts the checked cards in JS.
    assert "confirmBulkReject" in resp.text
    assert "批量丢弃勾选的" in resp.text


def test_dashboard_start_all_confirm_shows_count(client):
    from app.database import SessionLocal
    from app.models import AcquisitionLead, LeadStatus, OutreachSequence
    from app.models import SequenceStatus

    db = SessionLocal()
    lead = AcquisitionLead(company_name="Waiting Ltd",
                           contact_email="a@waiting.example.com",
                           status=LeadStatus.NEW)
    db.add(lead)
    db.flush()
    db.add(OutreachSequence(lead_id=lead.id,
                            status=SequenceStatus.PAUSED, current_step=1))
    db.commit()
    db.close()
    resp = client.get("/acquisition")
    assert resp.status_code == 200
    assert "确定启动全部 1 个待启动序列吗" in resp.text


def test_segment_delete_confirm_shows_count(client):
    from app.database import SessionLocal
    from app.models.engagement import Segment

    db = SessionLocal()
    db.add(Segment(name="德国客户", filters_json='{"country": "Germany"}'))
    db.commit()
    db.close()
    resp = client.get("/segments")
    assert resp.status_code == 200
    assert "确定删除分群「德国客户」吗" in resp.text
    assert "匹配 0 家公司" in resp.text


def test_atlas_pull_confirm_shows_credits(client, monkeypatch):
    from app.services import company_atlas

    monkeypatch.setattr(company_atlas, "is_connected", lambda db: True)
    resp = client.get("/settings/company-atlas")
    assert resp.status_code == 200
    assert f"将花 {company_atlas.PLAN_CREDITS} credits" in resp.text
    assert "confirm(" in resp.text


# ---- 3. test mail recipient = current user ----

def test_no_hardcoded_test_recipient():
    for path in (ROOT / "app").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "TEST_RECIPIENT" not in text, path
    for path in (ROOT / "app/templates").rglob("*.html"):
        text = path.read_text(encoding="utf-8")
        assert "dsarewkopmn@gmail.com" not in text, path


def test_send_test_notice_carries_current_user_email(client, monkeypatch):
    from app.database import SessionLocal
    from app.models import AcquisitionLead, LeadStatus
    from app.services import acquisition as acq

    db = SessionLocal()
    lead = AcquisitionLead(company_name="Notice Ltd",
                           contact_email="a@notice.example.com",
                           status=LeadStatus.NEW)
    db.add(lead)
    db.commit()
    lead_id = lead.id
    db.close()

    seen = {}

    def fake_send(db_, lead_, recipient, send_fn=None):
        seen["recipient"] = recipient
        return {"sent": True, "error": "", "recipient": recipient}

    monkeypatch.setattr(acq, "send_test_email", fake_send)
    resp = client.post(f"/acquisition/{lead_id}/send-test",
                       data={"back": "/acquisition"},
                       follow_redirects=False)
    assert resp.status_code == 303
    # conftest admin is admin@example.com — that is who gets the test.
    assert seen["recipient"] == "admin@example.com"
    assert "test-sent%3Aadmin%40example.com" in resp.headers["location"]


# ---- 4. candidate card: one primary ----

def test_candidate_card_single_primary(client):
    from app.database import SessionLocal

    db = SessionLocal()
    _seed_candidate(db, "Card One", icp_score=88,
                    ai_fit="likely_distributor", ai_score=90)
    db.close()
    resp = client.get("/acquisition/candidates")
    assert resp.status_code == 200
    card_actions = [
        chunk.split("</article>")[0]
        for chunk in resp.text.split('<div class="cand-actions">')[1:]
    ]
    assert card_actions, "no cand-actions rendered"
    for block in card_actions:
        assert block.count("btn-primary") == 1, block
        assert "btn-primary\" type=\"submit\">通过</button>" in block


def test_short_screen_panel_two_col_no_overlap():
    css = (ROOT / "app/static/css/style.css").read_text(encoding="utf-8")
    tail = css[css.index("矮屏概览卡两列恢复"):]
    assert ".sidebar-panel { display:grid;" in tail
    assert "grid-template-columns:1fr 1fr;" in tail
