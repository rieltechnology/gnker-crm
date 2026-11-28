"""Quote PDF generation with ReportLab.

Builds a branded quotation PDF from a Quote record: company header (from
environment settings, never hard-coded), quote number, customer, dates,
line items, totals, terms and a signature block. The fixed copy is
English — the PDF goes to overseas customers. Chinese text can still
appear inside product names or notes; the Docker image installs
fonts-wqy-microhei as the CJK fallback for that. If no CJK font is
found the service logs a clear warning and falls back to Helvetica (in
that environment Chinese glyphs will not render — the warning says so
explicitly instead of failing silently).
"""

import glob
import logging
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

logger = logging.getLogger(__name__)

_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/wqy-microhei/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy-microhei/wqy-microhei.ttc",
]

FONT_NAME = "CJK"
FONT_BOLD = "CJK-Bold"


def _find_cjk_font() -> str | None:
    for path in _FONT_CANDIDATES:
        try:
            with open(path, "rb"):
                return path
        except OSError:
            continue
    for path in glob.glob("/usr/share/fonts/**/wqy-microhei.ttc", recursive=True):
        return path
    return None


def _register_fonts() -> str:
    """Register the CJK font; return the base font name to use.

    Returns FONT_NAME when a CJK font was registered, else "Helvetica".
    The fallback is logged loudly: Chinese text will not render with
    Helvetica, so a missing font must never pass unnoticed.
    """
    try:
        pdfmetrics.getFont(FONT_NAME)
        return FONT_NAME
    except KeyError:
        pass
    path = _find_cjk_font()
    if path is None:
        logger.warning(
            "No CJK font found (looked for wqy-microhei). Quote PDFs will "
            "fall back to Helvetica and Chinese text will NOT render "
            "correctly. Install fonts-wqy-microhei in the image."
        )
        return "Helvetica"
    try:
        pdfmetrics.registerFont(TTFont(FONT_NAME, path, subfontIndex=0))
        pdfmetrics.registerFont(TTFont(FONT_BOLD, path, subfontIndex=0))
        pdfmetrics.registerFontFamily(FONT_NAME, normal=FONT_NAME, bold=FONT_BOLD)
    except Exception:
        logger.warning("Failed to register CJK font at %s; using Helvetica.", path)
        return "Helvetica"
    return FONT_NAME


def _fmt_money(amount, currency: str) -> str:
    """Money as shown on the PDF. USD — the quote currency — gets a
    $ prefix; any other currency keeps its code."""
    if amount is None:
        return "—"
    if (currency or "USD") == "USD":
        return f"${float(amount):,.2f}"
    return f"{currency} {float(amount):,.2f}"


def build_quote_pdf(quote, company_name: str, person_name: str, settings) -> bytes:
    """Render the quote PDF. `quote` must have lines/opportunity loaded.

    Amounts always come from the database; nothing is invented here.
    """
    font = _register_fonts()
    bold = FONT_BOLD if font == FONT_NAME else "Helvetica-Bold"

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=20 * mm,
        rightMargin=20 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title=f"Quotation {quote.quote_number}",
    )

    st_title = ParagraphStyle("title", fontName=bold, fontSize=20, leading=26)
    st_h = ParagraphStyle("h", fontName=bold, fontSize=13, leading=17, spaceBefore=10, spaceAfter=6)
    st_body = ParagraphStyle("body", fontName=font, fontSize=11, leading=15)
    st_small = ParagraphStyle("small", fontName=font, fontSize=10, leading=14)
    st_cell = ParagraphStyle("cell", fontName=font, fontSize=10, leading=13)
    st_cell_b = ParagraphStyle("cellb", fontName=bold, fontSize=10, leading=13)
    st_cell_r = ParagraphStyle("cellr", fontName=font, fontSize=10, leading=13, alignment=2)
    st_cell_rb = ParagraphStyle("cellrb", fontName=bold, fontSize=10, leading=13, alignment=2)

    story = []
    story.append(Paragraph("QUOTATION", st_title))
    story.append(Spacer(1, 4 * mm))
    header_rows = [
        [Paragraph(f"<b>{settings.company_name}</b>", st_body)],
    ]
    contact = " · ".join(
        part
        for part in (settings.company_phone, settings.company_email, settings.company_website)
        if part
    )
    if contact:
        header_rows.append([Paragraph(contact, st_small)])
    header_table = Table(header_rows, colWidths=[170 * mm])
    header_table.setStyle(TableStyle([("LINEBELOW", (0, -1), (-1, -1), 1, colors.HexColor("#4f46e5"))]))
    story.append(header_table)

    story.append(Paragraph("Quote Information", st_h))
    info = [
        [Paragraph("Quote No.", st_cell_b), Paragraph(quote.quote_number, st_cell),
         Paragraph("Quote Date", st_cell_b),
         Paragraph(quote.created_at.strftime("%Y-%m-%d") if quote.created_at else "—", st_cell)],
        [Paragraph("Customer", st_cell_b), Paragraph(company_name or "—", st_cell),
         Paragraph("Contact", st_cell_b), Paragraph(person_name or "—", st_cell)],
        [Paragraph("Valid Until", st_cell_b),
         Paragraph(quote.valid_until.isoformat() if quote.valid_until else "—", st_cell),
         Paragraph("Incoterms", st_cell_b), Paragraph(quote.incoterms or "—", st_cell)],
        [Paragraph("MOQ", st_cell_b),
         Paragraph(str(quote.moq) if quote.moq is not None else "—", st_cell),
         Paragraph("Payment Terms", st_cell_b), Paragraph(quote.payment_terms or "—", st_cell)],
    ]
    info_table = Table(info, colWidths=[24 * mm, 61 * mm, 24 * mm, 61 * mm])
    info_table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#e5e7eb")),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#f8fafc")),
        ("BACKGROUND", (2, 0), (2, -1), colors.HexColor("#f8fafc")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(info_table)

    story.append(Paragraph("Quote Details", st_h))
    lines = list(quote.lines or [])
    rows = [[
        Paragraph("#", st_cell_b),
        Paragraph("Description", st_cell_b),
        Paragraph("Qty", st_cell_rb),
        Paragraph("Unit Price", st_cell_rb),
        Paragraph("Amount", st_cell_rb),
    ]]
    if lines:
        for i, line in enumerate(lines, 1):
            rows.append([
                Paragraph(str(i), st_cell),
                Paragraph(line.description or "—", st_cell),
                Paragraph(str(line.quantity), st_cell_r),
                Paragraph(_fmt_money(line.unit_price, quote.currency), st_cell_r),
                Paragraph(_fmt_money(line.amount, quote.currency), st_cell_r),
            ])
    else:
        rows.append([
            Paragraph("1", st_cell),
            Paragraph("Quote Amount", st_cell),
            Paragraph("1", st_cell_r),
            Paragraph(_fmt_money(quote.amount, quote.currency), st_cell_r),
            Paragraph(_fmt_money(quote.amount, quote.currency), st_cell_r),
        ])
    total = quote.total
    rows.append([
        Paragraph("", st_cell),
        Paragraph("<b>Total</b>", st_cell),
        Paragraph("", st_cell),
        Paragraph("", st_cell),
        Paragraph(f"<b>{_fmt_money(total, quote.currency)}</b>", st_cell_rb),
    ])
    lines_table = Table(rows, colWidths=[10 * mm, 80 * mm, 20 * mm, 30 * mm, 30 * mm])
    lines_table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#e5e7eb")),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef2ff")),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#f8fafc")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(lines_table)

    if quote.notes:
        story.append(Paragraph("Notes", st_h))
        story.append(Paragraph(quote.notes, st_body))

    story.append(Spacer(1, 10 * mm))
    story.append(Paragraph(f"{settings.company_name}", st_body))
    if settings.company_email:
        story.append(Paragraph(settings.company_email, st_small))
    if settings.company_phone:
        story.append(Paragraph(settings.company_phone, st_small))

    doc.build(story)
    return buf.getvalue()
