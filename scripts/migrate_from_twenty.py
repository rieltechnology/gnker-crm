"""One-way migration from Twenty CRM into gnker-crm.

Reads from Twenty (SELECT only — never writes to Twenty) and writes into
this app's database. Run on the server from the deployed checkout:

    TWENTY_DATABASE_URL=postgresql://... \
    TARGET_DATABASE_URL=postgresql://... \
    python scripts/migrate_from_twenty.py [--dry-run]

    --dry-run   count and map everything, write nothing.
    --mapping   path to the idempotency record (default
                /opt/gnker-crm/migration/mapping-twenty.json). Re-runs skip
                rows already recorded there, so the script is safe to run
                twice. The mapping file lives on the server, never in the
                repo.

What moves (live rows only — Twenty soft-deleted rows are skipped):
    mail accounts  -> placeholder MailAccount rows ("Twenty 存档", no
                      credentials; the user reconnects each mailbox in
                      place, which reuses the row, so synced messages
                      dedup by (account, provider_id) as usual)
    companies      -> companies
    people         -> people (linked to the migrated company)
    opportunities  -> opportunities (stage mapped by name)
    quotes         -> quotes (needs a migrated opportunity)
    registry       -> external_link_platforms (all fields except the
                      login account/password columns: the target has no
                      such fields, and passwords never move)
    messages       -> messages (history, provider/external ids kept so a
                      later reconnect does not re-import them)
    tasks          -> tasks
    notes          -> notes (only when linked to a migrated company)
    attachments    -> NOT moved: file bodies are not retrievable
                      (fullPath empty, nothing in Twenty local storage);
                      counted as skipped, metadata only in the report.

No real data lives in this file: table/column names and enum mappings
are schema, row data is never hard-coded. Counts (never names, emails
or amounts) go to stdout and to the summary JSON next to the mapping
file.
"""

import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy import create_engine, text  # noqa: E402

WS = "workspace_ebigbxut4vk78ho0ytxrquba0"

# Twenty opportunity stage -> gnker-crm OpportunityStage value.
STAGE_MAP = {
    "NEW": "询盘",
    "SCREENING": "已确认",
    "PROPOSAL": "报价已发",
    "MEETING": "谈判",
    "CUSTOMER": "成交",
}

# Twenty registry status/value enums -> gnker-crm values.
LINK_STATUS_MAP = {
    "DAI_SHEN_HE": "待审核",
    "YI_SHANG_XIAN": "已上线",
    "PAI_DUI_ZHONG": "排队中",
    "DAI_ZHU_CE": "待注册",
    "YI_TIAO_GUO": "已跳过",
}
LINK_VALUE_MAP = {"GAO": "高", "ZHONG": "中", "DI": "低", "WU": "无"}
LINK_TYPE_MAP = {
    "MU_LU": "目录",
    "NEI_RONG_ZHAN": "内容站",
    "SHE_MEI": "社媒",
    "ZHE_KOU_ZHAN": "折扣站",
    "PIN_PAI_ZI_LIAO": "品牌资料",
}

# Gmail labels / IMAP folders as Twenty recorded them -> gnker-crm folder.
def _map_folder(raw: str, is_gmail: bool) -> str:
    name = (raw or "").strip()
    upper = name.upper()
    if upper in ("SENT", "SENT MESSAGES"):
        return "Sent"
    if upper in ("TRASH", "DELETED"):
        return "Trash"
    if upper == "SPAM":
        return "Spam"
    if upper == "DRAFT" or upper == "DRAFTS":
        return "Draft"
    if upper == "INBOX":
        return "INBOX"
    if is_gmail:
        # Gmail labels (UNREAD, IMPORTANT, CATEGORY_*, STARRED, ...) are
        # not folders: the message itself lives in the inbox.
        return "INBOX"
    return name or "INBOX"


_FOLDER_PRIORITY = ["INBOX", "Sent", "Draft", "Trash", "Spam"]


def _pick_folder(names: list[str], is_gmail: bool) -> str:
    mapped = [_map_folder(n, is_gmail) for n in names if (n or "").strip()]
    if not mapped:
        return "INBOX"
    for want in _FOLDER_PRIORITY:
        if want in mapped:
            return want
    return mapped[0]


def _naive_utc(value):
    """timestamptz -> naive UTC datetime (the app stores naive UTC)."""
    if value is None:
        return None
    if getattr(value, "tzinfo", None) is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _micros_to_amount(micros):
    if micros is None:
        return None
    return float(Decimal(str(micros)) / Decimal(1_000_000))


def _host_of(url: str) -> str:
    try:
        return (urlparse(url or "").hostname or "").lower()
    except Exception:
        return ""


def _domain_of(addr: str) -> str:
    return (addr or "").rsplit("@", 1)[-1].strip().lower() if "@" in (addr or "") else ""


class Reporter:
    """Per-entity counts: migrated / skipped by reason / failed."""

    def __init__(self):
        self.rows = {}

    def entity(self, name: str, total: int):
        self.rows[name] = {
            "total_live": total,
            "migrated": 0,
            "skipped": Counter(),
            "failed": Counter(),
        }
        return self.rows[name]

    def print(self):
        print("\n== migration summary ==")
        for name, r in self.rows.items():
            skipped = dict(r["skipped"])
            failed = dict(r["failed"])
            print(
                f"{name}: live={r['total_live']} migrated={r['migrated']} "
                f"skipped={skipped} failed={failed}"
            )


class Mapping:
    """Twenty UUID -> new id, per entity. JSON on the server, never in git."""

    def __init__(self, path: Path):
        self.path = path
        self.data = {}
        if path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                self.data = {}

    def get(self, entity: str, twenty_id) -> int | None:
        if twenty_id is None:
            return None
        return self.data.get(entity, {}).get(str(twenty_id))

    def put(self, entity: str, twenty_id, new_id: int) -> None:
        self.data.setdefault(entity, {})[str(twenty_id)] = new_id

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(self.path)


class Migrator:
    def __init__(self, twenty_engine, target_session, mapping: Mapping, dry_run: bool, read_ids: set[str]):
        self.tw = twenty_engine
        self.db = target_session
        self.mapping = mapping
        self.dry_run = dry_run
        self.read_ids = read_ids
        self.reporter = Reporter()
        # Target lookups built once per run.
        self._companies_by_id = {}
        self._people_by_email = {}

    # ---- helpers -----------------------------------------------------

    def _q(self, sql: str, **params):
        with self.tw.connect() as conn:
            return conn.execute(text(sql), params).mappings().all()

    def _one(self, sql: str, **params):
        with self.tw.connect() as conn:
            return conn.execute(text(sql), params).mappings().first()

    def _table_columns(self, schema: str, table: str) -> set[str]:
        """Column names that actually exist (Twenty versions drift)."""
        with self.tw.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = :schema AND table_name = :table"
                ),
                {"schema": schema, "table": table},
            ).all()
        return {r[0] for r in rows}

    def _rows(self, schema: str, table: str, desired: list[str],
              where: str = "", order_by: str = "", params: dict | None = None):
        """SELECT the desired columns that exist; missing ones come back
        as None so one renamed column cannot kill the whole migration."""
        existing = self._table_columns(schema, table)
        cols = [c for c in desired if c in existing]
        if not cols:
            return []
        quoted = ", ".join(f'"{c}"' for c in cols)
        sql = f'SELECT {quoted} FROM {schema}."{table}"'
        if where:
            sql += f" WHERE {where}"
        if order_by:
            sql += f" ORDER BY {order_by}"
        with self.tw.connect() as conn:
            raw = conn.execute(text(sql), params or {}).mappings().all()
        return [
            {c: dict(r).get(c) for c in desired} for r in raw
        ]

    def _target_exists(self, model, row_id: int) -> bool:
        return self.db.get(model, row_id) is not None

    def _save_mapping(self):
        if not self.dry_run:
            self.mapping.save()

    # ---- mail accounts ----------------------------------------------

    def migrate_mail_accounts(self):
        from app.models import MailAccount, MailProvider

        rows = self._rows("core", "messageChannel", ["id", "handle", "type"],
                          order_by="handle")
        rep = self.reporter.entity("mail_accounts", len(rows))
        seen_emails: set[str] = set()
        for row in rows:
            email = (row["handle"] or "").strip().lower()
            if not email:
                rep["skipped"]["no email"] += 1
                continue
            if _domain_of(email).endswith(".invalid"):
                # Twenty's demo channel (ch_...@demo.invalid): not a real
                # mailbox, nothing to archive.
                rep["skipped"]["demo/invalid channel"] += 1
                continue
            if email in seen_emails:
                rep["skipped"]["duplicate channel"] += 1
                continue
            seen_emails.add(email)
            existing_id = self.mapping.get("mail_accounts", email)
            if existing_id and self._target_exists(MailAccount, existing_id):
                rep["skipped"]["already migrated"] += 1
                continue
            provider = (
                MailProvider.GMAIL if _domain_of(email) == "gmail.com"
                else MailProvider.IMAP_SMTP
            )
            if self.dry_run:
                # Record a placeholder id so downstream entities (messages)
                # can resolve their account in a dry run; never saved.
                self.mapping.put("mail_accounts", email, -1)
                rep["migrated"] += 1
                continue
            account = (
                self.db.query(MailAccount).filter(MailAccount.email == email).first()
            )
            if account is None:
                account = MailAccount(
                    name="Twenty 存档",
                    provider=provider,
                    email=email,
                    can_send=False,
                    credentials_encrypted="",
                )
                self.db.add(account)
                self.db.flush()
            self.mapping.put("mail_accounts", email, account.id)
            rep["migrated"] += 1
        if not self.dry_run:
            self.db.commit()
            self._save_mapping()

    def _account_id_for(self, email: str) -> int | None:
        return self.mapping.get("mail_accounts", (email or "").strip().lower())

    # ---- companies ----------------------------------------------------

    def migrate_companies(self):
        from app.models import Company

        rows = self._rows(
            WS,
            "company",
            ["id", "name", "domainNamePrimaryLinkUrl", "addressAddressStreet1",
             "addressAddressStreet2", "addressAddressCity", "addressAddressState",
             "addressAddressPostcode", "addressAddressCountry", "guoJia",
             "createdAt", "updatedAt"],
            '"deletedAt" IS NULL',
            '"createdAt"',
        )
        rep = self.reporter.entity("companies", len(rows))
        for row in rows:
            twenty_id = str(row["id"])
            existing_id = self.mapping.get("companies", twenty_id)
            if existing_id and self._target_exists(Company, existing_id):
                rep["skipped"]["already migrated"] += 1
                continue
            name = (row["name"] or "").strip()
            website = (row["domainNamePrimaryLinkUrl"] or "").strip()
            if not name:
                name = _host_of(website)
            if not name:
                rep["skipped"]["no name"] += 1
                continue
            country = (
                (row["guoJia"] or "").strip()
                or (row["addressAddressCountry"] or "").strip()
            )
            address_parts = [
                (row[k] or "").strip()
                for k in (
                    "addressAddressStreet1",
                    "addressAddressStreet2",
                    "addressAddressCity",
                    "addressAddressState",
                    "addressAddressPostcode",
                    "addressAddressCountry",
                )
            ]
            address_parts = [p for p in address_parts if p]
            notes = f"地址：{', '.join(address_parts)}" if address_parts else ""
            if self.dry_run:
                # Placeholder id so downstream entities can resolve this
                # row in a dry run; never written to the mapping file.
                self.mapping.put("companies", twenty_id, -1)
                rep["migrated"] += 1
                continue
            company = Company(
                name=name[:255],
                website=website[:255],
                country=country[:100],
                type="",
                source="",
                notes=notes,
                created_at=_naive_utc(row["createdAt"]) or datetime.utcnow(),
                updated_at=_naive_utc(row["updatedAt"]) or datetime.utcnow(),
            )
            self.db.add(company)
            self.db.flush()
            self.mapping.put("companies", twenty_id, company.id)
            self._companies_by_id[company.id] = company
            rep["migrated"] += 1
        if not self.dry_run:
            self.db.commit()
            self._save_mapping()

    # ---- people ---------------------------------------------------------

    def migrate_people(self):
        from app.models import Person

        rows = self._rows(
            WS,
            "person",
            ["id", "companyId", "nameFirstName", "nameLastName",
             "emailsPrimaryEmail", "jobTitle", "phonesPrimaryPhoneNumber",
             "phonesPrimaryPhoneCallingCode", "createdAt"],
            '"deletedAt" IS NULL',
            '"createdAt"',
        )
        rep = self.reporter.entity("people", len(rows))
        for row in rows:
            twenty_id = str(row["id"])
            existing_id = self.mapping.get("people", twenty_id)
            if existing_id and self._target_exists(Person, existing_id):
                rep["skipped"]["already migrated"] += 1
                continue
            company_id = self.mapping.get("companies", row["companyId"])
            if not company_id:
                rep["skipped"]["company not migrated"] += 1
                continue
            name = f"{(row['nameFirstName'] or '').strip()} {(row['nameLastName'] or '').strip()}".strip()
            if not name:
                rep["skipped"]["no name"] += 1
                continue
            number = (row["phonesPrimaryPhoneNumber"] or "").strip()
            calling = (row["phonesPrimaryPhoneCallingCode"] or "").strip()
            phone = f"+{calling} {number}".strip() if calling and number else number
            if self.dry_run:
                # Placeholder id so downstream entities can resolve this
                # row in a dry run; never written to the mapping file.
                self.mapping.put("people", twenty_id, -1)
                rep["migrated"] += 1
                continue
            person = Person(
                company_id=company_id,
                name=name[:255],
                email=(row["emailsPrimaryEmail"] or "").strip()[:255],
                phone=phone[:100],
                title=(row["jobTitle"] or "").strip()[:255],
                created_at=_naive_utc(row["createdAt"]) or datetime.utcnow(),
            )
            self.db.add(person)
            self.db.flush()
            self.mapping.put("people", twenty_id, person.id)
            rep["migrated"] += 1
        if not self.dry_run:
            self.db.commit()
            self._save_mapping()

    # ---- opportunities ----------------------------------------------------

    def migrate_opportunities(self):
        from app.models import Opportunity
        from app.models.opportunity import OpportunityStage

        rows = self._rows(
            WS,
            "opportunity",
            ["id", "name", "amountAmountMicros", "amountCurrencyCode",
             "closeDate", "companyId", "pointOfContactId", "stage",
             "laiYuanWangZhanPrimaryLinkUrl", "createdAt", "updatedAt"],
            '"deletedAt" IS NULL',
            '"createdAt"',
        )
        rep = self.reporter.entity("opportunities", len(rows))
        for row in rows:
            twenty_id = str(row["id"])
            existing_id = self.mapping.get("opportunities", twenty_id)
            if existing_id and self._target_exists(Opportunity, existing_id):
                rep["skipped"]["already migrated"] += 1
                continue
            stage_value = STAGE_MAP.get((row["stage"] or "").strip())
            if stage_value is None:
                rep["skipped"][f"unknown stage {row['stage']}"] += 1
                continue
            company_id = self.mapping.get("companies", row["companyId"])
            if not company_id:
                rep["skipped"]["company not migrated"] += 1
                continue
            person_id = self.mapping.get("people", row["pointOfContactId"])
            close = _naive_utc(row["closeDate"])
            source_url = (row["laiYuanWangZhanPrimaryLinkUrl"] or "").strip()
            notes = f"来源：{source_url}" if source_url else ""
            if self.dry_run:
                # Placeholder id so downstream entities can resolve this
                # row in a dry run; never written to the mapping file.
                self.mapping.put("opportunities", twenty_id, -1)
                rep["migrated"] += 1
                continue
            opp = Opportunity(
                company_id=company_id,
                person_id=person_id,
                title=(row["name"] or "").strip()[:255] or "未命名商机",
                stage=OpportunityStage(stage_value),
                amount=_micros_to_amount(row["amountAmountMicros"]),
                currency=(row["amountCurrencyCode"] or "USD")[:3],
                expected_close_date=close.date() if close else None,
                notes=notes,
                created_at=_naive_utc(row["createdAt"]) or datetime.utcnow(),
                updated_at=_naive_utc(row["updatedAt"]) or datetime.utcnow(),
            )
            self.db.add(opp)
            self.db.flush()
            self.mapping.put("opportunities", twenty_id, opp.id)
            rep["migrated"] += 1
        if not self.dry_run:
            self.db.commit()
            self._save_mapping()

    # ---- quotes ------------------------------------------------------------

    def migrate_quotes(self):
        from app.models import Quote

        rows = self._rows(
            WS,
            "_baoJie",
            ["id", "baoJieBianHao", "biZhongJinEAmountMicros",
             "biZhongJinECurrencyCode", "youXiaoQi", "incoterms", "moq",
             "fuKuanFangShi", "wenJianLianJiePrimaryLinkUrl", "keHuId",
             "lianXiRenId", "shangJiId", "createdAt"],
            '"deletedAt" IS NULL',
            '"createdAt"',
        )
        rep = self.reporter.entity("quotes", len(rows))
        for row in rows:
            twenty_id = str(row["id"])
            existing_id = self.mapping.get("quotes", twenty_id)
            if existing_id and self._target_exists(Quote, existing_id):
                rep["skipped"]["already migrated"] += 1
                continue
            number = (row["baoJieBianHao"] or "").strip()
            if not number:
                rep["skipped"]["no quote number"] += 1
                continue
            opportunity_id = self.mapping.get("opportunities", row["shangJiId"])
            if not opportunity_id:
                rep["skipped"]["opportunity not migrated"] += 1
                continue
            moq = row["moq"]
            moq_int = int(round(float(moq))) if moq is not None else None
            if self.dry_run:
                # Placeholder id so downstream entities can resolve this
                # row in a dry run; never written to the mapping file.
                self.mapping.put("quotes", twenty_id, -1)
                rep["migrated"] += 1
                continue
            existing_number = (
                self.db.query(Quote).filter(Quote.quote_number == number).first()
            )
            if existing_number is not None:
                rep["skipped"]["duplicate quote number"] += 1
                continue
            quote = Quote(
                opportunity_id=opportunity_id,
                quote_number=number[:100],
                amount=_micros_to_amount(row["biZhongJinEAmountMicros"]),
                currency=(row["biZhongJinECurrencyCode"] or "USD")[:3],
                valid_until=_naive_utc(row["youXiaoQi"]).date()
                if row["youXiaoQi"]
                else None,
                incoterms=(str(row["incoterms"]) if row["incoterms"] else "")[:10],
                moq=moq_int,
                payment_terms=(str(row["fuKuanFangShi"]) if row["fuKuanFangShi"] else "")[:100],
                file_url=(row["wenJianLianJiePrimaryLinkUrl"] or "").strip()[:500],
                notes="",
                created_at=_naive_utc(row["createdAt"]) or datetime.utcnow(),
            )
            self.db.add(quote)
            self.db.flush()
            self.mapping.put("quotes", twenty_id, quote.id)
            rep["migrated"] += 1
        if not self.dry_run:
            self.db.commit()
            self._save_mapping()

    # ---- registry ------------------------------------------------------------

    def migrate_registry(self):
        from app.models import ExternalLinkPlatform
        from app.models.external_link import LinkStatus, LinkValue

        rows = self._rows(
            WS,
            "_externalLinkPlatform",
            ["id", "pingTaiMing", "wangZhiPrimaryLinkUrl", "zhuangTai",
             "jieZhi", "leiXing", "shangXianLianJiePrimaryLinkUrl",
             "zhuCeYouXiang", "tiJiaoRiQi", "beiZhuMarkdown", "beiZhuBlocknote",
             "suoShuZhanDian", "createdAt", "updatedAt"],
            '"deletedAt" IS NULL',
            '"createdAt"',
        )
        rep = self.reporter.entity("external_link_platforms", len(rows))
        for row in rows:
            twenty_id = str(row["id"])
            existing_id = self.mapping.get("registry", twenty_id)
            if existing_id and self._target_exists(ExternalLinkPlatform, existing_id):
                rep["skipped"]["already migrated"] += 1
                continue
            name = (row["pingTaiMing"] or "").strip()
            url = (row["wangZhiPrimaryLinkUrl"] or "").strip()
            if not name:
                name = _host_of(url)
            if not name:
                rep["skipped"]["no name"] += 1
                continue
            status_raw = (row["zhuangTai"] or "").strip()
            if not status_raw:
                # Empty status means "not yet triaged" in the registry.
                status_value = "排队中"
            else:
                status_value = LINK_STATUS_MAP.get(status_raw)
            if status_value is None:
                rep["skipped"][f"unknown status {row['zhuangTai']}"] += 1
                continue
            value_raw = (row["jieZhi"] or "").strip()
            value_value = LINK_VALUE_MAP.get(value_raw, "中")
            note_parts = []
            type_label = LINK_TYPE_MAP.get((row["leiXing"] or "").strip())
            if type_label:
                note_parts.append(f"类型：{type_label}")
            live_url = (row["shangXianLianJiePrimaryLinkUrl"] or "").strip()
            if live_url:
                note_parts.append(f"上线链接：{live_url}")
            reg_email = (row["zhuCeYouXiang"] or "").strip()
            if reg_email:
                note_parts.append(f"注册邮箱：{reg_email}")
            if row["tiJiaoRiQi"]:
                note_parts.append(f"提交日期：{row['tiJiaoRiQi']}")
            site = (row["suoShuZhanDian"] or "").strip()
            if site:
                note_parts.append(f"所属站点：{site}")
            remarks = (row["beiZhuMarkdown"] or "").strip() or (
                row["beiZhuBlocknote"] or ""
            ).strip()
            if remarks:
                note_parts.append(f"备注：{remarks}")
            if self.dry_run:
                # Placeholder id so downstream entities can resolve this
                # row in a dry run; never written to the mapping file.
                self.mapping.put("registry", twenty_id, -1)
                rep["migrated"] += 1
                continue
            link = ExternalLinkPlatform(
                name=name[:255],
                url=url[:1000],
                status=LinkStatus(status_value),
                value=LinkValue(value_value),
                notes="；".join(note_parts),
                created_at=_naive_utc(row["createdAt"]) or datetime.utcnow(),
                updated_at=_naive_utc(row["updatedAt"]) or datetime.utcnow(),
            )
            self.db.add(link)
            self.db.flush()
            self.mapping.put("registry", twenty_id, link.id)
            rep["migrated"] += 1
        if not self.dry_run:
            self.db.commit()
            self._save_mapping()


    # ---- messages ------------------------------------------------------------

    def _build_match_lookups(self):
        """Person email -> (person_id, company_id); website host -> company_id."""
        from app.models import Company, Person

        if self._people_by_email:
            return
        for p in self.db.query(Person).all():
            if p.email:
                self._people_by_email[p.email.strip().lower()] = (
                    p.id,
                    p.company_id,
                )
        self._companies_by_host = {}
        for c in self.db.query(Company).all():
            host = _host_of(c.website or "")
            if host:
                self._companies_by_host[host.lstrip("www.")] = c.id

    def _match_company_person(self, addresses: list[str]):
        """Match a message to a company/person by email or website domain."""
        self._build_match_lookups()
        company_id = None
        person_id = None
        for addr in addresses:
            addr = (addr or "").strip().lower()
            if not addr:
                continue
            hit = self._people_by_email.get(addr)
            if hit:
                person_id, company_id = hit
                break
            host = _domain_of(addr).lstrip("www.")
            if host and host in self._companies_by_host:
                company_id = self._companies_by_host[host]
        return company_id, person_id

    def migrate_messages(self):
        from app.models import Message, MessageDirection

        channels = self._rows("core", "messageChannel", ["id", "handle", "type"])
        channel_by_id = {
            str(c["id"]): (c["handle"] or "").strip().lower()
            for c in channels
        }

        messages = self._rows(
            WS,
            "message",
            ["id", "headerMessageId", "subject", "text", "receivedAt",
             "isDraft", "messageThreadId", "createdAt"],
            '"deletedAt" IS NULL',
            '"receivedAt"',
        )
        rep = self.reporter.entity("messages", len(messages))

        assoc_rows = self._rows(
            WS,
            "messageChannelMessageAssociation",
            ["id", "messageId", "messageChannelId", "messageExternalId",
             "direction", "createdAt"],
            '"deletedAt" IS NULL',
        )
        by_message = defaultdict(list)
        for a in assoc_rows:
            by_message[str(a["messageId"])].append(a)

        assoc_ids = [str(a["id"]) for a in assoc_rows]
        folder_names: dict[str, list[str]] = defaultdict(list)
        if assoc_ids:
            try:
                folder_rows = self._q(
                    f'SELECT l."messageChannelMessageAssociationId", f.name '
                    f'FROM {WS}."messageChannelMessageAssociationMessageFolder" l '
                    f'JOIN core."messageFolder" f ON f.id = l."messageFolderId" '
                    f'WHERE l."deletedAt" IS NULL'
                )
            except Exception as e:
                # Folder links are nice-to-have (default is INBOX); a
                # renamed link table must not stop the message migration.
                print(f"warning: folder lookup failed ({e}); using INBOX")
                folder_rows = []
            for fr in folder_rows:
                folder_names[str(fr["messageChannelMessageAssociationId"])].append(
                    fr["name"] or ""
                )

        part_rows = self._rows(
            WS,
            "messageParticipant",
            ["messageId", "role", "handle", "displayName"],
            '"deletedAt" IS NULL',
        )
        parts_by_message = defaultdict(list)
        for p in part_rows:
            parts_by_message[str(p["messageId"])].append(p)

        for msg in messages:
            twenty_id = str(msg["id"])
            existing_id = self.mapping.get("messages", twenty_id)
            if existing_id and self._target_exists(Message, existing_id):
                rep["skipped"]["already migrated"] += 1
                continue
            if msg["isDraft"]:
                rep["skipped"]["draft"] += 1
                continue
            assocs = by_message.get(twenty_id, [])
            if not assocs:
                rep["skipped"]["no channel association"] += 1
                continue
            # Primary copy: incoming first, then earliest.
            assocs.sort(
                key=lambda a: (
                    0 if (a["direction"] or "") == "INCOMING" else 1,
                    _naive_utc(a["createdAt"]) or datetime.max,
                )
            )
            primary = assocs[0]
            channel_handle = channel_by_id.get(str(primary["messageChannelId"]), "")
            account_id = self._account_id_for(channel_handle)
            if not account_id:
                rep["skipped"]["channel not migrated"] += 1
                continue
            is_gmail = _domain_of(channel_handle) == "gmail.com"
            external_id = (primary["messageExternalId"] or "").strip()
            folder = _pick_folder(
                folder_names.get(str(primary["id"]), []), is_gmail
            )
            if is_gmail:
                provider_id = external_id
            else:
                provider_id = f"{folder}:{external_id}" if external_id else ""
            if not provider_id:
                rep["skipped"]["no external id"] += 1
                continue
            direction = (
                MessageDirection.INCOMING
                if (primary["direction"] or "") == "INCOMING"
                else MessageDirection.OUTGOING
            )
            parts = parts_by_message.get(twenty_id, [])

            def _addr(p):
                handle = (p["handle"] or "").strip()
                name = (p["displayName"] or "").strip()
                return f"{name} <{handle}>" if name and handle else handle

            sender = next((_addr(p) for p in parts if (p["role"] or "") == "from"), "")
            recipients = ", ".join(
                _addr(p) for p in parts if (p["role"] or "") == "to"
            )
            cc = ", ".join(
                _addr(p) for p in parts if (p["role"] or "") == "cc"
            )
            addresses = [ (p["handle"] or "") for p in parts ]
            company_id, person_id = self._match_company_person(addresses)
            is_read = twenty_id in self.read_ids
            if self.dry_run:
                # Placeholder id so downstream entities can resolve this
                # row in a dry run; never written to the mapping file.
                self.mapping.put("messages", twenty_id, -1)
                rep["migrated"] += 1
                continue
            existing_msg = (
                self.db.query(Message)
                .filter(
                    Message.account_id == account_id,
                    Message.provider_id == provider_id,
                )
                .first()
            )
            if existing_msg is not None:
                self.mapping.put("messages", twenty_id, existing_msg.id)
                rep["skipped"]["already present by provider id"] += 1
                continue
            m = Message(
                account_id=account_id,
                provider_id=provider_id[:255],
                direction=direction,
                subject=(msg["subject"] or "")[:500],
                sender=sender[:255],
                recipients=recipients[:1000],
                cc=cc[:1000],
                body_text=msg["text"] or "",
                body_html="",
                folder=folder[:50],
                is_read=is_read,
                is_deleted=False,
                thread_id=(str(msg["messageThreadId"]) if msg["messageThreadId"] else "")[:255],
                message_id_header=(msg["headerMessageId"] or "")[:255],
                in_reply_to="",
                references_header="",
                attachments_json="[]",
                company_id=company_id,
                person_id=person_id,
                received_at=_naive_utc(msg["receivedAt"]) or datetime.utcnow(),
                created_at=_naive_utc(msg["createdAt"]) or datetime.utcnow(),
            )
            self.db.add(m)
            self.db.flush()
            self.mapping.put("messages", twenty_id, m.id)
            rep["migrated"] += 1
        if not self.dry_run:
            self.db.commit()
            self._save_mapping()

    # ---- tasks --------------------------------------------------------------

    def migrate_tasks(self):
        from app.models import Task
        from app.models.task import TaskStatus

        rows = self._rows(
            WS,
            "task",
            ["id", "title", "bodyV2Markdown", "bodyV2Blocknote",
             "dueAt", "status", "createdAt"],
            '"deletedAt" IS NULL',
            '"createdAt"',
        )
        rep = self.reporter.entity("tasks", len(rows))
        for row in rows:
            twenty_id = str(row["id"])
            existing_id = self.mapping.get("tasks", twenty_id)
            if existing_id and self._target_exists(Task, existing_id):
                rep["skipped"]["already migrated"] += 1
                continue
            title = (row["title"] or "").strip()
            if not title:
                rep["skipped"]["no title"] += 1
                continue
            status = (
                TaskStatus.DONE
                if (row["status"] or "") == "DONE"
                else TaskStatus.OPEN
            )
            notes = (row["bodyV2Markdown"] or "").strip() or (
                row["bodyV2Blocknote"] or ""
            ).strip()
            due = _naive_utc(row["dueAt"])
            if self.dry_run:
                # Placeholder id so downstream entities can resolve this
                # row in a dry run; never written to the mapping file.
                self.mapping.put("tasks", twenty_id, -1)
                rep["migrated"] += 1
                continue
            task = Task(
                title=title[:255],
                status=status,
                due_date=due.date() if due else None,
                related_type="",
                related_id=None,
                owner="",
                notes=notes,
                created_at=_naive_utc(row["createdAt"]) or datetime.utcnow(),
            )
            self.db.add(task)
            self.db.flush()
            self.mapping.put("tasks", twenty_id, task.id)
            rep["migrated"] += 1
        if not self.dry_run:
            self.db.commit()
            self._save_mapping()

    # ---- notes ----------------------------------------------------------------

    def migrate_notes(self):
        from app.models import Note
        from app.models.note import NoteType

        rows = self._rows(
            WS,
            "note",
            ["id", "title", "bodyV2Markdown", "bodyV2Blocknote", "createdAt"],
            '"deletedAt" IS NULL',
            '"createdAt"',
        )
        rep = self.reporter.entity("notes", len(rows))
        # One bulk load of the note -> target links (almost all notes are
        # unlinked; a missing noteTarget table/columns means "no link").
        links_by_note: dict[str, dict] = {}
        for link in self._rows(
            WS,
            "noteTarget",
            ["noteId", "targetCompanyId", "targetPersonId",
             "targetOpportunityId"],
            '"deletedAt" IS NULL',
        ):
            links_by_note.setdefault(str(link["noteId"]), link)
        for row in rows:
            twenty_id = str(row["id"])
            existing_id = self.mapping.get("notes", twenty_id)
            if existing_id and self._target_exists(Note, existing_id):
                rep["skipped"]["already migrated"] += 1
                continue
            link = links_by_note.get(twenty_id)
            company_id = None
            person_id = None
            opportunity_id = None
            if link:
                company_id = self.mapping.get("companies", link["targetCompanyId"])
                person_id = self.mapping.get("people", link["targetPersonId"])
                opportunity_id = self.mapping.get(
                    "opportunities", link["targetOpportunityId"]
                )
            if not company_id:
                rep["skipped"]["no linked company"] += 1
                continue
            title = (row["title"] or "").strip()
            body = (row["bodyV2Markdown"] or "").strip() or (
                row["bodyV2Blocknote"] or ""
            ).strip()
            content = f"{title}\n\n{body}".strip() if title and body else (title or body)
            if not content:
                rep["skipped"]["empty"] += 1
                continue
            if self.dry_run:
                # Placeholder id so downstream entities can resolve this
                # row in a dry run; never written to the mapping file.
                self.mapping.put("notes", twenty_id, -1)
                rep["migrated"] += 1
                continue
            note = Note(
                company_id=company_id,
                person_id=person_id,
                opportunity_id=opportunity_id,
                type=NoteType.NOTE,
                content=content,
                recorded_at=_naive_utc(row["createdAt"]) or datetime.utcnow(),
                created_at=_naive_utc(row["createdAt"]) or datetime.utcnow(),
            )
            self.db.add(note)
            self.db.flush()
            self.mapping.put("notes", twenty_id, note.id)
            rep["migrated"] += 1
        if not self.dry_run:
            self.db.commit()
            self._save_mapping()

    # ---- attachments (metadata check only; bodies unrecoverable) ----------------

    def check_attachments(self):
        rows = self._rows(WS, "attachment", ["id"], '"deletedAt" IS NULL')
        rep = self.reporter.entity("attachments", len(rows))
        for row in rows:
            # Verified 2026-11-28: every row has an empty fullPath and none
            # of the fileIds exists in Twenty's local storage volume, so
            # there is no body to copy. Nothing is written.
            rep["skipped"]["file body unavailable"] += 1


def main():
    parser = argparse.ArgumentParser(description="Migrate Twenty CRM data into gnker-crm.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--mapping",
        default="/opt/gnker-crm/migration/mapping-twenty.json",
        help="idempotency record (Twenty UUID -> new id), on the server only",
    )
    parser.add_argument(
        "--read-json",
        default="/opt/crm-hooks/logs/read.json",
        help="Twenty mail-area read state (list of message UUIDs)",
    )
    args = parser.parse_args()

    twenty_url = os.environ.get("TWENTY_DATABASE_URL")
    target_url = os.environ.get("TARGET_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not twenty_url:
        parser.error("TWENTY_DATABASE_URL is required")
    if not target_url:
        parser.error("TARGET_DATABASE_URL (or DATABASE_URL) is required")

    # The app's database module reads DATABASE_URL at import time, so set
    # it before importing any app code.
    os.environ["DATABASE_URL"] = target_url

    from app.database import SessionLocal  # noqa: E402
    from app.models import (  # noqa: E402,F401
        Company,
        Document,
        ExternalLinkPlatform,
        MailAccount,
        Message,
        Note,
        Opportunity,
        Person,
        Quote,
        Task,
    )

    read_ids: set[str] = set()
    read_path = Path(args.read_json)
    if read_path.exists():
        try:
            data = json.loads(read_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                read_ids = {str(x) for x in data}
        except (ValueError, OSError) as e:
            print(f"warning: could not read {read_path}: {e}")

    mapping = Mapping(Path(args.mapping))
    twenty_engine = create_engine(twenty_url)
    db = SessionLocal()
    try:
        m = Migrator(twenty_engine, db, mapping, args.dry_run, read_ids)
        m.migrate_mail_accounts()
        m.migrate_companies()
        m.migrate_people()
        m.migrate_opportunities()
        m.migrate_quotes()
        m.migrate_registry()
        m.migrate_messages()
        m.migrate_tasks()
        m.migrate_notes()
        m.check_attachments()
    finally:
        db.close()

    m.reporter.print()
    print(f"\nmode: {'DRY RUN (nothing written)' if args.dry_run else 'LIVE'}")
    print(f"mapping file: {args.mapping}")

    if not args.dry_run:
        summary_path = Path(args.mapping).with_name("summary.json")
        summary = {
            "ran_at_utc": datetime.now(timezone.utc).isoformat(),
            "dry_run": False,
            "entities": {
                name: {
                    "total_live": r["total_live"],
                    "migrated": r["migrated"],
                    "skipped": dict(r["skipped"]),
                    "failed": dict(r["failed"]),
                }
                for name, r in m.reporter.rows.items()
            },
        }
        summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"summary written: {summary_path}")

    # Post-run verification: target table counts vs migrated counts.
    print("\n== target table counts after run ==")
    db = SessionLocal()
    try:
        from sqlalchemy import func  # noqa: E402

        for model, label in (
            (MailAccount, "mail_accounts"),
            (Company, "companies"),
            (Person, "people"),
            (Opportunity, "opportunities"),
            (Quote, "quotes"),
            (ExternalLinkPlatform, "external_link_platforms"),
            (Message, "messages"),
            (Task, "tasks"),
            (Note, "notes"),
            (Document, "documents"),
        ):
            count = db.query(func.count(model.id)).scalar() or 0
            print(f"{label}: {count}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
