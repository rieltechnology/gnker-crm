"""Platform export — build marketplace upload files from sourcing items.

Template definitions live in app/data/platform_templates/<platform>.json
(columns, required flags, max lengths, version, source). This module only
reads them; it never hard-codes a platform's columns.

The iron rule lives here too: build_export_file() refuses any item whose
source platform equals the target platform, and allowed_targets() (from
the models) is what the UI offers. Every successful export writes an
ExportLog row per item.

Honesty rules:
- A required column with no value is an error, listed per SKU — the file
  is never generated with silently blank required cells.
- Values are only ever taken from the item, its per-platform price row,
  or what the user typed on the prepare page. Nothing is invented.
- The generated file mirrors the documented template layout, but the
  platforms change columns over time: the file's 说明 sheet and the UI
  both tell the user to compare against a freshly downloaded official
  template before the first upload.
"""

import csv
import io
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font

from app.database import SessionLocal
from app.models import ExportLog, SourcingImage, SourcingItem, SourcingPlatformPrice
from app.models.platform_export import TARGET_PLATFORMS, allowed_targets
from app.services import image_store

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "data" / "platform_templates"

_templates_cache: dict = {}


def apply_batch_defaults(template: dict, batch: dict) -> dict:
    """Fill batch fields from the template's declared defaults when the
    caller left them empty (e.g. Mercado Libre site MLM / listing type
    gold_special, Fruugo VAT 20%). Never overwrites a value the user gave.
    """
    out = dict(batch or {})
    for field in template.get("batch_fields", []):
        if not (out.get(field["key"]) or "").strip():
            out[field["key"]] = field.get("default", "") or ""
    return out


def load_template(platform: str) -> dict:
    """Load (and cache) one platform's template definition."""
    key = platform.strip()
    if key not in TARGET_PLATFORMS:
        raise ValueError(f"未知的导出平台：{platform}")
    if key not in _templates_cache:
        path = TEMPLATE_DIR / f"{key.lower()}.json"
        _templates_cache[key] = json.loads(path.read_text(encoding="utf-8"))
    return _templates_cache[key]


def list_templates() -> list:
    """All exportable platforms with their file format + version."""
    out = []
    for platform in TARGET_PLATFORMS:
        tpl = load_template(platform)
        out.append(
            {
                "platform": platform,
                "platform_cn": tpl.get("platform_cn", platform),
                "format": tpl["format"],
                "version": tpl.get("version", ""),
                "currency": tpl.get("currency", ""),
            }
        )
    return out


# ---- value resolution ----

def _gtin_type(gtin: str) -> str:
    gtin = (gtin or "").strip()
    if not gtin:
        return "CUSTOM"
    if len(gtin) in (8, 12):
        return "UPC"
    if len(gtin) == 13:
        return "EAN"
    return "GTIN"


def _gtin_type_code(gtin: str) -> str:
    gtin = (gtin or "").strip()
    if not gtin:
        return ""
    return {12: "3", 13: "4", 14: "5"}.get(len(gtin), "5")


def _resolve(column: dict, item: SourcingItem, price_row, category: str,
             batch: dict, images: list | None = None):
    """Resolve one cell value. Returns "" when there is nothing to put.

    `images` is the item's resolved image-URL list (rehosted links first);
    when None it falls back to the item's remote image URLs.
    """
    source = column.get("source", "")
    if source.startswith("const:"):
        return source[len("const:"):]
    if source == "category":
        return (item.category or "").strip() or (category or "").strip()
    if source.startswith("batch:"):
        return (batch.get(source[len("batch:"):]) or "").strip()
    if source.startswith("image:"):
        try:
            idx = int(source[len("image:"):])
        except ValueError:
            return ""
        resolved = images if images is not None else (item.images or [])
        return resolved[idx] if 0 <= idx < len(resolved) else ""
    if source.startswith("price:"):
        if price_row is None:
            return ""
        field = source[len("price:"):]
        if field == "price_with_vat":
            # Fruugo: price incl. VAT, from the price row + batch VAT rate.
            if price_row.price is None:
                return ""
            try:
                vat = float(batch.get("vat_rate") or 0)
            except (TypeError, ValueError):
                vat = 0.0
            return round(float(price_row.price) * (1 + vat / 100.0), 2)
        if field == "stock_status":
            qty = price_row.quantity if price_row.quantity is not None else 0
            return "In Stock" if qty > 0 else "Out of Stock"
        value = getattr(price_row, field, None)
        if value is None:
            return ""
        if isinstance(value, Decimal):
            return float(value)
        return value
    if source.startswith("item:"):
        field = source[len("item:"):]
        if field == "gtin_or_custom":
            return (item.gtin or "").strip() or "CUSTOM"
        if field == "gtin_type":
            return _gtin_type(item.gtin)
        if field == "gtin_type_code":
            return _gtin_type_code(item.gtin)
        if field == "brand_or_unbranded":
            return (item.brand or "").strip() or "Unbranded"
        if field == "weight_lb":
            return round(float(item.weight_kg) * 2.20462, 2) if item.weight_kg is not None else ""
        if field == "weight_g":
            return round(float(item.weight_kg) * 1000, 1) if item.weight_kg is not None else ""
        if field.startswith("bullet_"):
            try:
                idx = int(field[len("bullet_"):]) - 1
            except ValueError:
                return ""
            bullets = item.bullets or []
            return bullets[idx] if 0 <= idx < len(bullets) else ""
        value = getattr(item, field, "")
        if value is None:
            return ""
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, float):
            return value
        return str(value).strip()
    return ""


def build_rows(template: dict, items, price_rows: dict, category: str, batch: dict,
               image_urls_map: dict | None = None):
    """Build the data rows for a template.

    items: list of SourcingItem. price_rows: {item_id: SourcingPlatformPrice}.
    Returns (rows, errors, warnings): rows is a list of {header: value};
    errors is a list of human-readable problems ("SKU xxx: 缺少必填项
    <列名>") that block the file; warnings are problems that don't block
    it. A column with `skip_row_if_missing` drops its whole row with a
    warning instead of an error (Fruugo / eMAG EAN), so one GTIN-less
    item no longer blocks a whole batch.
    """
    rows = []
    errors = []
    warnings = []
    for item in items:
        price_row = price_rows.get(item.id)
        images = None
        if image_urls_map is not None:
            images = image_urls_map.get(item.id)
        row = {}
        skipped = False
        for col in template["columns"]:
            value = _resolve(col, item, price_row, category, batch, images)
            if isinstance(value, str) and col.get("truncate"):
                value = value[: int(col["truncate"])]
            row[col["header"]] = value
            if col.get("required") and (value is None or str(value).strip() == ""):
                if col.get("skip_row_if_missing"):
                    warnings.append(
                        f"SKU {item.sku}：缺少必填项「{col['header']}」，整行已跳过"
                    )
                    skipped = True
                    break
                errors.append(f"SKU {item.sku}：缺少必填项「{col['header']}」")
            if isinstance(value, str) and value.strip():
                max_length = col.get("max_length")
                if max_length and len(value) > int(max_length):
                    errors.append(
                        f"SKU {item.sku}：「{col['header']}」超长（{len(value)} 字符，上限 {max_length}）"
                    )
                min_length = col.get("min_length")
                if min_length and len(value.strip()) < int(min_length):
                    errors.append(
                        f"SKU {item.sku}：「{col['header']}」太短（{len(value.strip())} 字符，下限 {min_length}）"
                    )
                list_max_items = col.get("list_max_items")
                if list_max_items:
                    parts = [p.strip() for p in value.split(",") if p.strip()]
                    if len(parts) > int(list_max_items):
                        errors.append(
                            f"SKU {item.sku}：「{col['header']}」太多（{len(parts)} 个，上限 {list_max_items}）"
                        )
                    max_item = col.get("list_max_item_length")
                    if max_item:
                        for part in parts:
                            if len(part) > int(max_item):
                                errors.append(
                                    f"SKU {item.sku}：「{col['header']}」里「{part}」超长（{len(part)} 字符，上限 {max_item}）"
                                )
                                break
        if skipped:
            continue
        rows.append(row)
    return rows, errors, warnings


# ---- file writers ----

def _notes_sheet(wb: Workbook, template: dict) -> None:
    sheet = wb.create_sheet("说明")
    lines = [
        f"本文件由 {template['platform']} 导出模板（版本 {template.get('version', '')}）生成。",
        f"来源：{template.get('source', '')}",
        "上传前请与卖家后台现下载的官方模板对一遍列名——平台会不定期改列。",
        "CRM 只生成文件，不直接往平台上传；缺失项请在 CRM 里补全后再生成。",
    ]
    for note in template.get("notes", []):
        lines.append("· " + note)
    for warning in template.get("warnings", []):
        lines.append("⚠ " + warning)
    for i, line in enumerate(lines, start=1):
        sheet.cell(row=i, column=1, value=line)
    sheet.column_dimensions["A"].width = 140


def write_xlsx(template: dict, rows: list) -> bytes:
    wb = Workbook()
    sheet = wb.active
    sheet.title = template.get("sheet", "Template")
    headers = [c["header"] for c in template["columns"]]
    for j, header in enumerate(headers, start=1):
        cell = sheet.cell(row=1, column=j, value=header)
        cell.font = Font(bold=True)
    for i, row in enumerate(rows, start=2):
        for j, header in enumerate(headers, start=1):
            value = row.get(header, "")
            sheet.cell(row=i, column=j, value="" if value is None else value)
    for j, header in enumerate(headers, start=1):
        sheet.column_dimensions[sheet.cell(row=1, column=j).column_letter].width = min(
            max(len(header) + 4, 14), 40
        )
    _notes_sheet(wb, template)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def write_txt(template: dict, rows: list) -> bytes:
    """Tab-delimited .txt (Amazon flat file style).

    Row 1: headers. Row 2: 必填/选填 markers. Data from row 3. The official
    template has an example row at row 3 and data from row 4; we omit the
    example row and say so in the template notes.
    """
    headers = [c["header"] for c in template["columns"]]
    lines = ["\t".join(headers)]
    markers = ["必填" if c.get("required") else "选填" for c in template["columns"]]
    lines.append("\t".join(markers))
    for row in rows:
        cells = []
        for header in headers:
            value = row.get(header, "")
            text = "" if value is None else str(value)
            cells.append(text.replace("\t", " ").replace("\n", " ").replace("\r", " "))
        lines.append("\t".join(cells))
    return ("\n".join(lines) + "\n").encode("utf-8")


# ---- top-level build ----

def write_csv(template: dict, rows: list) -> bytes:
    """UTF-8 CSV, comma-separated (Fruugo / Allegro / eMAG feed style).

    No BOM — these feeds are machine-read. Excel users import as UTF-8.
    Values are quoted by csv.writer when they contain commas or quotes.
    """
    headers = [c["header"] for c in template["columns"]]
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(
            ["" if row.get(h) is None else row.get(h) for h in headers]
        )
    return buf.getvalue().encode("utf-8")


# ---- top-level build ----

def check_same_platform(items, target_platform: str) -> list:
    """Items that may NOT go to this target (the iron rule).

    Returns the offending items: source platform == target platform.
    """
    return [i for i in items if (i.source_platform or "").strip() == target_platform]


def build_export_file(db, items, target_platform: str, category: str, batch: dict,
                      created_by_id: int | None = None):
    """Validate + build an export file.

    Returns (filename, media_type, data, blocked, errors, warnings):
    - blocked: items refused by the iron rule (never in the file).
    - errors: missing-required / over-length problems; when non-empty no
      file is produced (data is None).
    - warnings: problems that don't block the file (skipped rows, image
      fallbacks, template warnings); surfaced on the prepare page and
      in the 说明 sheet of xlsx files.
    Successful exports write one ExportLog row per item.
    """
    template = load_template(target_platform)
    batch = dict(batch or {})
    batch.setdefault("today", datetime.now().strftime("%Y-%m-%d"))
    batch = apply_batch_defaults(template, batch)
    blocked = check_same_platform(items, target_platform)
    allowed = [i for i in items if i not in blocked]
    if not allowed:
        return None, None, None, blocked, ["所选商品全部来自该目标平台，按规则不能导出"], []
    price_rows = {}
    for item in allowed:
        row = (
            db.query(SourcingPlatformPrice)
            .filter(
                SourcingPlatformPrice.sourcing_item_id == item.id,
                SourcingPlatformPrice.platform == target_platform,
            )
            .first()
        )
        price_rows[item.id] = row
    # Resolve image URLs once (rehosted links first, remote fallback).
    image_urls_map = {}
    warnings = []
    for item in allowed:
        urls, image_warnings = image_store.export_image_urls(
            db, item, target_platform
        )
        image_urls_map[item.id] = urls
        warnings.extend(image_warnings)
    rows, errors, skip_warnings = build_rows(
        template, allowed, price_rows, category, batch, image_urls_map
    )
    warnings.extend(skip_warnings)
    if errors:
        return None, None, None, blocked, errors, warnings
    if not rows:
        return (
            None,
            None,
            None,
            blocked,
            ["所选商品都缺少必填项，已全部跳过，未生成文件"],
            warnings,
        )
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    if template["format"] == "xlsx":
        data = write_xlsx(template, rows)
        filename = f"{target_platform}_upload_{stamp}.xlsx"
        media_type = (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
    elif template["format"] == "csv":
        data = write_csv(template, rows)
        filename = f"{target_platform}_upload_{stamp}.csv"
        media_type = "text/csv"
    else:
        data = write_txt(template, rows)
        filename = f"{target_platform}_upload_{stamp}.txt"
        media_type = "text/tab-separated-values"
    for item in allowed:
        db.add(
            ExportLog(
                sourcing_item_id=item.id,
                sku=item.sku,
                source_platform=item.source_platform or "",
                target_platform=target_platform,
                file_format=template["format"],
                created_by_id=created_by_id,
            )
        )
    db.commit()
    return filename, media_type, data, blocked, [], warnings


def get_price_row(db, item_id: int, platform: str):
    return (
        db.query(SourcingPlatformPrice)
        .filter(
            SourcingPlatformPrice.sourcing_item_id == item_id,
            SourcingPlatformPrice.platform == platform,
        )
        .first()
    )
