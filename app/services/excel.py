"""Excel import/export with openpyxl (pure Python, no external service).

Exports are plain .xlsx workbooks built in memory. Imports read a .xlsx
file, validate each row and report per-row results — bad rows never enter
the database silently.
"""

from io import BytesIO

from openpyxl import Workbook, load_workbook

from app.services.security_guards import sanitize_spreadsheet_row

COMPANY_HEADERS = ["公司名", "类型", "国家", "网站", "邮箱", "电话", "备注"]
OPPORTUNITY_HEADERS = ["商机", "公司", "阶段", "金额", "货币", "预计成交日", "备注"]
SOURCING_HEADERS = [
    "SKU", "标题", "来源平台", "来源链接", "来源售价", "来源货币",
    "最优货源平台", "最优货源链接", "货源价格", "货源货币",
    "采购成本价", "成本货币", "状态", "备注",
]


def _workbook(rows: list[list], headers: list[str]) -> bytes:
    wb = Workbook()
    ws = wb.active
    # Formula-injection guard: =/+/-/@-leading strings become text.
    ws.append(sanitize_spreadsheet_row(headers))
    for row in rows:
        ws.append(sanitize_spreadsheet_row(row))
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def companies_workbook(companies_with_people: list[tuple]) -> bytes:
    """Rows are (company, primary_person_or_None)."""
    rows = []
    for company, person in companies_with_people:
        rows.append([
            company.name,
            company.type or "",
            company.country or "",
            company.website or "",
            person.email if person else "",
            person.phone if person else "",
            company.notes or "",
        ])
    return _workbook(rows, COMPANY_HEADERS)


def companies_template_workbook() -> bytes:
    return _workbook([], COMPANY_HEADERS)


def opportunities_workbook(opps_with_company: list[tuple]) -> bytes:
    rows = []
    for opp, company_name in opps_with_company:
        rows.append([
            opp.title,
            company_name or "",
            opp.stage.value,
            float(opp.amount) if opp.amount is not None else "",
            opp.currency or "",
            opp.expected_close_date.isoformat() if opp.expected_close_date else "",
            opp.notes or "",
        ])
    return _workbook(rows, OPPORTUNITY_HEADERS)


def sourcing_workbook(items) -> bytes:
    rows = []
    for item in items:
        rows.append([
            item.sku,
            item.title or "",
            item.source_platform or "",
            item.source_url or "",
            float(item.source_price) if item.source_price is not None else "",
            item.source_currency or "",
            item.supplier_platform or "",
            item.supplier_url or "",
            float(item.supplier_price) if item.supplier_price is not None else "",
            item.supplier_currency or "",
            float(item.cost_price) if item.cost_price is not None else "",
            item.cost_currency or "",
            item.status.value,
            item.notes or "",
        ])
    return _workbook(rows, SOURCING_HEADERS)


def parse_company_import(data: bytes):
    """Parse an uploaded .xlsx into (rows, file_error).

    Each row is {"row": line_no, "data": {...}, "error": str | None}.
    Column order follows COMPANY_HEADERS; the first row is the header and
    is skipped (its content is not validated — column order is fixed).
    """
    try:
        wb = load_workbook(BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        return [], f"无法读取 Excel 文件：{exc}"
    ws = wb.active
    rows = []
    for i, values in enumerate(ws.iter_rows(values_only=True), start=1):
        if i == 1:
            continue  # header row
        if values is None or all(v is None or str(v).strip() == "" for v in values):
            continue
        vals = list(values) + [""] * (len(COMPANY_HEADERS) - len(values))
        name = str(vals[0]).strip() if vals[0] is not None else ""
        error = None
        if not name:
            error = "公司名为空"
        data_row = {
            "name": name,
            "type": str(vals[1]).strip() if vals[1] is not None else "",
            "country": str(vals[2]).strip() if vals[2] is not None else "",
            "website": str(vals[3]).strip() if vals[3] is not None else "",
            "email": str(vals[4]).strip() if vals[4] is not None else "",
            "phone": str(vals[5]).strip() if vals[5] is not None else "",
            "notes": str(vals[6]).strip() if vals[6] is not None else "",
        }
        rows.append({"row": i, "data": data_row, "error": error})
    return rows, None
