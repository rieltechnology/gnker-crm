"""Quote PDF generation with ReportLab — formal export quotation.

Layout (A4): letterhead with the GNKER logo + company identity, a
QUOTATION title block, a Bill To customer block, a dark-headed items
table with subtotal/total, a terms block, a signature block, and a
footer (company contacts + Page X of Y) on every page.

Company identity comes from environment settings, never hard-coded:
COMPANY_NAME / COMPANY_EMAIL / COMPANY_PHONE / COMPANY_WEBSITE /
COMPANY_ADDRESS. The fixed copy is English — the PDF goes to overseas
customers. Chinese text can still appear inside product names or
notes; the Docker image installs fonts-wqy-microhei as the CJK
fallback for that. If no CJK font is found the service logs a clear
warning and falls back to Helvetica (in that environment Chinese
glyphs will not render — the warning says so explicitly instead of
failing silently).

No bank details are printed: none have been provided, and none are
invented here. Amounts always come from the database.
"""

import base64
import glob
import logging
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape as _esc

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as _canvas
from reportlab.platypus import (
    Image,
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

# GNKER "G" mark, stored base64 (the snapshot push only accepts UTF-8
# text, so the PNG itself cannot live in the repo). 270x270, ~8.7 KB.
_LOGO_B64_PATH = (
    Path(__file__).resolve().parent.parent
    / "static"
    / "img"
    / "gnker-logo-g.png.b64"
)

INK = colors.HexColor("#1e1b4b")
ACCENT = colors.HexColor("#4f46e5")
MUTED = colors.HexColor("#6b7280")
BORDER = colors.HexColor("#e5e7eb")
LIGHT = colors.HexColor("#f8fafc")
WHITE = colors.white

_logo_bytes: bytes | None = None
_logo_tried = False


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


def _load_logo() -> bytes | None:
    """Decode the bundled logo once; None when the file is missing."""
    global _logo_bytes, _logo_tried
    if _logo_tried:
        return _logo_bytes
    _logo_tried = True
    try:
        _logo_bytes = base64.b64decode(_LOGO_B64_PATH.read_text(encoding="ascii"))
    except Exception:
        logger.warning("GNKER logo not found at %s; PDF letterhead has no logo.", _LOGO_B64_PATH)
        _logo_bytes = None
    return _logo_bytes


def _fmt_money(amount, currency: str) -> str:
    """Money as shown on the PDF. USD — the quote currency — gets a
    $ prefix; any other currency keeps its code."""
    if amount is None:
        return "—"
    if (currency or "USD") == "USD":
        return f"${float(amount):,.2f}"
    return f"{currency} {float(amount):,.2f}"


def _numbered_canvas_factory(settings, font: str):
    """A canvas that stamps a footer (contacts + Page X of Y) on every
    page. The total page count is only known at save time, so pages are
    buffered and the footer is drawn on a second pass."""

    class NumberedCanvas(_canvas.Canvas):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved_pages = []

        def showPage(self):
            self._saved_pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._saved_pages)
            for state in self._saved_pages:
                self.__dict__.update(state)
                self._footer(total)
                _canvas.Canvas.showPage(self)
            _canvas.Canvas.save(self)

        def _footer(self, total: int):
            self.saveState()
            self.setStrokeColor(BORDER)
            self.setLineWidth(0.5)
            self.line(20 * mm, 15 * mm, A4[0] - 20 * mm, 15 * mm)
            self.setFont(font, 8)
            self.setFillColor(MUTED)
            left = settings.company_name
            if settings.company_email:
                left += f"  ·  {settings.company_email}"
            if settings.company_website:
                left += f"  ·  {settings.company_website}"
            self.drawString(20 * mm, 11 * mm, left)
            self.drawRightString(
                A4[0] - 20 * mm, 11 * mm, f"Page {self._pageNumber} of {total}"
            )
            self.restoreState()

    return NumberedCanvas


def build_quote_pdf(
    quote,
    company_name: str,
    person_name: str,
    settings,
    company_country: str = "",
    company_website: str = "",
) -> bytes:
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
        topMargin=16 * mm,
        bottomMargin=18 * mm,
        title=f"Quotation {quote.quote_number}",
    )

    st_title = ParagraphStyle("title", fontName=bold, fontSize=24, leading=28, textColor=INK)
    st_company = ParagraphStyle("company", fontName=bold, fontSize=15, leading=19, textColor=INK)
    st_contact = ParagraphStyle("contact", fontName=font, fontSize=9, leading=13, textColor=MUTED)
    st_h = ParagraphStyle("h", fontName=bold, fontSize=11, leading=15, spaceBefore=12, spaceAfter=6, textColor=INK)
    st_body = ParagraphStyle("body", fontName=font, fontSize=10, leading=14)
    st_small = ParagraphStyle("small", fontName=font, fontSize=9, leading=12, textColor=MUTED)
    st_label = ParagraphStyle("label", fontName=bold, fontSize=9, leading=12, textColor=MUTED)
    st_cell = ParagraphStyle("cell", fontName=font, fontSize=10, leading=13)
    st_cell_b = ParagraphStyle("cellb", fontName=bold, fontSize=10, leading=13)
    st_cell_r = ParagraphStyle("cellr", fontName=font, fontSize=10, leading=13, alignment=2)
    st_cell_rb = ParagraphStyle("cellrb", fontName=bold, fontSize=10, leading=13, alignment=2)
    st_head = ParagraphStyle("head", fontName=bold, fontSize=10, leading=13, textColor=WHITE)
    st_head_r = ParagraphStyle("headr", fontName=bold, fontSize=10, leading=13, textColor=WHITE, alignment=2)

    story = []

    # ---- Letterhead: logo + company identity | QUOTATION title ----
    # Registered (main) address first, then the Shenzhen office line.
    contact_lines = [p for p in (settings.company_address,) if p]
    shenzhen = getattr(settings, "company_shenzhen_address", "")
    if shenzhen:
        contact_lines.append(f"Shenzhen Office: {shenzhen}")
    contact_lines += [
        p
        for p in (
            settings.company_phone,
            settings.company_email,
            settings.company_website,
        )
        if p
    ]
    company_paras = [
        Paragraph(f"{_esc(settings.company_name)}", st_company),
    ] + [Paragraph(_esc(p), st_contact) for p in contact_lines]
    left_cell = []
    logo_bytes = _load_logo()
    if logo_bytes is not None:
        logo = Image(BytesIO(logo_bytes), width=22 * mm, height=22 * mm)
        inner = Table(
            [[logo, company_paras]],
            colWidths=[26 * mm, 82 * mm],
        )
        inner.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]))
        left_cell = [inner]
    else:
        left_cell = company_paras
    title_paras = [
        Paragraph("QUOTATION", st_title),
        Paragraph(f"Quote No. {_esc(quote.quote_number)}", st_body),
        Paragraph(
            f"Quote Date: {quote.created_at.strftime('%Y-%m-%d') if quote.created_at else '—'}",
            st_small,
        ),
    ]
    head = Table(
        [[left_cell, title_paras]],
        colWidths=[108 * mm, 62 * mm],
    )
    head.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ALIGN", (1, 0), (1, 0), "RIGHT"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LINEBELOW", (0, 0), (-1, 0), 1.2, ACCENT),
    ]))
    story.append(head)

    # ---- Bill To + terms summary ----
    bill_lines = [Paragraph(f"<b>{_esc(company_name or '—')}</b>", st_body)]
    if person_name:
        bill_lines.append(Paragraph(f"Attn: {_esc(person_name)}", st_body))
    if company_country:
        bill_lines.append(Paragraph(_esc(company_country), st_body))
    if company_website:
        bill_lines.append(Paragraph(_esc(company_website), st_body))
    terms_rows = [
        [Paragraph("Valid Until", st_label),
         Paragraph(quote.valid_until.isoformat() if quote.valid_until else "—", st_body)],
        [Paragraph("Incoterms", st_label),
         Paragraph(_esc(quote.incoterms) if quote.incoterms else "—", st_body)],
        [Paragraph("MOQ", st_label),
         Paragraph(str(quote.moq) if quote.moq is not None else "—", st_body)],
        [Paragraph("Payment Terms", st_label),
         Paragraph(_esc(quote.payment_terms) if quote.payment_terms else "—", st_body)],
    ]
    terms_table = Table(terms_rows, colWidths=[30 * mm, 46 * mm])
    terms_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))
    bill_to = Table(
        [[[Paragraph("Bill To", st_label)] + bill_lines, terms_table]],
        colWidths=[86 * mm, 84 * mm],
    )
    bill_to.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))
    story.append(Spacer(1, 2 * mm))
    story.append(bill_to)

    # ---- Items table ----
    story.append(Paragraph("Items", st_h))
    lines = list(quote.lines or [])
    rows = [[
        Paragraph("#", st_head),
        Paragraph("Description", st_head),
        Paragraph("Qty", st_head_r),
        Paragraph("Unit Price", st_head_r),
        Paragraph("Amount", st_head_r),
    ]]
    if lines:
        for i, line in enumerate(lines, 1):
            rows.append([
                Paragraph(str(i), st_cell),
                Paragraph(_esc(line.description or "—"), st_cell),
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
    lines_table = Table(rows, colWidths=[10 * mm, 80 * mm, 20 * mm, 30 * mm, 30 * mm], repeatRows=1)
    style_cmds = [
        ("BACKGROUND", (0, 0), (-1, 0), INK),
        ("TEXTCOLOR", (0, 0), (-1, 0), WHITE),
        ("LINEBELOW", (0, 0), (-1, 0), 1, INK),
        ("LINEBELOW", (0, -2), (-1, -2), 0.5, BORDER),
        ("LINEABOVE", (0, -1), (-1, -1), 1, INK),
        ("BACKGROUND", (0, -1), (-1, -1), LIGHT),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]
    for r in range(1, len(rows) - 1):
        if r % 2 == 0:
            style_cmds.append(("BACKGROUND", (0, r), (-1, r), LIGHT))
    lines_table.setStyle(TableStyle(style_cmds))
    story.append(lines_table)

    # ---- Notes ----
    if quote.notes:
        story.append(Paragraph("Notes", st_h))
        story.append(Paragraph(_esc(quote.notes), st_body))

    # ---- Signature ----
    story.append(Spacer(1, 14 * mm))
    sig_inner = Table(
        [
            [Paragraph(f"{_esc(settings.company_name)}", st_body)],
            [Paragraph("", st_body)],
            [Paragraph("Authorized Signature", st_small)],
            [Paragraph("", st_body)],
            [Paragraph("Date", st_small)],
        ],
        colWidths=[70 * mm],
    )
    sig_inner.setStyle(TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 1),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
        ("LINEBELOW", (0, 1), (0, 1), 0.5, INK),
        ("LINEBELOW", (0, 3), (0, 3), 0.5, INK),
    ]))
    sig = Table(
        [[Paragraph("", st_body), sig_inner]],
        colWidths=[100 * mm, 70 * mm],
    )
    sig.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    story.append(sig)

    doc.build(story, canvasmaker=_numbered_canvas_factory(settings, font))
    return buf.getvalue()
