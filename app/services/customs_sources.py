"""Free single-country customs data source registry (batch 1,
2026-12-25 plan). Code-defined 14 sources; DB state only records
pull cadence bookkeeping. Commercial sources are pulled manually
in the owner's browser (their terms ban automation); the two
official open-data sources (HMRC UK, Canada CID) auto-pull via
app.services.customs_auto_pull. Names land in the candidate queue
PENDING via the existing customs import either way.

Presenter HS 8471.60 + keywords and AIO HS 8471.41 are always
separate preset queries. ShipScout was dropped by the owner and
is not registered; Volza is a paid continuation note only.
"""

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.models import CustomsSourceState

PRESENTER_QUERY = "HS 8471.60 + presentation remote / wireless presenter / laser pointer presenter（8543.70 辅助）"
AIO_QUERY = "HS 8471.41（一体机，单独跑）"
BLIND_SPOT = "盲区：空运/小包裹/保密提单不在公开数据里，演示器分销商多走空运，海运名单产量预期低（每月/每季个位数）。"

SOURCES = [
    {
        "key": "customs-importyeti", "name": "ImportYeti", "country": "美国（海运）",
        "kind": "提单带买家名", "quota": "永久免费", "cadence_days": 30,
        "cadence_label": "每月", "account": "免注册可查",
        "url": "https://www.importyeti.com",
        "presenter_url": "https://www.importyeti.com/search?q=wireless+presenter",
        "aio_url": "https://www.importyeti.com/search?q=all-in-one+computer",
        "notes": "人工：条款§6.2禁爬站；合规自动只有官方API/MCP（需注册取key+买credits，搜索0.1/明细1 credit），未买前人工浏览器搜导入。",
    },
    {
        "key": "customs-importdoor", "name": "ImportDoor", "country": "美国（海运）",
        "kind": "提单带买家名", "quota": "每月 5 个档案，无限搜索近 1 年",
        "cadence_days": 30, "cadence_label": "每月", "account": "需免费注册",
        "url": "https://importdoor.com",
        "presenter_url": "https://importdoor.com",
        "aio_url": "https://importdoor.com",
        "notes": "人工：条款明禁crawling/scraping、无公开API（私有API须书面许可）；用5个档案深挖ImportYeti命中分销商。",
    },
    {
        "key": "customs-zauba", "name": "Zauba", "country": "美国提单 + 印度出口",
        "kind": "提单带买家名（登录解锁）", "quota": "免费登录",
        "cadence_days": 90, "cadence_label": "每季", "account": "需免费注册",
        "url": "https://www.zauba.com",
        "presenter_url": "https://www.zauba.com",
        "aio_url": "https://www.zauba.com",
        "notes": "人工：API private beta未公开，条款禁自动化批量绕限；人工查补ImportYeti盲区。",
    },
    {
        "key": "customs-sunat-pe", "name": "秘鲁 SUNAT / Aduanet", "country": "秘鲁",
        "kind": "进口带买家名", "quota": "免费公开周包（仅保留2个月）",
        "cadence_days": 7, "cadence_label": "每周（已自动周拉）", "account": "免注册",
        "auto": True,
        "url": "https://www.aduanet.gob.pe",
        "presenter_url": "https://www.aduanet.gob.pe",
        "aio_url": "https://www.aduanet.gob.pe",
        "notes": "已自动周拉官方周ZIP（DBF流式筛PART_NANDI 847160/847141，DNOMBRE带名截断40字，实测一包53家）；只保留2个月不能断拉。",
    },
    {
        "key": "customs-dian-co", "name": "哥伦比亚 DIAN", "country": "哥伦比亚",
        "kind": "进口带买家名", "quota": "免费公开门户",
        "cadence_days": 30, "cadence_label": "每月（已自动月拉）", "account": "免注册",
        "auto": True,
        "url": "https://www.dian.gov.co",
        "presenter_url": "https://www.dian.gov.co",
        "aio_url": "https://www.dian.gov.co",
        "notes": "已自动月拉最新申报切片（.zip实为7z内含xlsx，流式筛847160/847141，名+NIT，个人列不读；2026-11末片实测67家）。",
    },
    {
        "key": "customs-senae-ec", "name": "厄瓜多尔 SENAE", "country": "厄瓜多尔",
        "kind": "进口汇总（无买家名）", "quota": "免费公开CSV",
        "cadence_days": 90, "cadence_label": "每季", "account": "免注册",
        "url": "https://www.aduana.gob.ec",
        "presenter_url": "https://www.aduana.gob.ec",
        "aio_url": "https://www.aduana.gob.ec",
        "notes": "人工：官方CSV无进口商名只有量价，且开放数据门户有机器人校验不绕；具名靠Company Atlas授权。",
    },
    {
        "key": "customs-hmrc-uk", "name": "英国 HMRC Find UK Traders", "country": "英国",
        "kind": "进口商带名（官方）", "quota": "完全免费，CSV，月更",
        "cadence_days": 30, "cadence_label": "每月（已自动月拉）", "account": "免注册",
        "auto": True,
        "url": "https://www.gov.uk/government/statistics/importers-and-exporters-data-for-the-uk",
        "presenter_url": "https://www.gov.uk/government/statistics/importers-and-exporters-data-for-the-uk",
        "aio_url": "https://www.gov.uk/government/statistics/importers-and-exporters-data-for-the-uk",
        "notes": "已自动月拉（官方 OData API，近12月活跃月份排名，每 HS 上限 200 家）：847160 / 847141 分开进口商名+地址；无量/值/来源国。2027-03 停 bulk 文件不影响 API。",
    },
    {
        "key": "customs-cid-ca", "name": "加拿大 Importers Database", "country": "加拿大",
        "kind": "主要进口商带名（官方）", "quota": "政府免费，开放数据 CSV",
        "cadence_days": 90, "cadence_label": "每季（已自动季拉）", "account": "免注册",
        "auto": True,
        "url": "https://ised-isde.canada.ca/site/ised/en/canadian-importers-database",
        "presenter_url": "https://ised-isde.canada.ca/site/ised/en/canadian-importers-database",
        "aio_url": "https://ised-isde.canada.ca/site/ised/en/canadian-importers-database",
        "notes": "已自动季拉（Open Government CKAN 最新可解析年份）：HS6 847160 / 847141 分开主要进口商名+城市；数据滞后，含报关行需筛。",
    },
    {
        "key": "customs-arca-ar", "name": "阿根廷 ARCA / AImport.ar", "country": "阿根廷",
        "kind": "逐票进口带名（官方）", "quota": "免费浏览，月度公开文件",
        "cadence_days": 30, "cadence_label": "每月（已自动月拉）", "account": "免注册",
        "auto": True,
        "url": "https://aimport.ar",
        "presenter_url": "https://aimport.ar",
        "aio_url": "https://aimport.ar",
        "notes": "已自动月拉ARCA官方月ZIP（流式筛847160/847141，名30字截断无CUIT；2026-11实测127+33家）。",
    },
    {
        "key": "customs-dna-uy", "name": "乌拉圭 DNA DUA", "country": "乌拉圭",
        "kind": "申报带名（官方）", "quota": "每日公开申报文件",
        "cadence_days": 30, "cadence_label": "每月（已自动月拉）", "account": "免注册",
        "auto": True,
        "url": "https://www.aduanas.gub.uy",
        "presenter_url": "https://www.aduanas.gub.uy",
        "aio_url": "https://www.aduanas.gub.uy",
        "notes": "已自动月拉官方FTP月包XML（名+RUT+NCM；服务器出口实测通，2026-11实测82+29家）。",
    },
    {
        "key": "customs-comext-eu", "name": "欧盟 Comext", "country": "欧盟 27 国",
        "kind": "CN8 汇总定国（无买家名）", "quota": "免费官方API免账号",
        "cadence_days": 90, "cadence_label": "每季（已自动季拉）", "account": "免注册",
        "auto": True,
        "url": "https://ec.europa.eu/eurostat/comext",
        "presenter_url": "https://ec.europa.eu/eurostat/comext",
        "aio_url": "https://ec.europa.eu/eurostat/comext",
        "notes": "已自动季拉Eurostat官方API（DS-045409，847160/847141分开，partner=CN，EU各国近12月进口额排名存卡片）；只定国不产名单。",
    },
    {
        "key": "customs-ted-eu", "name": "TED 欧盟招标", "country": "欧盟",
        "kind": "招标方名", "quota": "免费 API",
        "cadence_days": 7, "cadence_label": "每周（已自动周跑）", "account": "免注册",
        "auto": True,
        "url": "https://ted.europa.eu",
        "presenter_url": "https://ted.europa.eu",
        "aio_url": "https://ted.europa.eu",
        "notes": "现状自动周跑，只跑一体机；此卡只记账，不用手动拉。",
    },
    {
        "key": "customs-company-atlas", "name": "The Company Atlas", "country": "36 市场（含亚洲）",
        "kind": "逐票申报带名（免费额度）", "quota": "50 credits/月，无卡（官方 MCP 已核实）",
        "cadence_days": 30, "cadence_label": "每月（已自动月拉）", "account": "Google 登录授权一次",
        "auto": True,
        "url": "https://www.thecompanyatlas.com/mcp/pricing",
        "presenter_url": "https://www.thecompanyatlas.com/mcp/pricing",
        "aio_url": "https://www.thecompanyatlas.com/mcp/pricing",
        "notes": "已自动月拉（官方 MCP+OAuth Google 授权）：先在工作台设置页 /settings/company-atlas 点「连接」授权一次，之后每月自动拉未被现有自动源覆盖的 12 市场（ID VN IN PH PK BD KZ UA NG KE TZ CL）×演示器847160/一体机847141分开=24/50 credits，每市场每线上限50家。无欧盟市场，补亚洲空白。",
    },
    {
        "key": "customs-export-genius", "name": "Export Genius（未核实）", "country": "36 国（样本免费）",
        "kind": "海关带名（免费档/试用）", "quota": "$0 档限量 + 7 天试用无卡（未注册实测）",
        "cadence_days": 365, "cadence_label": "一次性试用冲刺", "account": "免费注册（未核实）",
        "url": "https://www.exportgenius.in/company/plan-and-pricing",
        "presenter_url": "https://www.exportgenius.in/company/plan-and-pricing",
        "aio_url": "https://www.exportgenius.in/company/plan-and-pricing",
        "notes": "人工：条款禁scrape，API须付费+销售审批无免费档；免费档人工评估，勿多账号。",
    },
]

SOURCE_KEYS = {s["key"] for s in SOURCES}
# Sources pulled automatically (HMRC/ARCA/DNA/DIAN/Company Atlas
# monthly, Canada/Comext quarterly, Peru/TED weekly); rest manual
# with reason in notes (terms ban / heavy file / FTP untested).
AUTO_SOURCE_KEYS = {s["key"] for s in SOURCES if s.get("auto")}
SOURCE_LABELS = {s["key"]: s["name"] for s in SOURCES}
GENERIC_SOURCE = "customs-data"


def normalize_source(source: str) -> str:
    """Only registered source keys (or the generic legacy tag) may
    be stamped on candidates; anything else falls back generic."""
    source = (source or "").strip()
    return source if source in SOURCE_KEYS or source == GENERIC_SOURCE else GENERIC_SOURCE


def source_label(source: str) -> str:
    return SOURCE_LABELS.get(source, "海关数据")


def registry(db: Session, now: datetime | None = None) -> list[dict]:
    """14 source cards merged with pull state; due = never pulled
    or next_due passed (TED excluded, it auto-runs weekly)."""
    now = now or datetime.utcnow()
    states = {s.source_key: s for s in db.query(CustomsSourceState).all()}
    cards = []
    for src in SOURCES:
        st = states.get(src["key"])
        last = st.last_pulled_at if st else None
        nxt = st.next_due_at if st else None
        due = src["key"] != "customs-ted-eu" and (nxt is None or nxt <= now)
        cards.append({
            **src,
            "auto": src["key"] in AUTO_SOURCE_KEYS,
            "presenter_query": PRESENTER_QUERY,
            "aio_query": AIO_QUERY,
            "blind_spot": BLIND_SPOT,
            "account_status": (st.account_status if st else "") or src["account"],
            "last_pulled_at": last,
            "next_due_at": nxt,
            "last_output_count": st.last_output_count if st else 0,
            "total_output": st.total_output if st else 0,
            "last_summary": (st.last_summary if st else "") or "",
            "due": due,
        })
    return cards


def _state(db: Session, key: str) -> CustomsSourceState:
    if key not in SOURCE_KEYS:
        raise ValueError("unknown customs source")
    st = db.query(CustomsSourceState).filter_by(source_key=key).first()
    if st is None:
        st = CustomsSourceState(source_key=key)
        db.add(st)
        db.flush()
    return st


def mark_pulled(db: Session, key: str, output_count: int,
                now: datetime | None = None,
                summary: str = "") -> CustomsSourceState:
    now = now or datetime.utcnow()
    src = next(s for s in SOURCES if s["key"] == key) if key in SOURCE_KEYS else None
    if src is None:
        raise ValueError("unknown customs source")
    st = _state(db, key)
    st.last_pulled_at = now
    st.next_due_at = now + timedelta(days=src["cadence_days"])
    st.last_output_count = max(0, int(output_count or 0))
    st.total_output = (st.total_output or 0) + st.last_output_count
    if summary:
        st.last_summary = summary[:4000]
    db.commit()
    return st


def set_account_status(db: Session, key: str, status: str) -> CustomsSourceState:
    st = _state(db, key)
    st.account_status = (status or "").strip()[:100]
    db.commit()
    return st