"""Excel import/export (openpyxl, pure Python).

Exports are .xlsx downloads. Company import reads a .xlsx file, validates
each row and reports what happened — bad rows never enter the database
silently, and duplicate company names are skipped and reported, never
silently overwritten.
"""

from fastapi import APIRouter, Depends, File, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, Opportunity, Person, SourcingItem
from app.rendering import templates
from app.routers.common import page_ctx
from app.services.auth import get_admin_user
from app.services.permissions import log_audit
from app.services import excel as excel_service

router = APIRouter(tags=["exports"])

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAX_IMPORT_BYTES = 5 * 1024 * 1024  # 5MB import cap


def _xlsx_response(data: bytes, filename: str) -> Response:
    return Response(
        content=data,
        media_type=XLSX,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/companies/export.xlsx")
def export_companies(db: Session = Depends(get_db), admin=Depends(get_admin_user)):
    log_audit(db, admin, "export", "company")
    companies = db.query(Company).order_by(Company.name.asc()).all()
    pairs = []
    for company in companies:
        person = (
            db.query(Person)
            .filter(Person.company_id == company.id)
            .order_by(Person.id.asc())
            .first()
        )
        pairs.append((company, person))
    return _xlsx_response(
        excel_service.companies_workbook(pairs), "companies.xlsx"
    )


@router.get("/companies/import-template.xlsx")
def import_template():
    return _xlsx_response(
        excel_service.companies_template_workbook(), "companies-template.xlsx"
    )


@router.post("/companies/import")
async def import_companies(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    admin=Depends(get_admin_user),
):
    filename = (file.filename or "").lower()
    if not filename.endswith(".xlsx"):
        return templates.TemplateResponse(
            request,
            "companies/import_result.html",
            page_ctx(
                request,
                "companies",
                created=[],
                skipped=[],
                errors=[{"row": "—", "reason": "只接受 .xlsx 文件"}],
                total_rows=0,
            ),
            status_code=400,
        )
    data = await file.read(MAX_IMPORT_BYTES + 1)
    if len(data) > MAX_IMPORT_BYTES:
        return templates.TemplateResponse(
            request,
            "companies/import_result.html",
            page_ctx(
                request,
                "companies",
                created=[],
                skipped=[],
                errors=[{"row": "—", "reason": "文件超过 5MB 上限，请拆分后再导入"}],
                total_rows=0,
            ),
            status_code=400,
        )
    rows, file_error = excel_service.parse_company_import(data)
    if file_error:
        return templates.TemplateResponse(
            request,
            "companies/import_result.html",
            page_ctx(
                request,
                "companies",
                created=[],
                skipped=[],
                errors=[{"row": "—", "reason": file_error}],
                total_rows=0,
            ),
            status_code=400,
        )

    existing = {
        (c.name or "").strip().lower()
        for c in db.query(Company).all()
    }
    seen: set[str] = set()
    created, skipped, errors = [], [], []
    for row in rows:
        info = row["data"]
        if row["error"]:
            errors.append({"row": row["row"], "reason": row["error"]})
            continue
        key = info["name"].strip().lower()
        if key in existing or key in seen:
            skipped.append(
                {"row": row["row"], "name": info["name"], "reason": "公司已存在，跳过"}
            )
            continue
        seen.add(key)
        company = Company(
            name=info["name"],
            type=info["type"],
            country=info["country"],
            website=info["website"],
            notes=info["notes"],
        )
        db.add(company)
        db.flush()
        if info["email"] or info["phone"]:
            db.add(
                Person(
                    company_id=company.id,
                    name="主联系人",
                    email=info["email"],
                    phone=info["phone"],
                )
            )
        created.append({"row": row["row"], "name": info["name"]})
    db.commit()
    return templates.TemplateResponse(
        request,
        "companies/import_result.html",
        page_ctx(
            request,
            "companies",
            created=created,
            skipped=skipped,
            errors=errors,
            total_rows=len(rows),
        ),
    )


@router.get("/opportunities/export.xlsx")
def export_opportunities(db: Session = Depends(get_db), admin=Depends(get_admin_user)):
    log_audit(db, admin, "export", "opportunity")
    opps = db.query(Opportunity).order_by(Opportunity.id.desc()).all()
    companies = {c.id: c.name for c in db.query(Company).all()}
    pairs = [(opp, companies.get(opp.company_id, "")) for opp in opps]
    return _xlsx_response(
        excel_service.opportunities_workbook(pairs), "opportunities.xlsx"
    )


@router.get("/sourcing/export.xlsx")
def export_sourcing(db: Session = Depends(get_db), admin=Depends(get_admin_user)):
    log_audit(db, admin, "export", "sourcing")
    items = db.query(SourcingItem).order_by(SourcingItem.id.desc()).all()
    return _xlsx_response(
        excel_service.sourcing_workbook(items), "sourcing.xlsx"
    )
