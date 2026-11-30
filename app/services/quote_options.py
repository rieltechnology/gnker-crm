"""Option lists, validation and guidance for the quote form's trade
fields (Incoterms, ports, shipping method, order type).

Everything here is data the user picks from — no secrets, no live
lookups. Stored values stay plain strings (the Quote columns are
String); the dropdowns only constrain what the form offers, and a
value an older quote already carries stays selectable on edit even
when it is not on the list (the form renders it as an extra option
and the validators accept a quote's own stored value).

Ports stay free text (input + datalist): the lists below are
suggestions, and a port off the list can still be typed in.
"""

# ---- Incoterms 2020 (ICC): the full set of 11 rules. ----
INCOTERMS_2020 = [
    "EXW", "FCA", "CPT", "CIP", "DAP", "DPU", "DDP", "FAS", "FOB", "CFR", "CIF",
]

# ---- Shipping method: the stored value is the English term printed
# on the quote PDF; the form shows the Chinese label next to it. ----
SHIPPING_METHODS = [
    ("Air Freight", "空运"),
    ("Ocean Freight", "海运"),
    ("Express Courier", "快递"),
]

# ---- Order type: the stored value is the English term printed on
# the PDF. "Sample Order" is the value the form placeholder and the
# tests have always used; Bulk / Custom / Small mirror the template
# A/B descriptions in app/models/quote.py (A = standard B2B bulk,
# B = customisation / small order / sample). ----
ORDER_TYPES = [
    ("Bulk Order", "批量订单"),
    ("Sample Order", "样品单"),
    ("Custom Order", "定制订单"),
    ("Small Order", "小单"),
]

# ---- Port of loading: major Chinese export ports. The stored value
# is the English name printed on the PDF; the label is the Chinese
# name shown in the suggestion list. ----
LOADING_PORTS = [
    ("Shenzhen", "深圳"),
    ("Ningbo", "宁波"),
    ("Shanghai", "上海"),
    ("Guangzhou", "广州"),
    ("Xiamen", "厦门"),
    ("Qingdao", "青岛"),
    ("Tianjin", "天津"),
    ("Dalian", "大连"),
    ("Fuzhou", "福州"),
    ("Nanjing", "南京"),
    ("Lianyungang", "连云港"),
    ("Nansha", "南沙"),
]

# ---- Destination port: major world ports, grouped by region.
# The stored value is the English name; the label is the country
# shown in the suggestion list. ----
DESTINATION_PORTS = [
    # 北美西海岸
    ("Los Angeles", "美国"),
    ("Long Beach", "美国"),
    ("Oakland", "美国"),
    ("Seattle", "美国"),
    ("Tacoma", "美国"),
    ("Vancouver", "加拿大"),
    ("Prince Rupert", "加拿大"),
    ("Manzanillo", "墨西哥"),
    # 北美东海岸 / 墨西哥湾
    ("New York/New Jersey", "美国"),
    ("Savannah", "美国"),
    ("Charleston", "美国"),
    ("Norfolk", "美国"),
    ("Baltimore", "美国"),
    ("Boston", "美国"),
    ("Miami", "美国"),
    ("Jacksonville", "美国"),
    ("Houston", "美国"),
    ("New Orleans", "美国"),
    ("Montreal", "加拿大"),
    ("Halifax", "加拿大"),
    # 加勒比 / 中美洲
    ("Kingston", "牙买加"),
    ("Balboa", "巴拿马"),
    ("Colon", "巴拿马"),
    ("Cartagena", "哥伦比亚"),
    ("Puerto Limon", "哥斯达黎加"),
    # 南美洲
    ("Santos", "巴西"),
    ("Rio de Janeiro", "巴西"),
    ("Paranagua", "巴西"),
    ("Itajai", "巴西"),
    ("Salvador", "巴西"),
    ("Buenos Aires", "阿根廷"),
    ("Montevideo", "乌拉圭"),
    ("Valparaiso", "智利"),
    ("San Antonio", "智利"),
    ("Callao", "秘鲁"),
    ("Guayaquil", "厄瓜多尔"),
    ("Buenaventura", "哥伦比亚"),
    # 北欧
    ("Rotterdam", "荷兰"),
    ("Antwerp", "比利时"),
    ("Hamburg", "德国"),
    ("Bremerhaven", "德国"),
    ("Felixstowe", "英国"),
    ("London Gateway", "英国"),
    ("Southampton", "英国"),
    ("Liverpool", "英国"),
    ("Le Havre", "法国"),
    ("Gdansk", "波兰"),
    ("Gdynia", "波兰"),
    ("Gothenburg", "瑞典"),
    ("Aarhus", "丹麦"),
    ("Dublin", "爱尔兰"),
    # 地中海 / 黑海
    ("Algeciras", "西班牙"),
    ("Valencia", "西班牙"),
    ("Barcelona", "西班牙"),
    ("Genoa", "意大利"),
    ("La Spezia", "意大利"),
    ("Gioia Tauro", "意大利"),
    ("Piraeus", "希腊"),
    ("Thessaloniki", "希腊"),
    ("Istanbul", "土耳其"),
    ("Izmir", "土耳其"),
    ("Mersin", "土耳其"),
    ("Koper", "斯洛文尼亚"),
    ("Marsaxlokk", "马耳他"),
    # 中东
    ("Jebel Ali", "阿联酋"),
    ("Abu Dhabi", "阿联酋"),
    ("Doha", "卡塔尔"),
    ("Dammam", "沙特"),
    ("Jeddah", "沙特"),
    ("Aqaba", "约旦"),
    ("Salalah", "阿曼"),
    ("Sohar", "阿曼"),
    ("Shuwaikh", "科威特"),
    ("Khalifa Bin Salman", "巴林"),
    # 非洲
    ("Durban", "南非"),
    ("Cape Town", "南非"),
    ("Port Elizabeth", "南非"),
    ("Mombasa", "肯尼亚"),
    ("Dar es Salaam", "坦桑尼亚"),
    ("Lagos", "尼日利亚"),
    ("Tema", "加纳"),
    ("Abidjan", "科特迪瓦"),
    ("Dakar", "塞内加尔"),
    ("Casablanca", "摩洛哥"),
    ("Tangier Med", "摩洛哥"),
    ("Alexandria", "埃及"),
    ("Port Said", "埃及"),
    ("Djibouti", "吉布提"),
    # 南亚
    ("Nhava Sheva", "印度"),
    ("Mundra", "印度"),
    ("Chennai", "印度"),
    ("Kolkata", "印度"),
    ("Colombo", "斯里兰卡"),
    ("Chittagong", "孟加拉"),
    ("Karachi", "巴基斯坦"),
    # 东南亚
    ("Singapore", "新加坡"),
    ("Port Klang", "马来西亚"),
    ("Tanjung Pelepas", "马来西亚"),
    ("Penang", "马来西亚"),
    ("Laem Chabang", "泰国"),
    ("Bangkok", "泰国"),
    ("Ho Chi Minh City", "越南"),
    ("Haiphong", "越南"),
    ("Jakarta", "印尼"),
    ("Surabaya", "印尼"),
    ("Manila", "菲律宾"),
    # 东亚
    ("Busan", "韩国"),
    ("Incheon", "韩国"),
    ("Tokyo", "日本"),
    ("Yokohama", "日本"),
    ("Osaka", "日本"),
    ("Kobe", "日本"),
    ("Nagoya", "日本"),
    ("Kaohsiung", "中国台湾"),
    ("Keelung", "中国台湾"),
    ("Hong Kong", "中国香港"),
    # 大洋洲
    ("Sydney", "澳大利亚"),
    ("Melbourne", "澳大利亚"),
    ("Brisbane", "澳大利亚"),
    ("Fremantle", "澳大利亚"),
    ("Auckland", "新西兰"),
    ("Tauranga", "新西兰"),
]


# ---- Validation (HTML form only) ----

def _clean(value):
    return (value or "").strip()


def _valid(value, allowed, current=""):
    """Blank is always allowed (the field is optional); otherwise the
    value must be on the list — or be the quote's own stored value,
    so an older quote never becomes uneditable."""
    value = _clean(value)
    if not value:
        return True
    if value in allowed:
        return True
    return bool(current) and value == _clean(current)


def validate_trade_fields(payload, current=None):
    """Check the three dropdown fields of the quote form. Returns a
    list of Chinese error strings (empty = valid). `current` is the
    quote being edited (None on create) — its stored values stay
    legal even when they are not on today's lists.

    The JSON API is deliberately not validated here: it has always
    accepted free-form values (e.g. "DHL Express"), and existing
    tests rely on that."""
    current = current or {}
    errors = []
    incoterms = _clean(payload.get("incoterms")).upper()
    if not _valid(
        incoterms, INCOTERMS_2020, (_clean(current.get("incoterms"))).upper()
    ):
        errors.append(
            "Incoterms 只能从下拉列表里选（EXW、FCA、CPT、CIP、DAP、DPU、DDP、FAS、FOB、CFR、CIF）。"
        )
    if not _valid(
        payload.get("shipping_method"),
        {v for v, _ in SHIPPING_METHODS},
        current.get("shipping_method"),
    ):
        errors.append("运输方式只能从下拉列表里选（空运 / 海运 / 快递）。")
    if not _valid(
        payload.get("order_type"),
        {v for v, _ in ORDER_TYPES},
        current.get("order_type"),
    ):
        errors.append("订单类型只能从下拉列表里选（批量订单 / 样品单 / 定制订单 / 小单）。")
    return errors


# ---- Right-hand guidance for the quote form ----
# Plain-Chinese explanations of the trade terms on the form. Bodies
# are author-written HTML (not user input) and are rendered as-is by
# the guidance partial. Other pages reuse the partial with their own
# sections; this list is quote-specific.

QUOTE_GUIDE_SECTIONS = [
    {
        "title": "Incoterms 是什么",
        "body": (
            "<p>国际贸易术语，定的是<strong>运费谁付、风险从哪一刻起由买家承担</strong>。"
            "一共 11 条，分四组，记住分组就够了。默认选 <strong>FOB</strong>，大多数订单都用它。</p>"
        ),
    },
    {
        "title": "11 条 Incoterms 怎么选",
        "body": (
            "<ul>"
            "<li><strong>E 组 · EXW（工厂交货）</strong>：买家自己到工厂提货，运费、出口报关全是买家的；卖家最省事。</li>"
            "<li><strong>F 组 · FCA / FAS / FOB</strong>：卖家把货交到买家指定的地方——FCA 是交给承运人，FAS 是放到船边，"
            "FOB 是装上船；<strong>从交货那一刻起风险归买家，运费买家付</strong>。</li>"
            "<li><strong>C 组 · CFR / CIF / CPT / CIP</strong>：卖家付运费（CIF、CIP 还要买保险），但<strong>风险在装运港交货时就转给买家了</strong>"
            "——货在海上出事，买家找保险公司，不是找卖家。</li>"
            "<li><strong>D 组 · DAP / DPU / DDP</strong>：卖家把货送到买家指定的目的地才交货，运费、风险都是卖家的；"
            "DDP 还要卖家办进口清关、交进口税。</li>"
            "</ul>"
            "<p>最常用：<strong>FOB</strong>（买家自己订船、付海运费）和 <strong>CIF</strong>（卖家包运费加保险，适合买家不想管运输时）。"
            "不确定就选 FOB。</p>"
        ),
    },
    {
        "title": "装运港 / 目的港",
        "body": (
            "<p><strong>装运港</strong>：货从中国哪个港口出运，选离工厂最近的大港就行——深圳、宁波、上海最常用。"
            "列表里没有的直接打字填。</p>"
            "<p><strong>目的港</strong>：买家收货的港口，一般是买家所在国的港口。在框里打字就能搜索定位"
            "（比如打 Los 就会出洛杉矶），列表里没有的直接打字填。</p>"
        ),
    },
    {
        "title": "运输方式",
        "body": (
            "<ul>"
            "<li><strong>空运 Air Freight</strong>：最快（几天到），运费最贵，适合小批量、赶时间的货。</li>"
            "<li><strong>海运 Ocean Freight</strong>：最便宜，慢（几周），适合大批量、不赶时间的货。</li>"
            "<li><strong>快递 Express Courier</strong>：门到门（DHL、FedEx、UPS 这类），适合样品和小件，运费按重量算。</li>"
            "</ul>"
        ),
    },
    {
        "title": "订单类型",
        "body": (
            "<ul>"
            "<li><strong>批量订单 Bulk Order</strong>：正式大货订单，走模板 A。</li>"
            "<li><strong>样品单 Sample Order</strong>：先打样或小量试单，看质量再下大货。</li>"
            "<li><strong>定制订单 Custom Order</strong>：按客户要求改款、印 LOGO、换包装，走模板 B。</li>"
            "<li><strong>小单 Small Order</strong>：数量少的正式订单，走模板 B。</li>"
            "</ul>"
        ),
    },
    {
        "title": "报价模板 A / B",
        "body": (
            "<p><strong>A · 标准 B2B 批量</strong>：大货订单用，有港口、运费等完整条款。"
            "<strong>B · 定制 / 小单 / 样品</strong>：定制、小批量、样品单用，条款更简单。</p>"
        ),
    },
]
