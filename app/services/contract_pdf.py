"""Bilingual sales contract PDF generation with ReportLab (A4 portrait).

A Sales Contract is rendered from the frozen snapshot stored on the
``SalesContract`` row (seller + buyer + lines + commercial terms +
clause list), never from the live quote — re-downloading a contract
always produces the same document.

Layout (formal business style, template-A palette):

* Letterhead: seller identity from the snapshot (COMPANY_* at
  generation time) on the left; "SALES CONTRACT / 销售合同" +
  Contract No. / Date of Signing / Place of Signing on the right.
* Parties: SELLER 卖方 | BUYER 买方.
* Goods table: # / SKU / Description 产品描述 / Qty / Unit Price /
  Amount, with HS code + packing as sub-lines (same SKU cell as the
  quote PDF — long model codes break only after hyphens).
* Cost summary: Subtotal + adjustments + GRAND TOTAL (same rules as
  the quote: zero/empty rows hidden, never $0.00).
* Terms & Conditions / 条款与条件： 11 bilingual clauses
  (see ``DEFAULT_CLAUSES``), each with an English title + Chinese
  title and an English body + Chinese body.
* Signatures: buyer (company name + signature line + date) and
  seller (the composite seal raster — Issued By line + chop + contract
  number watermark burned into ONE image, exactly like the quote PDF,
  so the clean seal original is never embedded).

Bank details are NOT printed on the contract (they live on the
Proforma Invoice only — the payment clause points at the PI for the
seller's bank details). Company/bank configuration is read the same
way as the quote PDF (COMPANY_*/BANK_* settings); nothing is
hard-coded here.

Dates are ``DD MMM YYYY`` everywhere, like the quote PDF.
"""

import logging
from datetime import date
from io import BytesIO
from xml.sax.saxutils import escape as _esc

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader  # noqa: F401  (kept for parity)
from reportlab.platypus import (
    Image,
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from app.services.quote_pdf import (
    FONT_BOLD,
    FONT_NAME,
    _SignatureLine,
    _fmt_date,
    _fmt_money,
    _fmt_number,
    _is_valued,
    _load_logo,
    _load_seal,
    _numbered_canvas_factory,
    _register_fonts,
    _sealed_issued_by_png,
    _sku_cell,
)

logger = logging.getLogger(__name__)

# Template-A palette, reused so the contract looks like it belongs to
# the same document family as the quotation / PI.
_T = {
    "primary": colors.HexColor("#1B365D"),
    "body": colors.HexColor("#2C3E50"),
    "muted": colors.HexColor("#6B7280"),
    "border": colors.HexColor("#D8E0E8"),
    "light": colors.HexColor("#F4F6F9"),
    "header_bg": colors.HexColor("#1B365D"),
    "header_text": colors.white,
}

# ---- Default clauses (bilingual) ----
# ``{payment_terms}`` is filled at generation time from the quote's
# payment terms; everything else is fixed standard foreign-trade
# wording. The clause list is frozen into the contract snapshot, so
# later edits to this list never change an issued contract.
#
# Arbitration: HKIAC, seat Hong Kong, one arbitrator, English.
# The seller is a Hong Kong-registered company, so a Hong Kong seat
# with the Hong Kong International Arbitration Centre is the natural
# choice: it is the mainstream institution for HK-seated arbitration,
# its awards are enforceable in 170+ New York Convention states and
# in Mainland China under the HK–Mainland reciprocal arrangement, and
# the seat gives access to the Hong Kong courts' supervisory support.
DEFAULT_CLAUSES = [
    {
        "title_en": "Product & Quality",
        "title_zh": "产品与质量",
        "body_en": (
            "The goods supplied under this Contract shall conform to the "
            "specifications, quantities and quality standards set out in "
            "the goods table above and any samples or technical documents "
            "confirmed by both parties in writing. The Seller warrants "
            "that the goods are new, unused and free from defects in "
            "material and workmanship under normal use."
        ),
        "body_zh": (
            "本合同项下供应的货物应符合上表所列规格、数量和质量标准，"
            "以及双方书面确认的样品或技术文件。卖方保证货物为全新、"
            "未使用，并在正常使用下无材料和工艺缺陷。"
        ),
    },
    {
        "title_en": "Quantity, Price & Total Amount",
        "title_zh": "数量、价格与总价",
        "body_en": (
            "The quantity, unit prices and total amount are as stated in "
            "the goods table of this Contract. Prices are quoted on the "
            "Incoterms basis stated in the Proforma Invoice / quotation "
            "and are firm unless the parties agree otherwise in writing."
        ),
        "body_zh": (
            "数量、单价及总价以本合同货物表所列为准。价格按形式发票/"
            "报价单所载贸易术语计价，除非双方书面另行约定，否则为固定价。"
        ),
    },
    {
        "title_en": "Payment",
        "title_zh": "付款方式",
        "body_en": (
            "The Buyer shall pay the total contract amount by "
            "{payment_terms} (the payment method agreed in the quotation "
            "/ Proforma Invoice). Unless otherwise agreed in writing, the "
            "Seller shall commence production upon receipt of the deposit "
            "and ship the goods only after the balance is received in "
            "full. All bank charges incurred outside the Seller's country "
            "shall be borne by the Buyer. The Seller's bank details are "
            "as specified in the Proforma Invoice for this order."
        ),
        "body_zh": (
            "买方应按{payment_terms}（报价单/形式发票约定的付款方式）"
            "支付合同总金额。除非双方书面另行约定，卖方在收到定金后"
            "开始生产，并在全额收到尾款后发货。卖方所在国以外发生的"
            "银行费用由买方承担。卖方银行信息以本订单形式发票所载为准。"
        ),
    },
    {
        "title_en": "Delivery & Shipment",
        "title_zh": "交货与运输",
        "body_en": (
            "Delivery shall be made on the Incoterms basis and within the "
            "lead time stated in the quotation / Proforma Invoice, from "
            "the port of loading to the destination port specified "
            "therein. Partial shipment and transshipment are allowed "
            "unless otherwise agreed. The Seller shall notify the Buyer "
            "of the shipment details (carrier, bill of lading / airwaybill "
            "number and departure date) within two (2) working days after "
            "dispatch."
        ),
        "body_zh": (
            "交货按报价单/形式发票所载贸易术语及交货期执行，由装运港"
            "运至目的港。除非另行约定，允许分批装运和转运。卖方应在"
            "发货后两个（2）工作日内通知买方装运详情（承运人、提单/"
            "空运单号及离港日期）。"
        ),
    },
    {
        "title_en": "Packing",
        "title_zh": "包装",
        "body_en": (
            "The goods shall be packed in standard export packing suitable "
            "for long-distance transportation by sea, air or land, and "
            "shall be protected against moisture, damage and breakage. "
            "Each carton shall be marked with the Buyer's order / contract "
            "number, product model and quantity. The packing list shall be "
            "placed inside the shipment and a copy sent with the shipping "
            "documents."
        ),
        "body_zh": (
            "货物应采用适合海运、空运或陆运长途运输的标准出口包装，"
            "并防潮、防损、防碎。每箱应标明买方订单/合同号、产品型号"
            "及数量。装箱单应随货装入，并随装运单据寄送一份。"
        ),
    },
    {
        "title_en": "Inspection",
        "title_zh": "检验",
        "body_en": (
            "The Buyer (or its appointed inspector) is entitled to inspect "
            "the goods before shipment at the Seller's premises, with "
            "reasonable prior notice. If the Buyer does not inspect before "
            "shipment, the goods shall be deemed accepted as to visible "
            "quality and quantity upon delivery unless the Buyer notifies "
            "the Seller in writing of any discrepancy within seven (7) "
            "days after receipt."
        ),
        "body_zh": (
            "买方（或其指定的检验方）有权在合理提前通知后，于卖方处"
            "在发货前检验货物。如买方未在发货前检验，除非买方在收货"
            "后七（7）日内书面通知卖方存在不符，货物在外观质量和数量"
            "方面视为已被接受。"
        ),
    },
    {
        "title_en": "Claims",
        "title_zh": "索赔",
        "body_en": (
            "Any claim for quality or quantity shall be made in writing "
            "within thirty (30) days after the goods arrive at the "
            "destination port, supported by an inspection certificate "
            "issued by a mutually recognised inspection authority. The "
            "Seller shall, at its option, repair or replace the defective "
            "goods or refund the corresponding amount, or the parties "
            "shall negotiate a settlement. No claim shall be accepted for "
            "defects caused by improper handling, storage or use after "
            "delivery."
        ),
        "body_zh": (
            "任何质量或数量索赔应在货物抵达目的港后三十（30）日内书面"
            "提出，并附双方认可的检验机构出具的检验证书。卖方有权选择"
            "修理或更换有缺陷的货物，或退还相应款项，或由双方协商解决。"
            "因交付后不当搬运、储存或使用造成的缺陷不予索赔。"
        ),
    },
    {
        "title_en": "Force Majeure",
        "title_zh": "不可抗力",
        "body_en": (
            "Neither party shall be liable for any failure or delay in "
            "performance due to force majeure, including but not limited "
            "to natural disasters, war, epidemics, embargoes, strikes or "
            "government actions beyond the affected party's reasonable "
            "control. The affected party shall notify the other party in "
            "writing within fourteen (14) days of the event and shall use "
            "reasonable efforts to resume performance. If the event "
            "continues for more than sixty (60) days, either party may "
            "terminate this Contract by written notice."
        ),
        "body_zh": (
            "任何一方因不可抗力（包括但不限于自然灾害、战争、流行病、"
            "禁运、罢工或政府行为等超出受影响方合理控制的事件）未能或"
            "延迟履约的，不承担责任。受影响方应在事件发生后十四（14）"
            "日内书面通知另一方，并尽合理努力恢复履约。如该事件持续"
            "超过六十（60）日，任何一方均可书面通知终止本合同。"
        ),
    },
    {
        "title_en": "Arbitration",
        "title_zh": "仲裁",
        "body_en": (
            "Any dispute, controversy or claim arising out of or relating "
            "to this Contract, or the breach, termination or invalidity "
            "thereof, shall be referred to and finally resolved by "
            "arbitration administered by the Hong Kong International "
            "Arbitration Centre (HKIAC) in accordance with the HKIAC "
            "Administered Arbitration Rules in force when the Notice of "
            "Arbitration is submitted. The seat of arbitration shall be "
            "Hong Kong. The number of arbitrators shall be one. The "
            "language of the arbitration shall be English. The arbitral "
            "award shall be final and binding upon both parties."
        ),
        "body_zh": (
            "因本合同引起的或与本合同有关的任何争议、纠纷或索赔，"
            "包括违约、终止或无效，均应提交香港国际仲裁中心（HKIAC），"
            "按照提交仲裁通知时有效的《香港国际仲裁中心机构仲裁规则》"
            "通过仲裁最终解决。仲裁地为香港。仲裁员为一名。仲裁语言"
            "为英文。仲裁裁决为终局裁决，对双方均有约束力。"
        ),
    },
    {
        "title_en": "Governing Law",
        "title_zh": "适用法律",
        "body_en": (
            "This Contract shall be governed by and construed in "
            "accordance with the laws of the Hong Kong Special "
            "Administrative Region of the People's Republic of China."
        ),
        "body_zh": (
            "本合同受中华人民共和国香港特别行政区法律管辖，并按其解释。"
        ),
    },
    {
        "title_en": "Effectiveness & Miscellaneous",
        "title_zh": "生效及其他",
        "body_en": (
            "This Contract shall become effective upon signature by both "
            "parties. This Contract is executed in two (2) originals, one "
            "held by each party, both equally authentic. Any amendment to "
            "this Contract shall be valid only if made in writing and "
            "signed by both parties. In the event of any discrepancy "
            "between the English and Chinese versions, the English version "
            "shall prevail."
        ),
        "body_zh": (
            "本合同自双方签字之日起生效。本合同一式两（2）份，双方各"
            "执一（1）份，具有同等效力。本合同的任何修改须经双方书面"
            "签署方为有效。如中英文版本存在不一致，以英文版本为准。"
        ),
    },
]


def render_default_clauses(snapshot: dict) -> list[dict]:
    """Fill the payment-terms placeholder in the default clause list.

    The result is stored in the contract snapshot, so an issued
    contract keeps the wording it was generated with.
    """
    payment_terms = (snapshot.get("payment_terms") or "").strip() or "T/T"
    out = []
    for clause in DEFAULT_CLAUSES:
        out.append(
            {
                "title_en": clause["title_en"],
                "title_zh": clause["title_zh"],
                "body_en": clause["body_en"].format(payment_terms=payment_terms),
                "body_zh": clause["body_zh"].format(payment_terms=payment_terms),
            }
        )
    return out


def build_contract_pdf(contract, settings) -> bytes:
    """Render the sales contract PDF from a SalesContract row.

    Everything visible comes from the contract's frozen snapshot
    (``contract.data``) except the seal image, which is loaded the same
    way as the quote PDF (COMPANY_SEAL_PATH / bundled .b64).
    """
    snap = contract.data if hasattr(contract, "data") else dict(contract)
    number = getattr(contract, "contract_number", None) or snap.get(
        "contract_number", ""
    )
    sign_date = getattr(contract, "sign_date", None) or snap.get("sign_date")
    if isinstance(sign_date, str):
        try:
            sign_date = date.fromisoformat(sign_date)
        except ValueError:
            sign_date = None
    seller = snap.get("seller") or {}
    buyer = snap.get("buyer") or {}
    lines = snap.get("lines") or []
    currency = (snap.get("currency") or "USD").strip().upper() or "USD"
    clauses = snap.get("clauses") or []

    font = _register_fonts()
    bold = FONT_BOLD if font == FONT_NAME else "Helvetica-Bold"
    T = _T

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=20 * mm,
        rightMargin=20 * mm,
        topMargin=16 * mm,
        bottomMargin=18 * mm,
        title=f"Sales Contract {number}",
    )

    st_title = ParagraphStyle("title", fontName=bold, fontSize=24, leading=28, textColor=T["primary"], alignment=2)
    st_subtitle = ParagraphStyle("subtitle", fontName=bold, fontSize=14, leading=18, textColor=T["primary"], alignment=2)
    st_meta = ParagraphStyle("meta", fontName=font, fontSize=10, leading=14, textColor=T["body"], alignment=2)
    st_company = ParagraphStyle("company", fontName=bold, fontSize=13, leading=17, textColor=T["primary"])
    st_contact = ParagraphStyle("contact", fontName=font, fontSize=8.5, leading=12, textColor=T["muted"])
    st_h = ParagraphStyle("h", fontName=bold, fontSize=10.5, leading=14, spaceBefore=10, spaceAfter=5, textColor=T["primary"])
    st_body = ParagraphStyle("body", fontName=font, fontSize=10, leading=14, textColor=T["body"])
    st_body_b = ParagraphStyle("bodyb", fontName=bold, fontSize=10, leading=14, textColor=T["body"])
    st_small = ParagraphStyle("small", fontName=font, fontSize=9, leading=12, textColor=T["muted"])
    st_label = ParagraphStyle("label", fontName=bold, fontSize=9, leading=12, textColor=T["muted"])
    st_cell = ParagraphStyle("cell", fontName=font, fontSize=9.5, leading=13, textColor=T["body"])
    st_cell_c = ParagraphStyle("cellc", fontName=font, fontSize=9.5, leading=13, textColor=T["body"], alignment=1)
    st_cell_r = ParagraphStyle("cellr", fontName=font, fontSize=9.5, leading=13, textColor=T["body"], alignment=2)
    st_cell_rb = ParagraphStyle("cellrb", fontName=bold, fontSize=9.5, leading=13, textColor=T["body"], alignment=2)
    st_cell_b = ParagraphStyle("cellb", fontName=bold, fontSize=9.5, leading=13, textColor=T["body"])
    st_sub = ParagraphStyle("sub", fontName=font, fontSize=8, leading=10.5, textColor=T["muted"])
    st_head = ParagraphStyle("head", fontName=bold, fontSize=9.5, leading=13, textColor=T["header_text"])
    st_head_c = ParagraphStyle("headc", fontName=bold, fontSize=9.5, leading=13, textColor=T["header_text"], alignment=1)
    st_head_r = ParagraphStyle("headr", fontName=bold, fontSize=9.5, leading=13, textColor=T["header_text"], alignment=2)
    st_clause_h = ParagraphStyle("clauseh", fontName=bold, fontSize=10, leading=13, spaceBefore=8, spaceAfter=2, textColor=T["primary"])
    st_clause = ParagraphStyle("clause", fontName=font, fontSize=9.5, leading=13.5, textColor=T["body"], spaceAfter=2)

    story = []
    pad = 6

    # ---- Header: seller brand (left) | SALES CONTRACT (right) ----
    seller_name = (seller.get("name") or "").strip() or settings.company_name
    contact_lines = [p for p in (seller.get("address") or "",) if p]
    contact_lines += [
        p
        for p in (
            seller.get("email") or "",
            seller.get("phone") or "",
            seller.get("website") or "",
        )
        if p
    ]
    company_paras = [Paragraph(_esc(seller_name), st_company)] + [
        Paragraph(_esc(p), st_contact) for p in contact_lines
    ]
    logo_bytes = _load_logo()
    if logo_bytes is not None:
        brand = Image(BytesIO(logo_bytes), width=20 * mm, height=20 * mm)
        brand_col_w = 24 * mm
    else:
        brand = Paragraph("GNKER", ParagraphStyle("brand", fontName=bold, fontSize=20, leading=24, textColor=T["primary"]))
        brand_col_w = 30 * mm
    inner = Table(
        [[brand, company_paras]],
        colWidths=[brand_col_w, 108 * mm - brand_col_w],
    )
    inner.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))
    title_paras = [
        Paragraph("SALES CONTRACT", st_title),
        Paragraph("销售合同", st_subtitle),
        Paragraph(f"Contract No. {_esc(number)}", st_meta),
    ]
    sign_date_text = _fmt_date(sign_date)
    if sign_date_text:
        title_paras.append(
            Paragraph(f"Date of Signing: {sign_date_text}", st_meta)
        )
        title_paras.append(Paragraph("签订日期", st_meta))
    sign_place = (snap.get("sign_place") or "Hong Kong").strip()
    title_paras.append(Paragraph(f"Place of Signing: {_esc(sign_place)}", st_meta))
    title_paras.append(Paragraph("签订地点", st_meta))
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

    # ---- Parties: SELLER | BUYER ----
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

    seller_rows = []
    if seller_name:
        seller_rows.append(("Company", f"<b>{_esc(seller_name)}</b>"))
    if seller.get("address"):
        seller_rows.append(("Address", _esc(seller.get("address"))))
    if seller.get("email"):
        seller_rows.append(("Email", _esc(seller.get("email"))))
    if seller.get("phone"):
        seller_rows.append(("Phone", _esc(seller.get("phone"))))
    if seller.get("website"):
        seller_rows.append(("Website", _esc(seller.get("website"))))

    buyer_rows = []
    if buyer.get("company"):
        buyer_rows.append(("Company", f"<b>{_esc(buyer.get('company'))}</b>"))
    if buyer.get("person"):
        buyer_rows.append(("Attention", _esc(buyer.get("person"))))
    if buyer.get("email"):
        buyer_rows.append(("Email", _esc(buyer.get("email"))))
    if buyer.get("phone"):
        buyer_rows.append(("Phone", _esc(buyer.get("phone"))))
    if buyer.get("address"):
        buyer_rows.append(("Address", _esc(buyer.get("address"))))
    if buyer.get("country"):
        buyer_rows.append(("Country", _esc(buyer.get("country"))))
    if buyer.get("website"):
        buyer_rows.append(("Website", _esc(buyer.get("website"))))

    seller_cell = [Paragraph("SELLER / 卖方", st_label)]
    if seller_rows:
        seller_cell.append(_kv_table(seller_rows))
    buyer_cell_top = [Paragraph("BUYER / 买方", st_label)]
    if buyer_rows:
        buyer_cell_top.append(_kv_table(buyer_rows))
    parties = Table(
        [[seller_cell, buyer_cell_top]], colWidths=[86 * mm, 84 * mm]
    )
    parties.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))
    story.append(Spacer(1, 2 * mm))
    story.append(parties)

    # ---- Preamble ----
    story.append(Paragraph(
        "This Sales Contract (the \u201cContract\u201d) is entered into by and "
        "between the Seller and the Buyer as of the Date of Signing. The "
        "Seller agrees to sell, and the Buyer agrees to buy, the goods "
        "described below on the terms and conditions set out in this "
        "Contract.",
        st_body,
    ))
    story.append(Paragraph(
        "本合同（“本合同”）由卖方与买方于签订日期签署。卖方同意出售、"
        "买方同意购买下述货物，适用本合同所载条款与条件。",
        st_body,
    ))

    # ---- Goods table ----
    story.append(Spacer(1, 4 * mm))
    widths = [8 * mm, 24 * mm, 62 * mm, 12 * mm, 14 * mm, 25 * mm, 25 * mm]
    header = [
        Paragraph("#", st_head_c),
        Paragraph("SKU / Model", st_head),
        Paragraph("Product Description &amp; Specifications<br/>产品描述", st_head),
        Paragraph("Unit", st_head_c),
        Paragraph("Qty<br/>数量", st_head_r),
        Paragraph("Unit Price<br/>单价", st_head_r),
        Paragraph("Amount<br/>金额", st_head_r),
    ]
    rows = [header]
    subtotal = 0.0
    if lines:
        for i, line in enumerate(lines, 1):
            qty = int(line.get("quantity") or 0)
            unit_price = line.get("unit_price")
            amount = line.get("amount")
            if amount is None and unit_price is not None:
                amount = qty * float(unit_price)
            if amount is not None:
                subtotal += float(amount)
            desc_cell = [Paragraph(_esc(line.get("description") or ""), st_cell)]
            sub_lines = []
            if (line.get("hs_code") or "").strip():
                sub_lines.append(f"HS Code: {line['hs_code'].strip()}")
            if (line.get("packing") or "").strip():
                sub_lines.append(f"Packing: {line['packing'].strip()}")
            for sub in sub_lines:
                desc_cell.append(Paragraph(_esc(sub), st_sub))
            rows.append([
                Paragraph(str(i), st_cell_c),
                _sku_cell(line.get("sku") or "", widths[1], font, st_cell),
                desc_cell,
                Paragraph(_esc(line.get("unit") or ""), st_cell_c),
                Paragraph(str(qty), st_cell_r),
                Paragraph(_fmt_money(unit_price, currency), st_cell_r),
                Paragraph(_fmt_money(amount, currency), st_cell_r),
            ])
    else:
        amount = snap.get("header_amount")
        if amount is not None:
            subtotal = float(amount)
        rows.append([
            Paragraph("1", st_cell_c),
            Paragraph("", st_cell),
            Paragraph("Contract Amount", st_cell),
            Paragraph("", st_cell_c),
            Paragraph("1", st_cell_r),
            Paragraph(_fmt_money(amount, currency), st_cell_r),
            Paragraph(_fmt_money(amount, currency), st_cell_r),
        ])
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
        packing_metrics.append(("Total Qty", str(sum(int(l.get("quantity") or 0) for l in lines))))
    if snap.get("total_cartons") is not None:
        packing_metrics.append(("Total Cartons", str(snap["total_cartons"])))
    if snap.get("total_gw_kg") is not None:
        packing_metrics.append(("Total G.W. (kg)", _fmt_number(snap["total_gw_kg"], 2)))
    if snap.get("total_volume_cbm") is not None:
        packing_metrics.append(("Total Volume (CBM)", _fmt_number(snap["total_volume_cbm"], 3)))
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

    # ---- Cost summary ----
    grand_total = subtotal
    if _is_valued(snap.get("setup_fee")):
        grand_total += float(snap["setup_fee"])
    if _is_valued(snap.get("discount")):
        grand_total -= float(snap["discount"])
    if _is_valued(snap.get("freight")):
        grand_total += float(snap["freight"])
    summary_rows = [
        [Paragraph("Subtotal", st_cell), Paragraph(_fmt_money(subtotal, currency), st_cell_r)],
    ]
    if _is_valued(snap.get("setup_fee")):
        summary_rows.append([
            Paragraph("Setup / Sample / Customization Fee", st_cell),
            Paragraph(_fmt_money(snap["setup_fee"], currency), st_cell_r),
        ])
    if _is_valued(snap.get("discount")):
        discount_text = _fmt_money(abs(float(snap["discount"])), currency)
        summary_rows.append([
            Paragraph("Discount", st_cell),
            Paragraph(f"-{discount_text}", st_cell_r),
        ])
    if _is_valued(snap.get("freight")):
        summary_rows.append([
            Paragraph("Estimated Freight / Shipping", st_cell),
            Paragraph(_fmt_money(snap["freight"], currency), st_cell_r),
        ])
    summary_rows.append([
        Paragraph(f"<b>GRAND TOTAL ({_esc(currency)})</b>", st_cell_b),
        Paragraph(f"<b>{_fmt_money(grand_total, currency)}</b>", st_cell_rb),
    ])
    summary = Table(summary_rows, colWidths=[48 * mm, 28 * mm], hAlign="RIGHT")
    summary.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LINEABOVE", (0, -1), (-1, -1), 1, T["primary"]),
        ("BACKGROUND", (0, -1), (-1, -1), T["light"]),
    ]))
    story.append(Spacer(1, 3 * mm))
    story.append(KeepTogether(summary))

    # ---- Remarks (when filled) ----
    remarks = (snap.get("remarks") or "").strip() or (snap.get("notes") or "").strip()
    if remarks:
        story.append(Paragraph("Remarks / Special Notes", st_h))
        story.append(Paragraph(_esc(remarks), st_body))

    # ---- Terms & Conditions (bilingual clauses) ----
    story.append(Paragraph("Terms &amp; Conditions / 条款与条件", st_h))
    clause_paras = []
    for i, clause in enumerate(clauses, 1):
        title = f"{i}. {_esc(clause.get('title_en') or '')}"
        if clause.get("title_zh"):
            title += f" {_esc(clause['title_zh'])}"
        clause_paras.append(Paragraph(f"<b>{title}</b>", st_clause_h))
        if clause.get("body_en"):
            clause_paras.append(Paragraph(_esc(clause["body_en"]), st_clause))
        if clause.get("body_zh"):
            clause_paras.append(Paragraph(_esc(clause["body_zh"]), st_clause))

    # ---- Signature block ----
    seal_bytes = _load_seal(settings)
    sig_color = T["primary"]
    line_rgb = (
        round(sig_color.red * 255),
        round(sig_color.green * 255),
        round(sig_color.blue * 255),
    )

    def _buyer_cell():
        content = []
        if buyer.get("company"):
            content.append(Paragraph(f"<b>{_esc(buyer['company'])}</b>", st_body_b))
        else:
            content.append(Paragraph("Buyer / 买方", st_body_b))
        content.append(_SignatureLine(sig_color))
        content += [
            Paragraph("Authorized Signature &amp; Stamp / 授权签字盖章", st_small),
            Spacer(1, 4 * mm),
            Paragraph("Date / 日期", st_small),
            _SignatureLine(sig_color),
        ]
        return content

    def _seller_cell():
        if seal_bytes is not None:
            # Seller line + chop + contract-number watermark burned into
            # ONE raster image (same protection as the quote PDF).
            png = _sealed_issued_by_png(
                number,
                seal_bytes,
                seller_name,
                80,
                line_rgb=line_rgb,
                prefix="Seller: ",
            )
            content = [Image(BytesIO(png), width=80 * mm, height=30 * mm)]
        else:
            content = [
                Paragraph(f"Seller: {_esc(seller_name)}", st_body_b),
                _SignatureLine(sig_color),
            ]
        content += [
            Paragraph("Authorized Signature &amp; Stamp / 授权签字盖章", st_small),
            Spacer(1, 4 * mm),
            Paragraph("Date / 日期", st_small),
            _SignatureLine(sig_color),
        ]
        return content

    sig = Table(
        [[_buyer_cell(), "", _seller_cell()]],
        colWidths=[80 * mm, 10 * mm, 80 * mm],
    )
    sig.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    # Keep the last clause together with the signature block so the
    # signature is never orphaned alone on the last page.
    if clause_paras:
        story.extend(clause_paras[:-1])
        story.append(KeepTogether([clause_paras[-1], Spacer(1, 10 * mm), sig]))
    else:
        story.append(Spacer(1, 10 * mm))
        story.append(KeepTogether(sig))

    doc.build(
        story,
        canvasmaker=_numbered_canvas_factory(
            settings, font, number, doc_label="Contract No."
        ),
    )
    return buf.getvalue()
