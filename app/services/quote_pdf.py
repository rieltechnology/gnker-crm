"""Dual-template quote PDF generation with ReportLab (A4 portrait).

Two switchable templates, selected per quote (``quote.template``):

* **Template A — standard B2B bulk/wholesale**, hard business style:
  dark navy #1B365D, charcoal body #2C3E50, light-grey header rows
  #F4F6F9, fine borders #D8E0E8, high information density, regular grid.
* **Template B — light customisation / small order / sample**, refined
  brand style: charcoal #1F1F1F, warm-grey accent #6B7280, NO vertical
  table lines, only very fine horizontal dividers #E5E7EB, generous
  whitespace, product visuals + customisation details.

Global rules (both templates):

* Seller info is fixed from the COMPANY_* environment settings, never
  hard-coded and never per-quote editable. The footer carries only
  ``Quote No. <n> | <company name>`` plus ``Page X of Y`` — the seller
  contact block is NOT repeated at the page bottom.
* Dates are ``DD MMM YYYY`` (e.g. 28 Nov 2026). Empty optional fields
  hide the ENTIRE row — never a "—" or an empty placeholder. All
  quantities / prices / subtotals / totals are right-aligned with
  thousands separators and 2 decimals (e.g. $12,450.00).
* Pagination: the items table repeats its header on every page; single
  rows, the cost-summary area and the signature block keep together and
  never split across pages; the signature block stays with the last
  terms clause, never orphaned alone on the last page.
* NO amount in words ("SAY TOTAL") in either template.
* Template A only renders a ``Bank Details / Payment Instructions``
  block, and only when BANK_* is configured; template B never renders
  bank info. Bank values come from the server environment only — they
  are never logged, never written to any file by this module, and local
  tests must use clearly-fake placeholder values.
* The company e-seal (transparent PNG, stored base64 in the repo like
  the logo) is burned into ONE raster block with the ``Issued By`` line
  and a quote-number watermark in both templates once configured; the
  clean seal original is never embedded in the PDF, and when the file
  is missing the PDF renders a clean signature line only, never a blank
  placeholder box. The seal path is config-driven (COMPANY_SEAL_PATH
  env var, the bundled .b64 file is the default) so it can be swapped
  without code changes. The seal belongs to the issuer — it is never
  put on the buyer side.
* Product images come from the product / line items only (``line.image``:
  local path, uploads-relative path, data URI or URL). Images are never
  fabricated; a line with no image gets a minimal grey placeholder box,
  and when the whole order has no images the Image column is hidden and
  its width goes to the description column.

Company identity comes from environment settings, never hard-coded:
COMPANY_NAME / COMPANY_EMAIL / COMPANY_PHONE / COMPANY_WEBSITE /
COMPANY_ADDRESS / COMPANY_SHENZHEN_ADDRESS. The fixed copy is English
— the PDF goes to overseas customers. Chinese text can still appear
inside product names or notes; the Docker image installs
fonts-wqy-microhei as the CJK fallback for that. If no CJK font is
found the service logs a clear warning and falls back to Helvetica (in
that environment Chinese glyphs will not render — the warning says so
explicitly instead of failing silently).
"""

import base64
import glob
import logging
import re
import urllib.request
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape as _esc

from PIL import Image as PilImage, ImageDraw, ImageFont

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as _canvas
from reportlab.platypus import (
    Flowable,
    Image,
    KeepTogether,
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

# Real GNKER header wordmark (deep-navy G + GNKER + A RIELTECH BRAND,
# from gnker.com wp-content/uploads/2026/12/gnker-logo-header.png),
# stored base64 (snapshot push only accepts UTF-8 text). Source
# 2523x704, stored 900x251 quantized PNG. Aspect 2523:704 — always
# scale proportionally, never stretch.
LOGO_ASPECT = 704 / 2523
_LOGO_B64_PATH = (
    Path(__file__).resolve().parent.parent
    / "static"
    / "img"
    / "gnker-logo-header.png.b64"
)

# Company e-seal (chop), stored base64 the same way. Transparent PNG,
# 1600x1600. Redrawn from the company-chop photo; see
# gnker-deploy/gnker-crm/seal-prep/seal-compare.png for the side-by-side
# verification against the photo.
_SEAL_B64_PATH = (
    Path(__file__).resolve().parent.parent
    / "static"
    / "img"
    / "company-seal.png.b64"
)

# --- Template palettes ---
_A = {
    "primary": colors.HexColor("#1B365D"),
    "body": colors.HexColor("#2C3E50"),
    "muted": colors.HexColor("#6B7280"),
    "border": colors.HexColor("#D8E0E8"),
    "light": colors.HexColor("#F4F6F9"),
    "header_bg": colors.HexColor("#1B365D"),
    "header_text": colors.white,
    "divider": colors.HexColor("#D8E0E8"),
}
_B = {
    "primary": colors.HexColor("#1F1F1F"),
    "body": colors.HexColor("#374151"),
    "muted": colors.HexColor("#6B7280"),
    "border": colors.HexColor("#E5E7EB"),
    "light": colors.HexColor("#F9FAFB"),
    "header_bg": None,  # no filled header row; bold text + divider only
    "header_text": colors.HexColor("#1F1F1F"),
    "divider": colors.HexColor("#E5E7EB"),
}

WHITE = colors.white

# Default terms, exact English text. ``**...**`` becomes bold.
# Clause 1 of each template refers to "the specified Valid Until date".
_TERMS_A = [
    "**Validity**: Prices are valid until the specified Valid Until date "
    "and are subject to re-confirmation thereafter based on raw material "
    "and exchange rate fluctuations.",
    "**Taxes & Duties**: All prices are quoted under the stated "
    "Incoterms. Destination import duties, VAT, and customs clearance "
    "fees are borne by the buyer unless explicitly quoted as DDP.",
    "**Lead Time**: Production lead time commences upon receipt of "
    "deposit and final written confirmation of all specifications/"
    "packaging.",
    "**Packing & Inspection**: Standard export carton packing applies. "
    "Pre-shipment inspection is welcomed prior to balance payment.",
    "**Order Confirmation**: This quotation is for reference only; a "
    "formal Proforma Invoice (PI) or Sales Contract will be issued upon "
    "order confirmation.",
]
_TERMS_B = [
    "**Validity**: This quotation is valid until the specified Valid "
    "Until date.",
    "**Customization & Proofing**: Production begins after final "
    "artwork/specification approval and payment confirmation. Minor color "
    "or dimensional variations within industry tolerance are acceptable.",
    "**Shipping & Duties**: Estimated freight is based on current "
    "courier/express rates and subject to actual packed weight/volume. "
    "Destination customs duties and taxes are the recipient's "
    "responsibility unless quoted as DDP.",
    "**Order Confirmation**: A formal Proforma Invoice (PI) will be "
    "issued once you confirm this quotation.",
]

_logo_bytes: bytes | None = None
_logo_tried = False
_seal_bytes: bytes | None = None
_seal_tried = False


def _find_cjk_font() -> str | None:
    """Locate a CJK font file. ``CJK_FONT_PATH`` (env) wins — it lets a
    dev box point at a downloaded wqy-microhei without touching code.
    Otherwise the server's wqy-microhei, then a Noto Sans CJK glob."""
    import os

    override = os.environ.get("CJK_FONT_PATH")
    if override:
        try:
            with open(override, "rb"):
                return override
        except OSError:
            pass
    for path in _FONT_CANDIDATES:
        try:
            with open(path, "rb"):
                return path
        except OSError:
            continue
    # Fallback for environments without wqy-microhei (e.g. a dev VM).
    # NOTE: ReportLab's TTFont only supports TrueType (glyf) outlines.
    # The Noto Sans CJK .ttc files use PostScript (CFF) outlines, so
    # registration of this fallback FAILS and _register_fonts falls
    # back to Helvetica (Chinese glyphs are then dropped, not rendered).
    # A dev box that needs real Chinese rendering should set
    # CJK_FONT_PATH to a TrueType-outlined CJK font (e.g. wqy-microhei).
    for path in glob.glob(
        "/usr/share/fonts/**/NotoSansCJK-Regular.ttc", recursive=True
    ):
        return path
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


def _load_seal(settings=None) -> bytes | None:
    """Decode the company e-seal once; None when the file is missing.

    The path comes from settings (COMPANY_SEAL_PATH env var); when it is
    empty the bundled ``company-seal.png.b64`` is used. A custom path
    may point at a .b64 file or a raw PNG. A custom path that cannot be
    read falls back to the bundled seal. The value is never logged.
    """
    global _seal_bytes, _seal_tried
    if _seal_tried:
        return _seal_bytes
    _seal_tried = True
    custom = ""
    if settings is not None:
        custom = (getattr(settings, "company_seal_path", "") or "").strip()
    try:
        if custom:
            try:
                raw = Path(custom).read_bytes()
                candidate = base64.b64decode(raw) if custom.endswith(".b64") else raw
            except Exception:
                logger.warning("Company seal not readable at the configured path; using the bundled seal.")
                candidate = base64.b64decode(_SEAL_B64_PATH.read_text(encoding="ascii"))
        else:
            candidate = base64.b64decode(_SEAL_B64_PATH.read_text(encoding="ascii"))
        if not candidate.startswith(b"\x89PNG"):
            logger.warning("Company seal file is not a PNG; rendering signature lines without a seal.")
            _seal_bytes = None
        else:
            _seal_bytes = candidate
    except Exception:
        logger.warning("Company seal not found; PDF signature blocks have no seal.")
        _seal_bytes = None
    return _seal_bytes


# Bold TTFs for the composite seal block, in preference order. DejaVu
# Sans Bold is closest to Helvetica Bold; the server image installs
# fonts-dejavu-core for it, and wqy-microhei (the CJK font the PDF
# already uses) is the fallback when no Latin bold font is present.
_SEAL_TEXT_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/wqy-microhei/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy-microhei/wqy-microhei.ttc",
]


def _seal_text_font(size_px):
    """A bold TTF at the requested pixel size for the seal block."""
    for path in _SEAL_TEXT_FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size_px, index=0)
        except Exception:
            continue
    for pattern in ("/usr/share/fonts/**/DejaVuSans-Bold.ttf", "/usr/share/fonts/**/NotoSans-Bold.ttf"):
        for path in glob.glob(pattern, recursive=True):
            try:
                return ImageFont.truetype(path, size_px)
            except Exception:
                continue
    logger.warning("No bold TTF found for the seal block; using PIL default font.")
    return ImageFont.load_default()


def _sealed_issued_by_png(quote_number, seal_bytes, company_name, col_width_mm, line_rgb=(27, 54, 93), dpi=200, prefix="Issued By: "):
    """Burn the Issued By line + e-seal + quote-number watermark into ONE raster image.

    ``prefix`` is the label before the company name ("Issued By: " on
    quotations; the sales contract passes "Seller: "). The watermark
    text is the document number passed as ``quote_number`` (a PI or
    contract number when reused for those documents).

    White canvas, ``col_width_mm`` wide and ~30 mm tall (28 mm seal +
    margin) at ~200 DPI. The company-name line is drawn first, then the
    transparent seal is pasted centred over it with the seal's centre on
    the text, and finally the quote number is watermarked diagonally
    across the seal area in light grey at low opacity.

    Only this composite is embedded in the PDF: the clean seal original
    never appears as its own image, and a screenshot cropped around the
    chop carries the company name and the quote number with it. This
    deters casual screenshot reuse and PDF-tool extraction of a clean
    chop; it is not absolute protection — a screenshot still shows the
    chop, just never a clean, reusable one.
    """
    scale = dpi / 25.4  # px per mm
    width_px = round(col_width_mm * scale)
    height_px = round(30 * scale)
    seal_px = round(28 * scale)
    img = PilImage.new("RGB", (width_px, height_px), "white")
    draw = ImageDraw.Draw(img)

    # 1. Company-name line, bold ~10 pt; shrink it (never below 7 pt)
    # if it is wider than the block.
    text = f"{prefix}{company_name}"
    min_px = round(7 * dpi / 72)
    font_px = round(10 * dpi / 72)
    font = _seal_text_font(font_px)
    while font_px > min_px and draw.textlength(text, font=font) > width_px:
        font_px = max(min_px, font_px - 1)
        font = _seal_text_font(font_px)
    bbox = draw.textbbox((0, 0), text, font=font)
    text_h = bbox[3] - bbox[1]
    seal_top = (height_px - seal_px) // 2
    seal_cy = seal_top + seal_px // 2
    text_y = seal_cy - text_h // 2 - bbox[1]
    draw.text((0, text_y), text, font=font, fill=(0, 0, 0))

    # 2. The seal, centred over the text.
    seal = PilImage.open(BytesIO(seal_bytes)).convert("RGBA")
    seal = seal.resize((seal_px, seal_px), PilImage.LANCZOS)
    img.paste(seal, ((width_px - seal_px) // 2, seal_top), seal)

    # 3. Quote-number watermark, diagonal across the seal area.
    wm = PilImage.new("RGBA", (width_px, height_px), (0, 0, 0, 0))
    wm_draw = ImageDraw.Draw(wm)
    wm_font = _seal_text_font(round(15 * dpi / 72))
    wm_text = quote_number or ""
    if wm_text:
        wm_bbox = wm_draw.textbbox((0, 0), wm_text, font=wm_font)
        wm_w = wm_bbox[2] - wm_bbox[0]
        wm_h = wm_bbox[3] - wm_bbox[1]
        wm_draw.text(
            ((width_px - wm_w) // 2 - wm_bbox[0], seal_cy - wm_h // 2 - wm_bbox[1]),
            wm_text,
            font=wm_font,
            fill=(110, 110, 110, 90),
        )
        wm = wm.rotate(-20, resample=PilImage.BICUBIC, center=(width_px // 2, seal_cy))
        img.paste(wm, (0, 0), wm)

    # 4. The signature line under the seal, as before.
    line_y = height_px - round(2 * scale)
    draw.line([(0, line_y), (width_px, line_y)], fill=line_rgb, width=1)

    buf = BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _fmt_money(amount, currency: str) -> str:
    """Money as shown on the PDF: thousands separators + 2 decimals.

    USD gets a $ prefix; any other currency keeps its code. None renders
    as an empty string — callers hide the row/cell instead of printing a
    placeholder (the old "—" fallback is gone by design).
    """
    if amount is None:
        return ""
    if (currency or "USD") == "USD":
        return f"${float(amount):,.2f}"
    return f"{currency} {float(amount):,.2f}"


def _fmt_date(value) -> str:
    """A date/datetime as ``DD MMM YYYY`` (e.g. 28 Nov 2026); "" when missing."""
    if value is None:
        return ""
    try:
        return value.strftime("%d %b %Y")
    except Exception:
        return ""


def _fmt_number(value, decimals: int = 2) -> str:
    """A plain number with thousands separators (no currency symbol)."""
    if value is None:
        return ""
    text = f"{float(value):,.{decimals}f}"
    if decimals:
        text = text.rstrip("0").rstrip(".")
    return text


def _is_valued(value) -> bool:
    """True when a cost-summary adjustment should be shown (not None, not 0)."""
    return value is not None and float(value) != 0


def _bold_markup(text: str) -> str:
    """Escape HTML, then turn ``**...**`` into bold markup."""
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", _esc(text))


def _looks_like_image(data: bytes) -> bool:
    return data.startswith(
        (b"\x89PNG", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"RIFF")
    )


def _resolve_image_bytes(value, settings) -> bytes | None:
    """Resolve a line-item image reference to raw image bytes.

    Accepts a local file path, an uploads-relative path, a data URI, or
    an http(s) URL. Returns None when the reference is empty, unreadable
    or not an image — the caller then renders the placeholder box, never
    a broken image. The reference itself is only logged truncated.
    """
    if not value:
        return None
    ref = str(value).strip()
    if not ref:
        return None
    try:
        if ref.startswith("data:image"):
            return base64.b64decode(ref.split(",", 1)[1])
        if ref.startswith("http://") or ref.startswith("https://"):
            req = urllib.request.Request(ref, headers={"User-Agent": "gnker-crm/1.0"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = resp.read(4 * 1024 * 1024)
            return data if _looks_like_image(data) else None
        path = Path(ref)
        if path.is_file():
            data = path.read_bytes()
            return data if _looks_like_image(data) else None
        uploads = (getattr(settings, "uploads_dir", "") or "").strip()
        if uploads:
            alt = Path(uploads) / ref.lstrip("/")
            if alt.is_file():
                data = alt.read_bytes()
                return data if _looks_like_image(data) else None
    except Exception:
        logger.warning("Could not load product image for quote PDF; using placeholder.")
    return None


def _sku_cell(sku, col_width_pt, font, st_cell):
    """SKU cell: never break a word in the middle.

    The SKU column is only 24 mm wide, so a long model code has to
    wrap. Measure with the real font: if it fits, print it as-is;
    otherwise break only after hyphens (the hyphen stays at the end
    of the line). If one hyphen segment is still too wide, shrink
    that cell's font one step at a time, down to 7 pt.
    splitLongWords=0 guarantees no mid-word break in any case.
    Shared by the quote PDF (template A) and the sales contract.
    """
    text = (sku or "").strip()
    if not text:
        return Paragraph("", st_cell)
    # Items table cell padding: LEFTPADDING 5 + RIGHTPADDING 5.
    avail = col_width_pt - 10
    parts = text.split("-")
    chunks = [p + "-" for p in parts[:-1]] + [parts[-1]]
    size = 9.5
    while size > 7.0 and any(
        pdfmetrics.stringWidth(c, font, size) > avail for c in chunks
    ):
        size = round(size - 0.5, 1)
    lines: list[str] = []
    cur = ""
    for ch in chunks:
        trial = cur + ch
        if not cur or pdfmetrics.stringWidth(trial, font, size) <= avail:
            cur = trial
        else:
            lines.append(cur)
            cur = ch
    if cur:
        lines.append(cur)
    style = ParagraphStyle(
        "cell-sku",
        parent=st_cell,
        fontSize=size,
        leading=max(10.0, size * 13.0 / 9.5),
        splitLongWords=0,
    )
    return Paragraph("<br/>".join(_esc(l) for l in lines), style)


class _PlaceholderBox(Flowable):
    """A minimal grey box for a line with no product image."""

    def __init__(self, size_mm: float = 13, fill=None):
        super().__init__()
        self._size = size_mm * mm
        self._fill = fill or colors.HexColor("#E5E7EB")

    def wrap(self, aW, aH):
        return (self._size, self._size)

    def draw(self):
        self.canv.setFillColor(self._fill)
        self.canv.rect(0, 0, self._size, self._size, stroke=0, fill=1)


class _ThumbImage(Flowable):
    """A product thumbnail, slightly rounded, at a fixed square size."""

    def __init__(self, data: bytes, size_mm: float = 13):
        super().__init__()
        self._reader = ImageReader(BytesIO(data))
        self._size = size_mm * mm

    def wrap(self, aW, aH):
        return (self._size, self._size)

    def draw(self):
        c = self.canv
        c.saveState()
        path = c.beginPath()
        path.roundRect(0, 0, self._size, self._size, 1.5 * mm)
        c.clipPath(path, stroke=0, fill=0)
        c.drawImage(
            self._reader, 0, 0, self._size, self._size,
            mask="auto", preserveAspectRatio=True, anchor="c",
        )
        c.restoreState()


class _SignatureLine(Flowable):
    """A clean horizontal signature line spanning the available width."""

    def __init__(self, color, height_mm: float = 8, line_y_mm: float = 1.5):
        super().__init__()
        self._color = color
        self._height = height_mm * mm
        self._line_y = line_y_mm * mm

    def wrap(self, aW, aH):
        return (aW, self._height)

    def draw(self):
        self.canv.setStrokeColor(self._color)
        self.canv.setLineWidth(0.5)
        self.canv.line(0, self._line_y, self.width, self._line_y)


def _thumb_flowable(data: bytes | None, size_mm: float = 13, fill=None):
    """Thumbnail image, or the grey placeholder box when there is none."""
    if data is not None:
        try:
            return _ThumbImage(data, size_mm)
        except Exception:
            logger.warning("Product image bytes could not be rendered; using placeholder.")
    return _PlaceholderBox(size_mm, fill=fill)


def _numbered_canvas_factory(settings, font: str, quote_number: str, doc_label: str = "Quote No."):
    """A canvas that stamps a footer on every page. The total page count
    is only known at save time, so pages are buffered and the footer is
    drawn on a second pass. The footer is only the quote number +
    company name on the left and Page X of Y on the right — the seller
    contact block is NOT repeated at the page bottom.

    ``doc_label`` lets the proforma invoice / sales contract reuse this
    canvas ("PI No." / "Contract No.")."""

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
            self.setStrokeColor(_A["border"])
            self.setLineWidth(0.5)
            self.line(20 * mm, 15 * mm, A4[0] - 20 * mm, 15 * mm)
            self.setFont(font, 8)
            self.setFillColor(_A["muted"])
            left = f"{doc_label} {quote_number} | {settings.company_name}"
            self.drawString(20 * mm, 11 * mm, left)
            self.drawRightString(
                A4[0] - 20 * mm, 11 * mm, f"Page {self._pageNumber} of {total}"
            )
            self.restoreState()

    return NumberedCanvas


def _default_terms(template: str) -> list[str]:
    return list(_TERMS_A if template == "A" else _TERMS_B)


def _parse_terms_override(text: str) -> list[str]:
    """One clause per line; a leading ``1.`` / ``1)`` / ``(1)`` number is
    stripped because the PDF re-numbers the clauses itself."""
    clauses = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        line = re.sub(r"^\(?\d+[.)]\s*", "", line)
        if line:
            clauses.append(line)
    return clauses


def build_quote_pdf(
    quote,
    company_name: str,
    person_name: str,
    settings,
    company_country: str = "",
    company_website: str = "",
    buyer_email: str = "",
    buyer_phone: str = "",
    buyer_address: str = "",
    doc_title: str = "QUOTATION",
    doc_label: str = "Quote No.",
    doc_number: str | None = None,
    doc_date=None,
    doc_date_label: str = "Quote Date",
) -> bytes:
    """Render the quote PDF in the quote's selected template.

    `quote` must have lines/opportunity loaded. Amounts always come from
    the database; nothing is invented here. Unknown/empty template values
    render as template A.

    The ``doc_*`` overrides let the proforma invoice reuse this renderer
    (doc_title="PROFORMA INVOICE", doc_label="PI No.", doc_number=the PI
    number, doc_date=the PI issue date): the title, the number line, the
    footer and the seal watermark all follow the document number, while
    the layout, buyer block, items table, cost summary and bank block
    stay template A. Defaults reproduce the plain quotation.
    """
    template = (getattr(quote, "template", None) or "A").strip().upper()
    if template not in ("A", "B"):
        template = "A"
    T = _A if template == "A" else _B
    currency = (getattr(quote, "currency", None) or "USD").strip().upper() or "USD"
    # The document number shown everywhere (title, header, footer, seal
    # watermark). Defaults to the quote's own number.
    number = (doc_number or getattr(quote, "quote_number", "") or "").strip()
    if doc_date is None:
        doc_date = getattr(quote, "created_at", None)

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
        title=f"{doc_title} {number}",
    )

    st_title = ParagraphStyle("title", fontName=bold, fontSize=24, leading=28, textColor=T["primary"], alignment=2)
    st_meta = ParagraphStyle("meta", fontName=font, fontSize=10, leading=14, textColor=T["body"], alignment=2)
    st_company = ParagraphStyle("company", fontName=bold, fontSize=13, leading=17, textColor=T["primary"])
    st_brand = ParagraphStyle("brand", fontName=bold, fontSize=20, leading=24, textColor=T["primary"])
    st_contact = ParagraphStyle("contact", fontName=font, fontSize=8.5, leading=12, textColor=T["muted"])
    st_h = ParagraphStyle("h", fontName=bold, fontSize=10.5, leading=14, spaceBefore=10, spaceAfter=5, textColor=T["primary"])
    st_body = ParagraphStyle("body", fontName=font, fontSize=10, leading=14, textColor=T["body"])
    st_body_b = ParagraphStyle("bodyb", fontName=bold, fontSize=10, leading=14, textColor=T["body"])
    st_small = ParagraphStyle("small", fontName=font, fontSize=9, leading=12, textColor=T["muted"])
    st_label = ParagraphStyle("label", fontName=bold, fontSize=9, leading=12, textColor=T["muted"])
    st_cell = ParagraphStyle("cell", fontName=font, fontSize=9.5, leading=13, textColor=T["body"])
    st_cell_b = ParagraphStyle("cellb", fontName=bold, fontSize=9.5, leading=13, textColor=T["body"])
    st_cell_c = ParagraphStyle("cellc", fontName=font, fontSize=9.5, leading=13, textColor=T["body"], alignment=1)
    st_cell_r = ParagraphStyle("cellr", fontName=font, fontSize=9.5, leading=13, textColor=T["body"], alignment=2)
    st_cell_rb = ParagraphStyle("cellrb", fontName=bold, fontSize=9.5, leading=13, textColor=T["body"], alignment=2)
    st_sub = ParagraphStyle("sub", fontName=font, fontSize=8, leading=10.5, textColor=T["muted"])
    st_head = ParagraphStyle("head", fontName=bold, fontSize=9.5, leading=13, textColor=T["header_text"])
    st_head_c = ParagraphStyle("headc", fontName=bold, fontSize=9.5, leading=13, textColor=T["header_text"], alignment=1)
    st_head_r = ParagraphStyle("headr", fontName=bold, fontSize=9.5, leading=13, textColor=T["header_text"], alignment=2)
    st_terms = ParagraphStyle("terms", fontName=font, fontSize=8.5, leading=12, textColor=T["body"])
    st_terms_h = ParagraphStyle("termsh", fontName=bold, fontSize=9, leading=12, spaceBefore=10, spaceAfter=4, textColor=T["muted"])

    story = []
    pad = 6 if template == "A" else 8  # B gets more generous whitespace

    # ---- Header: seller brand (left) | QUOTATION (right) ----
    contact_lines = [p for p in (settings.company_address,) if p]
    # Quotation header shows only the Hong Kong registered address
    # (user decision 2026-11-29); the Shenzhen office line is NOT
    # rendered here — COMPANY_SHENZHEN_ADDRESS stays configured for
    # other uses (website footer / contact page).
    contact_lines += [
        p for p in (settings.company_email, settings.company_phone, settings.company_website) if p
    ]
    company_paras = [Paragraph(_esc(settings.company_name), st_company)] + [
        Paragraph(_esc(p), st_contact) for p in contact_lines
    ]
    logo_bytes = _load_logo()
    if logo_bytes is not None:
        logo_w = 54 * mm
        brand = Image(
            BytesIO(logo_bytes), width=logo_w, height=logo_w * LOGO_ASPECT
        )
    else:
        brand = Paragraph("GNKER", st_brand)
    inner = Table(
        [[brand], [company_paras]],
        colWidths=[108 * mm],
    )
    inner.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    title_paras = [
        Paragraph(_esc(doc_title), st_title),
        Paragraph(f"{_esc(doc_label)} {_esc(number)}", st_meta),
    ]
    quote_date = _fmt_date(doc_date)
    if quote_date:
        title_paras.append(Paragraph(f"{_esc(doc_date_label)}: {quote_date}", st_meta))
    valid_until = _fmt_date(getattr(quote, "valid_until", None))
    if valid_until:
        title_paras.append(Paragraph(f"Valid Until: {valid_until}", st_meta))
    head = Table(
        [[inner, title_paras]],
        colWidths=[108 * mm, 62 * mm],
    )
    head.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LINEBELOW", (0, 0), (-1, 0), 1.2, T["primary"]),
    ]))
    story.append(head)

    # ---- Info block: PREPARED FOR / BUYER | COMMERCIAL TERMS ----
    def _kv_table(rows, width_label=26 * mm, width_value=58 * mm):
        table_rows = [
            [Paragraph(_esc(label), st_label), Paragraph(value, st_body)]
            for label, value in rows
        ]
        t = Table(table_rows, colWidths=[width_label, width_value])
        t.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 2),
            ("TOPPADDING", (0, 0), (-1, -1), 1.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
        ]))
        return t

    buyer_rows = []
    if company_name:
        buyer_rows.append(("Company", f"<b>{_esc(company_name)}</b>"))
    if person_name:
        buyer_rows.append(("Attention", _esc(person_name)))
    if buyer_email:
        buyer_rows.append(("Email", _esc(buyer_email)))
    if buyer_phone:
        buyer_rows.append(("Phone", _esc(buyer_phone)))
    if buyer_address:
        buyer_rows.append(("Address", _esc(buyer_address)))
    if company_country:
        buyer_rows.append(("Country", _esc(company_country)))
    if company_website:
        buyer_rows.append(("Website", _esc(company_website)))

    terms_rows = [("Currency", _esc(currency))]
    if getattr(quote, "incoterms", ""):
        terms_rows.append(("Incoterms", _esc(quote.incoterms)))
    if getattr(quote, "payment_terms", ""):
        terms_rows.append(("Payment Terms", _esc(quote.payment_terms)))
    if getattr(quote, "lead_time", ""):
        terms_rows.append(("Lead Time", _esc(quote.lead_time)))
    if template == "A":
        if getattr(quote, "port_of_loading", ""):
            terms_rows.append(("Port of Loading", _esc(quote.port_of_loading)))
        if getattr(quote, "destination_port", ""):
            terms_rows.append(("Destination Port", _esc(quote.destination_port)))
        if getattr(quote, "moq", None) is not None:
            terms_rows.append(("MOQ", _esc(str(quote.moq))))
    else:
        if getattr(quote, "shipping_method", ""):
            terms_rows.append(("Shipping Method", _esc(quote.shipping_method)))
        if getattr(quote, "order_type", ""):
            terms_rows.append(("Order Type", _esc(quote.order_type)))

    buyer_cell = (
        [Paragraph("PREPARED FOR / BUYER", st_label), _kv_table(buyer_rows)]
        if buyer_rows
        else None
    )
    terms_cell = [Paragraph("COMMERCIAL TERMS", st_label), _kv_table(terms_rows)]
    if buyer_cell is not None:
        info = Table([[buyer_cell, terms_cell]], colWidths=[86 * mm, 84 * mm])
    else:
        info = Table([[terms_cell]], colWidths=[170 * mm])
    info.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))
    story.append(Spacer(1, 2 * mm))
    story.append(info)

    # ---- Items table ----
    lines = list(quote.lines or [])

    def _line_unit(line):
        unit = (getattr(line, "unit", "") or "").strip()
        if unit:
            return unit
        product = getattr(line, "product", None)
        return (getattr(product, "unit", "") or "").strip() if product else ""

    def _line_sku(line):
        # Handwritten SKU wins; fall back to the linked product's SKU.
        handwritten = (getattr(line, "sku", "") or "").strip()
        if handwritten:
            return handwritten
        product = getattr(line, "product", None)
        return (getattr(product, "sku", "") or "").strip() if product else ""


    def _line_image(line):
        return _resolve_image_bytes(getattr(line, "image", "") or "", settings)

    story.append(Spacer(1, 4 * mm if template == "B" else 2 * mm))

    if template == "A":
        thumb_data = []
        show_thumb = False
        if getattr(quote, "show_images", False):
            thumb_data = [_line_image(line) for line in lines]
            show_thumb = any(d is not None for d in thumb_data)
        if show_thumb:
            widths = [8 * mm, 16 * mm, 24 * mm, 46 * mm, 12 * mm, 14 * mm, 25 * mm, 25 * mm]
            header = [
                Paragraph("#", st_head_c),
                Paragraph("Image", st_head_c),
                Paragraph("SKU / Model", st_head),
                Paragraph("Product Description &amp; Specifications", st_head),
                Paragraph("Unit", st_head_c),
                Paragraph("Qty", st_head_r),
                Paragraph("Unit Price", st_head_r),
                Paragraph("Amount", st_head_r),
            ]
        else:
            widths = [8 * mm, 24 * mm, 62 * mm, 12 * mm, 14 * mm, 25 * mm, 25 * mm]
            header = [
                Paragraph("#", st_head_c),
                Paragraph("SKU / Model", st_head),
                Paragraph("Product Description &amp; Specifications", st_head),
                Paragraph("Unit", st_head_c),
                Paragraph("Qty", st_head_r),
                Paragraph("Unit Price", st_head_r),
                Paragraph("Amount", st_head_r),
            ]
        rows = [header]
        sku_w = widths[2] if show_thumb else widths[1]
        if lines:
            for i, line in enumerate(lines, 1):
                desc_cell = [Paragraph(_esc(line.description or ""), st_cell)]
                sub_lines = []
                if (getattr(line, "hs_code", "") or "").strip():
                    sub_lines.append(f"HS Code: {line.hs_code.strip()}")
                if (getattr(line, "packing", "") or "").strip():
                    sub_lines.append(f"Packing: {line.packing.strip()}")
                for sub in sub_lines:
                    desc_cell.append(Paragraph(_esc(sub), st_sub))
                row = [Paragraph(str(i), st_cell_c)]
                if show_thumb:
                    row.append(_thumb_flowable(thumb_data[i - 1], fill=T["light"]))
                row += [
                    _sku_cell(_line_sku(line), sku_w, font, st_cell),
                    desc_cell,
                    Paragraph(_esc(_line_unit(line)), st_cell_c),
                    Paragraph(str(line.quantity), st_cell_r),
                    Paragraph(_fmt_money(line.unit_price, currency), st_cell_r),
                    Paragraph(_fmt_money(line.amount, currency), st_cell_r),
                ]
                rows.append(row)
        else:
            row = [Paragraph("1", st_cell_c)]
            if show_thumb:
                row.append(_thumb_flowable(None, fill=T["light"]))
            row += [
                Paragraph("", st_cell),
                Paragraph("Quote Amount", st_cell),
                Paragraph("", st_cell_c),
                Paragraph("1", st_cell_r),
                Paragraph(_fmt_money(quote.amount, currency), st_cell_r),
                Paragraph(_fmt_money(quote.amount, currency), st_cell_r),
            ]
            rows.append(row)
        items_table = Table(rows, colWidths=widths, repeatRows=1)
        style_cmds = [
            ("BACKGROUND", (0, 0), (-1, 0), T["header_bg"]),
            ("TEXTCOLOR", (0, 0), (-1, 0), T["header_text"]),
            ("LINEBELOW", (0, 0), (-1, 0), 1, T["primary"]),
            ("GRID", (0, 0), (-1, -1), 0.5, T["border"]),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), pad),
            ("BOTTOMPADDING", (0, 0), (-1, -1), pad),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ]
        for r in range(1, len(rows)):
            if r % 2 == 0:
                style_cmds.append(("BACKGROUND", (0, r), (-1, r), T["light"]))
        items_table.setStyle(TableStyle(style_cmds))
        story.append(items_table)

        # Packing summary bar (only when packing data is filled).
        packing_metrics = []
        if lines:
            packing_metrics.append(("Total Qty", str(sum(int(line.quantity or 0) for line in lines))))
        if getattr(quote, "total_cartons", None) is not None:
            packing_metrics.append(("Total Cartons", str(quote.total_cartons)))
        if getattr(quote, "total_gw_kg", None) is not None:
            packing_metrics.append(("Total G.W. (kg)", _fmt_number(quote.total_gw_kg, 2)))
        if getattr(quote, "total_volume_cbm", None) is not None:
            packing_metrics.append(("Total Volume (CBM)", _fmt_number(quote.total_volume_cbm, 3)))
        if len(packing_metrics) > 1:
            bar_cells = [
                Paragraph(f"<b>{_esc(label)}:</b> {_esc(value)}", st_cell)
                for label, value in packing_metrics
            ]
            bar = Table(
                [bar_cells],
                colWidths=[170 * mm / len(bar_cells)] * len(bar_cells),
            )
            bar.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), T["light"]),
                ("BOX", (0, 0), (-1, -1), 0.5, T["border"]),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]))
            story.append(Spacer(1, 2 * mm))
            story.append(bar)
    else:
        img_data = [_line_image(line) for line in lines]
        show_img_col = any(d is not None for d in img_data)
        if show_img_col:
            widths = [8 * mm, 18 * mm, 69 * mm, 20 * mm, 27 * mm, 28 * mm]
            header = [
                Paragraph("#", st_head),
                Paragraph("Image", st_head),
                Paragraph("Item &amp; Customization Details", st_head),
                Paragraph("Qty", st_head_r),
                Paragraph("Unit Price", st_head_r),
                Paragraph("Amount", st_head_r),
            ]
        else:
            widths = [8 * mm, 87 * mm, 20 * mm, 27 * mm, 28 * mm]
            header = [
                Paragraph("#", st_head),
                Paragraph("Item &amp; Customization Details", st_head),
                Paragraph("Qty", st_head_r),
                Paragraph("Unit Price", st_head_r),
                Paragraph("Amount", st_head_r),
            ]
        rows = [header]
        if lines:
            for i, line in enumerate(lines, 1):
                desc_cell = [Paragraph(f"<b>{_esc(line.description or '')}</b>", st_cell)]
                customization = (getattr(line, "customization", "") or "").strip()
                if customization:
                    for detail in customization.splitlines():
                        if detail.strip():
                            desc_cell.append(Paragraph(_esc(detail.strip()), st_sub))
                else:
                    product = getattr(line, "product", None)
                    spec = (getattr(product, "spec", "") or "").strip() if product else ""
                    if spec:
                        desc_cell.append(Paragraph(_esc(spec), st_sub))
                unit = _line_unit(line)
                qty_text = f"{line.quantity} {_esc(unit)}".strip() if unit else str(line.quantity)
                row = [Paragraph(str(i), st_cell)]
                if show_img_col:
                    row.append(_thumb_flowable(img_data[i - 1], fill=T["light"]))
                row += [
                    desc_cell,
                    Paragraph(qty_text, st_cell_r),
                    Paragraph(_fmt_money(line.unit_price, currency), st_cell_r),
                    Paragraph(_fmt_money(line.amount, currency), st_cell_r),
                ]
                rows.append(row)
        else:
            row = [Paragraph("1", st_cell)]
            if show_img_col:
                row.append(_thumb_flowable(None, fill=T["light"]))
            row += [
                Paragraph("<b>Quote Amount</b>", st_cell),
                Paragraph("1", st_cell_r),
                Paragraph(_fmt_money(quote.amount, currency), st_cell_r),
                Paragraph(_fmt_money(quote.amount, currency), st_cell_r),
            ]
            rows.append(row)
        items_table = Table(rows, colWidths=widths, repeatRows=1)
        style_cmds = [
            ("TEXTCOLOR", (0, 0), (-1, 0), T["header_text"]),
            ("LINEBELOW", (0, 0), (-1, 0), 0.6, T["divider"]),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), pad),
            ("BOTTOMPADDING", (0, 0), (-1, -1), pad),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ]
        for r in range(1, len(rows)):
            style_cmds.append(("LINEBELOW", (0, r), (-1, r), 0.4, T["divider"]))
        items_table.setStyle(TableStyle(style_cmds))
        story.append(items_table)

    # ---- Cost summary (below-right of the items table) ----
    # Dynamic: any item that is empty or 0 is hidden; $0.00 never shows.
    subtotal = quote.subtotal if hasattr(quote, "subtotal") else quote.total
    grand_total = quote.grand_total if hasattr(quote, "grand_total") else None
    if subtotal is not None:
        summary_rows = [
            [Paragraph("Subtotal", st_cell), Paragraph(_fmt_money(subtotal, currency), st_cell_r)],
        ]
        if _is_valued(getattr(quote, "setup_fee", None)):
            summary_rows.append([
                Paragraph("Setup / Sample / Customization Fee", st_cell),
                Paragraph(_fmt_money(quote.setup_fee, currency), st_cell_r),
            ])
        if _is_valued(getattr(quote, "discount", None)):
            discount_text = _fmt_money(abs(float(quote.discount)), currency)
            summary_rows.append([
                Paragraph("Discount", st_cell),
                Paragraph(f"-{discount_text}", st_cell_r),
            ])
        if _is_valued(getattr(quote, "freight", None)):
            summary_rows.append([
                Paragraph("Estimated Freight / Shipping", st_cell),
                Paragraph(_fmt_money(quote.freight, currency), st_cell_r),
            ])
        if grand_total is not None:
            summary_rows.append([
                Paragraph(f"<b>GRAND TOTAL ({_esc(currency)})</b>", st_cell_b),
                Paragraph(f"<b>{_fmt_money(grand_total, currency)}</b>", st_cell_rb),
            ])
        summary = Table(summary_rows, colWidths=[48 * mm, 28 * mm], hAlign="RIGHT")
        summary_style = [
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ("LINEABOVE", (0, -1), (-1, -1), 1, T["primary"]),
            ("BACKGROUND", (0, -1), (-1, -1), T["light"]),
        ]
        summary.setStyle(TableStyle(summary_style))
        story.append(Spacer(1, 3 * mm))
        story.append(KeepTogether(summary))

    # ---- Bank Details (template A ONLY, only when configured) ----
    if template == "A":
        bank_rows = []
        for label, attr in (
            ("Bank", "bank_name"),
            ("Beneficiary", "bank_beneficiary"),
            ("Account No.", "bank_account"),
            ("SWIFT / BIC", "bank_swift"),
            ("Currency", "bank_currency"),
            ("Bank Address", "bank_address"),
        ):
            value = (getattr(settings, attr, "") or "").strip()
            if value:
                bank_rows.append((label, _esc(value)))
        if bank_rows:
            bank_block = [
                Paragraph("Bank Details / Payment Instructions", st_h),
                _kv_table(bank_rows, width_label=30 * mm, width_value=140 * mm),
            ]
            story.append(KeepTogether(bank_block))

    # ---- Remarks & Terms ----
    remarks = (getattr(quote, "remarks", "") or "").strip()
    if not remarks:
        remarks = (getattr(quote, "notes", "") or "").strip()
    if remarks:
        story.append(Paragraph("Remarks / Special Notes", st_h))
        story.append(Paragraph(_esc(remarks), st_body))
    override_clauses = _parse_terms_override(getattr(quote, "terms_override", "") or "")
    clauses = override_clauses if override_clauses else _default_terms(template)
    term_paras = [
        Paragraph(f"{i}. {_bold_markup(clause)}", st_terms)
        for i, clause in enumerate(clauses, 1)
    ]

    # ---- Signature & stamp block ----
    seal_bytes = _load_seal(settings)
    sig_color = T["primary"]

    def _issued_cell():
        if seal_bytes is not None:
            # The Issued By line + chop + quote-number watermark are
            # burned into ONE raster image: the PDF never contains the
            # clean seal original as its own image.
            col_mm = 80 if template == "A" else 85
            primary = T["primary"]
            line_rgb = (
                round(primary.red * 255),
                round(primary.green * 255),
                round(primary.blue * 255),
            )
            png = _sealed_issued_by_png(
                number,
                seal_bytes,
                settings.company_name,
                col_mm,
                line_rgb=line_rgb,
            )
            content = [Image(BytesIO(png), width=col_mm * mm, height=30 * mm)]
        else:
            content = [
                Paragraph(f"Issued By: {_esc(settings.company_name)}", st_body_b),
                _SignatureLine(sig_color),
            ]
        content += [
            Paragraph("Authorized Signature &amp; Stamp", st_small),
            Spacer(1, 4 * mm),
            Paragraph("Date", st_small),
            _SignatureLine(sig_color),
        ]
        return content

    def _buyer_cell():
        return [
            Paragraph("Accepted By (Buyer)", st_body_b),
            _SignatureLine(sig_color),
            Paragraph("Authorized Signature &amp; Stamp", st_small),
            Spacer(1, 4 * mm),
            Paragraph("Date", st_small),
            _SignatureLine(sig_color),
        ]

    if template == "A":
        sig = Table(
            [[_buyer_cell(), "", _issued_cell()]],
            colWidths=[80 * mm, 10 * mm, 80 * mm],
        )
    else:
        sig = Table(
            [[Paragraph("", st_body), _issued_cell()]],
            colWidths=[85 * mm, 85 * mm],
        )
    sig.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    # Terms heading + clauses, with the LAST clause kept together with
    # the signature block so the signature is never orphaned alone on
    # the last page.
    story.append(Paragraph("Terms &amp; Conditions", st_terms_h))
    if len(term_paras) > 1:
        story.extend(term_paras[:-1])
        story.append(KeepTogether([term_paras[-1], Spacer(1, 10 * mm), sig]))
    elif term_paras:
        story.append(KeepTogether([term_paras[0], Spacer(1, 10 * mm), sig]))
    else:
        story.append(Spacer(1, 10 * mm))
        story.append(KeepTogether(sig))

    doc.build(
        story,
        canvasmaker=_numbered_canvas_factory(
            settings, font, number, doc_label=doc_label
        ),
    )
    return buf.getvalue()
