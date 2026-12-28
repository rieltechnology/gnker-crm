"""Functional commercial batch routes (2026-12-23).

Bulk actions, notification center, saved views, reply-template
library, CSV import wizard, undo, preferences (dark mode/columns),
company merge, activity log, SLA board, backup status, API docs.
Every query runs under site + ownership loader criteria; exports and
deletes stay admin-only.
"""

import csv
import io
import json
import os
from datetime import datetime, timedelta
from urllib.parse import quote as urlquote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, CustomerTag, Opportunity, Person, User
from app.models.audit import AuditLog
from app.models.functional import (
    Notification, ReplyTemplate, SavedView, UserPreference,
)
from app.rendering import templates
from app.routers.common import page_ctx, paginate_query
from app.services.auth import get_admin_user, get_current_user
from app.services.functional import (
    apply_undo, kind_label, make_undo, notify, scan_notifications,
)
from app.services.permissions import log_audit, owner_visible

router = APIRouter(tags=["functional"])

ENTITIES = {"companies": Company, "people": Person, "opportunities": Opportunity}


def _user(request):
    return getattr(request.state, "user", None)


def _back(url, msg="", undo=""):
    sep = "&" if "?" in url else "?"
    if msg:
        url += f"{sep}msg={urlquote(msg)}"
        sep = "&"
    if undo:
        url += f"{sep}undo={undo}"
    return RedirectResponse(url=url, status_code=303)


# ---------------------------------------------------------------- bulk
@router.post("/bulk/{entity}")
def bulk_action(entity: str, request: Request, action: str = Form(...),
                ids: list[int] = Form(default=[]), tag: str = Form(""),
                owner_user_id: str = Form(""), next: str = Form(""),
                db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    model = ENTITIES.get(entity)
    back = next if next.startswith("/") else f"/{entity}"
    if model is None or not ids:
        return _back(back, "没有选中记录")
    # Loader criteria: sales only ever touch own + pool rows.
    rows = db.query(model).filter(model.id.in_(ids)).all()
    if not rows:
        return _back(back, "选中记录不可见或不存在")
    if action == "tag":
        name = tag.strip()[:50]
        if not name or entity == "opportunities":
            return _back(back, "标签为空或商机不支持打标签")
        created = []
        for row in rows:
            key = {"company_id": row.id} if entity == "companies" else {"person_id": row.id}
            exists = db.query(CustomerTag).filter_by(name=name, **key).first()
            if not exists:
                t = CustomerTag(name=name, **key)
                db.add(t)
                db.flush()
                created.append(t.id)
        db.commit()
        token = make_undo(db, user, "bulk_tag", {"tag_ids": created},
                          f"已给 {len(rows)} 条打标签「{name}」")
        log_audit(db, user, "bulk_tag", entity, None, f"{name} x{len(rows)}")
        return _back(back, f"已给 {len(rows)} 条打标签「{name}」", token)
    if action == "assign":
        if not user.is_manager_or_admin:
            return JSONResponse({"detail": "主管/老板才能批量分配"}, status_code=403)
        try:
            target = int(owner_user_id) if owner_user_id else None
        except ValueError:
            target = None
        previous = {str(r.id): r.owner_user_id for r in rows}
        for row in rows:
            row.owner_user_id = target
        db.commit()
        if target and target != user.id:
            notify(db, target, "assignment", f"有 {len(rows)} 条记录分配给你",
                   entity, back, dedupe_key=f"bulk-assign:{entity}:{rows[0].id}:{datetime.utcnow().date()}")
        token = make_undo(db, user, "bulk_assign",
                          {"entity": entity, "previous": previous},
                          f"已分配 {len(rows)} 条")
        log_audit(db, user, "bulk_assign", entity, None, f"->{target} x{len(rows)}")
        return _back(back, f"已分配 {len(rows)} 条", token)
    if action == "export":
        if not user.is_admin:
            return JSONResponse({"detail": "导出仅老板"}, status_code=403)
        cols = _export_columns(entity)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([c[0] for c in cols])
        for row in rows:
            writer.writerow([getattr(row, c[1], "") or "" for c in cols])
        log_audit(db, user, "bulk_export", entity, None, f"x{len(rows)}")
        return Response(
            content="﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition":
                     f'attachment; filename="{entity}-selected.csv"'})
    if action == "delete":
        if not user.is_admin:
            return JSONResponse({"detail": "删除仅老板"}, status_code=403)
        now = datetime.utcnow()
        for row in rows:
            row.deleted_at = now
        db.commit()
        token = make_undo(db, user, "soft_delete",
                          {"entity": entity, "ids": [r.id for r in rows]},
                          f"已删除 {len(rows)} 条")
        log_audit(db, user, "bulk_delete", entity, None, f"x{len(rows)}")
        return _back(back, f"已删除 {len(rows)} 条", token)
    return _back(back, "未知操作")


def _export_columns(entity):
    return {
        "companies": [("公司", "name"), ("国家", "country"), ("类型", "type"),
                      ("来源", "source"), ("网址", "website"), ("备注", "notes")],
        "people": [("姓名", "name"), ("邮箱", "email"), ("电话", "phone"),
                   ("职位", "title")],
        "opportunities": [("商机", "title"), ("币种", "currency"),
                          ("金额", "amount"), ("来源", "source")],
    }[entity]


@router.post("/undo/{token}")
def undo(token: str, request: Request, db: Session = Depends(get_db),
         user: User = Depends(get_current_user)):
    label = apply_undo(db, user, token)
    if label is None:
        return JSONResponse({"ok": False, "detail": "撤销已过期或无效"}, status_code=410)
    return {"ok": True, "label": label}


# ---------------------------------------------------------- notifications
@router.get("/api/notifications")
def notifications_api(request: Request, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    scan_notifications(db, user)
    rows = (db.query(Notification).filter(Notification.user_id == user.id)
            .order_by(Notification.id.desc()).limit(30).all())
    unread = (db.query(Notification)
              .filter(Notification.user_id == user.id,
                      Notification.is_read == False)  # noqa: E712
              .count())
    total = (db.query(Notification)
             .filter(Notification.user_id == user.id).count())
    return {"unread": unread, "total": total, "shown": len(rows),
            "items": [
        {"id": n.id, "kind": kind_label(n.kind), "kind_key": n.kind,
         "kind_label": kind_label(n.kind),
         "title": n.title, "body": n.body,
         "url": n.url, "is_read": n.is_read,
         # Stored naive UTC; display Asia/Shanghai.
         "created_at": (n.created_at + timedelta(hours=8)).strftime("%m-%d %H:%M")
         if n.created_at else ""}
        for n in rows]}


@router.post("/api/notifications/read")
def notifications_read(request: Request, id: int = Form(0),
                       db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    q = db.query(Notification).filter(Notification.user_id == user.id)
    if id:
        q = q.filter(Notification.id == id)
    for n in q.all():
        n.is_read = True
        n.read_at = datetime.utcnow()
    db.commit()
    return {"ok": True}


@router.get("/notifications")
def notifications_page(request: Request, db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    scan_notifications(db, user)
    pagination = paginate_query(
        db.query(Notification).filter(Notification.user_id == user.id)
        .order_by(Notification.id.desc()), request)
    rows = pagination.items
    for row in rows:
        row.kind_label = kind_label(row.kind)
    return templates.TemplateResponse(
        request, "functional/notifications.html",
        page_ctx(request, "notifications", notifications=rows,
                 pagination=pagination))


# ------------------------------------------------------------ saved views
@router.get("/api/saved-views")
def saved_views_api(page: str = "", db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    rows = (db.query(SavedView).filter(SavedView.page == page)
            .filter((SavedView.user_id == user.id) | (SavedView.is_shared == True))  # noqa: E712
            .order_by(SavedView.id).all())
    return {"items": [{"id": v.id, "name": v.name, "query": v.query,
                       "shared": v.is_shared, "mine": v.user_id == user.id}
                      for v in rows]}


@router.post("/saved-views")
def saved_view_create(page: str = Form(...), name: str = Form(...),
                      query: str = Form(""), shared: str = Form(""),
                      db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    if name.strip():
        db.add(SavedView(user_id=user.id, page=page[:40], name=name.strip()[:120],
                         query=query[:1000],
                         is_shared=bool(shared) and user.is_manager_or_admin))
        db.commit()
    return _back(f"/{page}", "视图已保存")


@router.post("/saved-views/{view_id}/delete")
def saved_view_delete(view_id: int, page: str = Form("companies"),
                      db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    row = db.get(SavedView, view_id)
    if row and (row.user_id == user.id or user.is_admin):
        db.delete(row)
        db.commit()
    return _back(f"/{page}", "视图已删除")


# -------------------------------------------------------- reply templates
@router.get("/reply-templates")
def reply_templates_page(request: Request, db: Session = Depends(get_db)):
    from app.services import funnel

    funnel.ensure_builtin_templates(db)
    rows = db.query(ReplyTemplate).order_by(ReplyTemplate.category,
                                            ReplyTemplate.name).all()
    return templates.TemplateResponse(
        request, "functional/reply_templates.html",
        page_ctx(request, "reply_templates", templates_list=rows))


@router.post("/reply-templates")
def reply_template_create(name: str = Form(...), category: str = Form(""),
                          channel: str = Form("all"), body: str = Form(...),
                          db: Session = Depends(get_db),
                          user: User = Depends(get_current_user)):
    if name.strip() and body.strip():
        db.add(ReplyTemplate(name=name.strip()[:120], category=category.strip()[:60],
                             channel=channel[:30], body=body, created_by=user.id))
        db.commit()
    return _back("/reply-templates", "模板已保存")


@router.post("/reply-templates/{tid}/delete")
def reply_template_delete(tid: int, db: Session = Depends(get_db),
                          user: User = Depends(get_current_user)):
    row = db.get(ReplyTemplate, tid)
    if row and (user.is_manager_or_admin or row.created_by == user.id):
        db.delete(row)
        db.commit()
    return _back("/reply-templates", "模板已删除")


@router.get("/api/reply-templates")
def reply_templates_api(channel: str = "all", db: Session = Depends(get_db)):
    from app.services import funnel

    funnel.ensure_builtin_templates(db)
    rows = (db.query(ReplyTemplate)
            .filter(ReplyTemplate.channel.in_(["all", channel]))
            .order_by(ReplyTemplate.name).all())
    return {"items": [{"id": t.id, "name": t.name, "category": t.category,
                       "body": t.body, "is_builtin": bool(t.is_builtin)}
                      for t in rows]}


@router.post("/reply-templates/restore-builtin")
def reply_templates_restore(db: Session = Depends(get_db),
                            user: User = Depends(get_current_user)):
    from app.services import funnel

    created = funnel.ensure_builtin_templates(db, force=True)
    return _back("/reply-templates", f"内置模板已恢复（新增 {created} 条）")


# ------------------------------------------------------------ CSV import
IMPORT_FIELDS = {
    "companies": [("name", "公司名*"), ("country", "国家"), ("type", "类型"),
                  ("source", "来源"), ("website", "网址"), ("notes", "备注")],
    "people": [("name", "姓名*"), ("email", "邮箱"), ("phone", "电话"),
               ("title", "职位"), ("company_name", "公司名")],
}


@router.get("/import")
def import_page(request: Request):
    return templates.TemplateResponse(
        request, "functional/import.html",
        page_ctx(request, "import", fields=IMPORT_FIELDS, preview=None))


@router.post("/import/preview")
async def import_preview(request: Request, entity: str = Form("companies"),
                         file: UploadFile = File(...),
                         db: Session = Depends(get_db),
                         admin: User = Depends(get_admin_user)):
    raw = (await file.read()).decode("utf-8-sig", errors="replace")
    rows = list(csv.reader(io.StringIO(raw)))
    headers = rows[0] if rows else []
    data = rows[1:501]
    fields = IMPORT_FIELDS.get(entity, IMPORT_FIELDS["companies"])
    guess = {}
    for key, label in fields:
        for i, h in enumerate(headers):
            if h.strip().lower() in (key, label.rstrip("*")):
                guess[key] = i
    return templates.TemplateResponse(
        request, "functional/import.html",
        page_ctx(request, "import", fields=IMPORT_FIELDS,
                 preview={"entity": entity, "headers": headers,
                          "rows": data[:10], "total": len(data),
                          "guess": guess, "raw": raw[:200000]}))


@router.post("/import/execute")
async def import_execute(request: Request, db: Session = Depends(get_db),
                         admin: User = Depends(get_admin_user)):
    form = await request.form()
    entity = str(form.get("entity") or "companies")
    raw = str(form.get("raw") or "")
    rows = list(csv.reader(io.StringIO(raw)))
    if len(rows) < 2:
        return _back("/import", "没有可导入的行")
    mapping = {}
    for key, _label in IMPORT_FIELDS.get(entity, []):
        val = form.get(f"map_{key}")
        if val not in (None, ""):
            mapping[key] = int(val)
    created = skipped = 0
    reasons = []
    for row in rows[1:]:
        def cell(key):
            i = mapping.get(key)
            return row[i].strip() if i is not None and i < len(row) else ""
        name = cell("name")
        if not name:
            skipped += 1
            continue
        if entity == "companies":
            if db.query(Company).filter(Company.name == name).first():
                skipped += 1
                reasons.append(f"重复公司：{name}")
                continue
            db.add(Company(name=name, country=cell("country"), type=cell("type"),
                           source=cell("source") or "CSV导入",
                           website=cell("website"), notes=cell("notes")))
            db.flush()
            created += 1
        else:
            email = cell("email")
            if email and db.query(Person).filter(Person.email == email).first():
                skipped += 1
                reasons.append(f"重复邮箱：{email}")
                continue
            company_name = cell("company_name")
            company = (db.query(Company).filter(Company.name == company_name).first()
                       if company_name else None)
            if company is None:
                company = Company(name=company_name or "未知公司（CSV导入）",
                                  source="CSV导入")
                db.add(company)
                db.flush()
            db.add(Person(company_id=company.id, name=name, email=email,
                          phone=cell("phone"), title=cell("title")))
            db.flush()
            created += 1
    db.commit()
    log_audit(db, admin, "csv_import", entity, None,
              f"created={created} skipped={skipped}")
    return templates.TemplateResponse(
        request, "functional/import.html",
        page_ctx(request, "import", fields=IMPORT_FIELDS, preview=None,
                 result={"created": created, "skipped": skipped,
                         "reasons": reasons[:20]}))


@router.get("/export/{entity}.csv")
def export_csv(entity: str, cols: str = "", ids: str = "",
               db: Session = Depends(get_db),
               admin: User = Depends(get_admin_user)):
    model = ENTITIES.get(entity)
    if model is None:
        return JSONResponse({"detail": "unknown entity"}, status_code=404)
    all_cols = _export_columns(entity)
    wanted = [c.strip() for c in cols.split(",") if c.strip()]
    chosen = [c for c in all_cols if not wanted or c[1] in wanted] or all_cols
    q = db.query(model)
    if ids:
        q = q.filter(model.id.in_([int(x) for x in ids.split(",") if x.isdigit()]))
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([c[0] for c in chosen])
    for row in q.order_by(model.id).limit(5000).all():
        writer.writerow([getattr(row, c[1], "") or "" for c in chosen])
    log_audit(db, admin, "export_csv", entity, None, cols)
    return Response(content="﻿" + buf.getvalue(),
                    media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition":
                             f'attachment; filename="{entity}.csv"'})


# ------------------------------------------------------------- preferences
@router.post("/api/preferences")
async def preferences_save(request: Request, db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)):
    payload = await request.json()
    pref = db.query(UserPreference).filter(UserPreference.user_id == user.id).first()
    if pref is None:
        pref = UserPreference(user_id=user.id)
        db.add(pref)
    if payload.get("theme") in ("light", "dark"):
        pref.theme = payload["theme"]
    if isinstance(payload.get("columns"), dict):
        pref.columns_json = json.dumps(payload["columns"])
    if payload.get("onboarded"):
        pref.onboarded = True
    db.commit()
    return {"ok": True, "theme": pref.theme}


@router.get("/api/preferences")
def preferences_get(db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    pref = db.query(UserPreference).filter(UserPreference.user_id == user.id).first()
    if pref is None:
        return {"theme": "light", "columns": {}, "onboarded": False}
    return {"theme": pref.theme,
            "columns": json.loads(pref.columns_json or "{}"),
            "onboarded": pref.onboarded}


# ------------------------------------------------------------------ merge
@router.post("/companies/{target_id}/merge")
def company_merge(target_id: int, source_id: int = Form(...),
                  db: Session = Depends(get_db),
                  admin: User = Depends(get_admin_user)):
    """Merge source company into target: move people/opportunities/
    notes/tags, fill blank fields, soft-delete source. Admin only."""
    target = db.get(Company, target_id)
    source = db.get(Company, source_id)
    if not target or not source or target.id == source.id:
        return _back("/companies", "合并对象无效")
    from app.models import Note
    for person in db.query(Person).filter(Person.company_id == source.id).all():
        person.company_id = target.id
    for opp in db.query(Opportunity).filter(Opportunity.company_id == source.id).all():
        opp.company_id = target.id
    for note in db.query(Note).filter(Note.company_id == source.id).all():
        note.company_id = target.id
    for tag in db.query(CustomerTag).filter(CustomerTag.company_id == source.id).all():
        if db.query(CustomerTag).filter_by(company_id=target.id, name=tag.name).first():
            db.delete(tag)
        else:
            tag.company_id = target.id
    for field in ("website", "country", "type", "source", "notes"):
        if not getattr(target, field) and getattr(source, field):
            setattr(target, field, getattr(source, field))
    source.deleted_at = datetime.utcnow()
    db.commit()
    log_audit(db, admin, "company_merge", "companies", target.id,
              f"merged {source.id} {source.name}")
    return _back(f"/companies/{target.id}", f"已合并「{source.name}」")


# ------------------------------------------------------ activity / SLA etc
@router.get("/activity")
def activity_page(request: Request, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    q = db.query(AuditLog).order_by(AuditLog.id.desc())
    if not user.is_manager_or_admin:
        q = q.filter(AuditLog.actor_user_id == user.id)
    pagination = paginate_query(q, request)
    rows = pagination.items
    return templates.TemplateResponse(
        request, "functional/activity.html",
        page_ctx(request, "activity", logs=rows, pagination=pagination))


@router.get("/sla")
def sla_page(request: Request, db: Session = Depends(get_db)):
    """SLA board: conversations waiting >4h / >24h, stale opps."""
    from app.models import (MessengerConversation, WebChatConversation,
                            WhatsappConversation)
    now = datetime.utcnow()
    waiting = []
    for model, label, url in (
            (WhatsappConversation, "WhatsApp", "/whatsapp"),
            (MessengerConversation, "Messenger", "/messenger"),
            (WebChatConversation, "网站聊天", "/web-chat")):
        for conv in db.query(model).all():
            last_in = getattr(conv, "last_inbound_at", None) or getattr(
                conv, "last_visitor_at", None)
            last_out = getattr(conv, "last_outbound_at", None)
            status = getattr(conv, "status", "") or getattr(conv, "mgmt_status", "")
            if not last_in or status == "done":
                continue
            if last_out and last_out >= last_in:
                continue
            hours = (now - last_in).total_seconds() / 3600
            waiting.append({"channel": label, "url": url, "hours": round(hours, 1),
                            "level": "超时24h" if hours > 24 else
                                     ("超时4h" if hours > 4 else "正常"),
                            "since": last_in})
    waiting.sort(key=lambda w: -w["hours"])
    stale = (db.query(Opportunity)
             .filter(Opportunity.updated_at < now - timedelta(days=14))
             .order_by(Opportunity.updated_at).limit(50).all())
    stale = [o for o in stale if o.stage.value not in ("成交", "丢单")]
    return templates.TemplateResponse(
        request, "functional/sla.html",
        page_ctx(request, "sla", waiting=waiting, stale=stale))


@router.get("/settings/backup-status")
def backup_status_page(request: Request, db: Session = Depends(get_db),
                       admin: User = Depends(get_admin_user)):
    """Backup status: newest files in the backup dir if visible from
    the app container; honest 'not visible' otherwise."""
    candidates = [os.environ.get("BACKUP_DIR", ""), "/opt/gnker-crm/backups",
                  "/backups"]
    files = []
    for path in candidates:
        if path and os.path.isdir(path):
            for name in sorted(os.listdir(path), reverse=True)[:20]:
                full = os.path.join(path, name)
                if os.path.isfile(full):
                    st = os.stat(full)
                    files.append({"name": name, "size": st.st_size,
                                  "mtime": datetime.fromtimestamp(st.st_mtime)})
            break
    counts = {"companies": db.query(Company).count(),
              "people": db.query(Person).count(),
              "opportunities": db.query(Opportunity).count()}
    return templates.TemplateResponse(
        request, "functional/backup_status.html",
        page_ctx(request, "backup_status", files=files, counts=counts))


@router.get("/api-docs")
def api_docs_page(request: Request):
    return templates.TemplateResponse(
        request, "functional/api_docs.html", page_ctx(request, "api_docs"))


@router.post("/companies/{company_id}/notes/{note_id}/pin")
def note_pin(company_id: int, note_id: int, db: Session = Depends(get_db),
             user: User = Depends(get_current_user)):
    from app.models import Note
    note = db.get(Note, note_id)
    company = db.get(Company, company_id)
    if note and company and owner_visible(company, user):
        note.pinned = not note.pinned
        db.commit()
    return _back(f"/companies/{company_id}", "置顶状态已更新")


@router.get("/api/staff")
def staff_api(db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    rows = (db.query(User).filter(User.is_active == True)  # noqa: E712
            .order_by(User.id).all())
    return {"items": [{"id": u.id, "name": u.display_name or u.email,
                       "role": u.role_label} for u in rows]}


# ------------------------------------------------------------- swipe / kb
@router.post("/swipe/{channel}/{ref}/{action}")
def swipe_action(channel: str, ref: str, action: str,
                 db: Session = Depends(get_db),
                 user: User = Depends(get_current_user)):
    """Mobile swipe / keyboard e: read-done or assign-to-me.
    ref: mail message id | web_chat conv id |
    whatsapp account_id:wa_id | messenger account_id:psid."""
    from app.models import (Message, MessengerConversation, MessengerMessage,
                            WebChatConversation, WebChatMessage,
                            WhatsappConversation, WhatsappMessage)
    if channel == "mail" and ref.isdigit():
        msg = db.get(Message, int(ref))
        if msg is None:
            return JSONResponse({"ok": False}, status_code=404)
        if action == "read":
            msg.is_read = True
            db.commit()
        return {"ok": True}
    conv = None
    if channel == "web_chat" and ref.isdigit():
        conv = db.get(WebChatConversation, int(ref))
        if conv and owner_visible(conv, user):
            if action == "read":
                conv.mgmt_status = "done"
                for m in db.query(WebChatMessage).filter(
                        WebChatMessage.conversation_id == conv.id).all():
                    m.is_read = True
            elif action == "assign":
                conv.assigned_user_id = user.id
            db.commit()
            return {"ok": True}
    if channel in ("whatsapp", "messenger") and ":" in ref:
        account_id, peer = ref.split(":", 1)
        model = WhatsappConversation if channel == "whatsapp" else MessengerConversation
        key = model.wa_id if channel == "whatsapp" else model.psid
        conv = (db.query(model).filter(model.account_id == int(account_id),
                                       key == peer).first())
        if conv and owner_visible(conv, user):
            if action == "read":
                conv.status = "done"
                if channel == "whatsapp":
                    for m in db.query(WhatsappMessage).filter(
                            WhatsappMessage.account_id == conv.account_id,
                            WhatsappMessage.wa_id == conv.wa_id).all():
                        m.is_read = True
                else:
                    conv.unread_count = 0
                    for m in db.query(MessengerMessage).filter(
                            MessengerMessage.conversation_id == conv.id).all():
                        m.is_read = True
            elif action == "assign":
                conv.assigned_user_id = user.id
            db.commit()
            return {"ok": True}
    return JSONResponse({"ok": False}, status_code=404)
