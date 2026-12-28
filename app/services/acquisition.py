"""Acquisition service — lead import, outreach sequences, reply detection.

The module feeds the existing pipeline; it never owns follow-up.
Import creates Company + Person + Opportunity (stage 询盘) and starts
a 3-step email sequence from the dedicated outreach mailbox
(ACQUISITION_FROM_EMAIL, default sales@mail.gnker.com). The worker
sends one step per schedule; once the buyer replies the sequence
stops and the opportunity is handled by a human — the sequence never
replies and never sends a 4th step.
"""

import csv
import hashlib
import hmac
import io
import json
import re
from datetime import datetime, timedelta
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    AcquisitionCandidate,
    AcquisitionLead,
    CandidateStatus,
    Company,
    LeadStatus,
    MailAccount,
    Message,
    Note,
    Opportunity,
    OutreachSend,
    OutreachSequence,
    OutreachTemplate,
    Person,
    Quote,
    SequenceStatus,
    Task,
)
from app.models.task import TaskStatus
from app.models.mail import MessageDirection
from app.models.opportunity import OpportunityStage
from app.models.note import NoteType
from app.services.mail_send import send_mail

MAX_SEQUENCE_STEP = 3


# ---------------------------------------------------------------------
# Outreach templates (English, professional B2B tone).
# Placeholders: {{company_name}}, {{contact_name}}.
# No prices — quotations are per-order and live in the quote itself.
# The compliance footer (unsubscribe link + physical address) is
# appended at send time, never stored in the template body.
# ---------------------------------------------------------------------
TEMPLATE_DEFINITIONS = [
    {
        "key": "step1",
        "step": 1,
        "delay_days": 0,
        "subject": "Wholesale inquiry: wireless presentation remotes",
        "body": """Hi {{contact_name}},

I'm Anna Yan from GNKER (RIEL TECHNOLOGY CO., LIMITED). We manufacture wireless presentation remotes, including the K400, K500, K801 and RF039, and 22 to 30 inch all-in-one PCs, with OEM and ODM options for logo, packaging and specifications.

Standard remotes have no minimum order; logo OEM starts at 200 units. Samples take 3 to 5 business days, and every product carries a 1-year warranty.

Would samples and a quotation be useful for {{company_name}}?

Best regards,
Anna Yan
Sales Manager | GNKER
RIEL TECHNOLOGY CO., LIMITED
www.gnker.com | sales@gnker.com
WhatsApp: +86 188 2376 3418""",
    },
    {
        "key": "step2",
        "step": 2,
        "delay_days": 4,
        "subject": "Re: Wholesale inquiry: wireless presentation remotes",
        "body": """Hi {{contact_name}},

Following up on my note about GNKER wireless presentation remotes and all-in-one PCs.

Points distributors usually ask about:
- CE, FCC and RoHS can be arranged per customer requirement
- Logo, packaging and specification customization for OEM orders
- Samples in 3 to 5 business days, production around one week

Shall I send a few sample units for your team to evaluate?

Best regards,
Anna Yan
Sales Manager | GNKER
RIEL TECHNOLOGY CO., LIMITED
www.gnker.com | sales@gnker.com
WhatsApp: +86 188 2376 3418""",
    },
    {
        "key": "step3",
        "step": 3,
        "delay_days": 7,
        "subject": "Wholesale inquiry: presentation remotes, closing the loop",
        "body": """Hi {{contact_name}},

This is my last note on this, so I will keep it short.

If presentation remotes or all-in-one PCs are on your sourcing list this year, reply any time and I will send samples and a quotation. If the timing is not right, no reply is needed and I will close this for now.

Thank you for your time.

Best regards,
Anna Yan
Sales Manager | GNKER
RIEL TECHNOLOGY CO., LIMITED
www.gnker.com | sales@gnker.com
WhatsApp: +86 188 2376 3418""",
    },
]

# The pre-2026-12-17 shipped defaults, kept so ensure_templates
# can refresh rows that still carry them verbatim (never edited by
# the admin) to the current defaults. Edited rows are untouched.
_LEGACY_TEMPLATE_SUBJECTS = {
    "step1": "Wireless presentation remotes & all-in-one PCs — OEM/ODM supply from GNKER",
    "step2": "Re: Wireless presentation remotes — CE, FCC & RoHS certified, OEM-ready",
    "step3": "Closing the loop — GNKER presentation remotes",
}

# The shipped bodies/subject immediately before the current
# defaults, kept so ensure_templates can refresh rows still
# carrying them verbatim (2026-12-18: signature redesigned —
# Sales Manager line, site + email + WhatsApp; one URL only).
# Rows the admin edited are never touched: refresh requires an
# exact body match.
_PREVIOUS_TEMPLATE_TEXT = {
    "step1": {
        "subject": "Wholesale inquiry: wireless presentation remotes",
        "body": """Hi {{contact_name}},

I'm Anna Yan from GNKER (RIEL TECHNOLOGY CO., LIMITED). We manufacture wireless presentation remotes, including the K400, K500, K801 and RF039, and 22 to 30 inch all-in-one PCs, with OEM and ODM options for logo, packaging and specifications.

Standard remotes have no minimum order; logo OEM starts at 200 units. Samples take 3 to 5 business days, and every product carries a 1-year warranty.

Would samples and a quotation be useful for {{company_name}}?

Best regards,
Anna Yan
GNKER / RIEL TECHNOLOGY CO., LIMITED
https://www.gnker.com""",
    },
    "step2": {
        "subject": "Re: Wholesale inquiry: wireless presentation remotes",
        "body": """Hi {{contact_name}},

Following up on my note about GNKER wireless presentation remotes and all-in-one PCs.

Points distributors usually ask about:
- CE, FCC and RoHS can be arranged per customer requirement
- Logo, packaging and specification customization for OEM orders
- Samples in 3 to 5 business days, production around one week

Shall I send a few sample units for your team to evaluate?

Best regards,
Anna Yan
GNKER / RIEL TECHNOLOGY CO., LIMITED""",
    },
    "step3": {
        "subject": "Wholesale inquiry: presentation remotes, closing the loop",
        "body": """Hi {{contact_name}},

This is my last note on this, so I will keep it short.

If presentation remotes or all-in-one PCs are on your sourcing list this year, reply any time and I will send samples and a quotation. If the timing is not right, no reply is needed and I will close this for now.

Thank you for your time.

Best regards,
Anna Yan
GNKER / RIEL TECHNOLOGY CO., LIMITED""",
    },
}


def resolve_from_email(db: Session | None = None) -> str:
    """Effective sender mailbox for outreach sequences: the
    workbench override (acquisition_from_email, set on
    /settings/acquisition) wins; without one the env default
    (ACQUISITION_FROM_EMAIL, default sales@mail.gnker.com) applies.
    Empty means sequences are disabled (run_outreach skips them).
    The address must be a connected mail account in the CRM with
    send permission — otherwise run_outreach reports no_account
    and nothing goes out."""
    if db is not None:
        from app.services import app_settings

        override = app_settings.get_setting(db, "acquisition_from_email").strip()
        if override:
            return override
    return (settings.acquisition_from_email or "").strip()


def ensure_templates(db: Session) -> list[OutreachTemplate]:
    """Create the 3 shipped templates when missing (idempotent).

    Existing rows are left untouched, so an edited subject/body is
    never overwritten by a re-run.
    """
    existing = {t.key: t for t in db.query(OutreachTemplate).all()}
    changed = False
    for d in TEMPLATE_DEFINITIONS:
        row = existing.get(d["key"])
        if row is not None and row.subject == _LEGACY_TEMPLATE_SUBJECTS.get(d["key"]):
            # Still the pre-2026-12-17 shipped text (never edited):
            # refresh subject + body to the current defaults.
            row.subject = d["subject"]
            row.body = d["body"]
            db.add(row)
            changed = True
        prev = _PREVIOUS_TEMPLATE_TEXT.get(d["key"])
        if (
            row is not None
            and prev is not None
            and row.subject == prev["subject"]
            and row.body == prev["body"]
        ):
            # Still the 2026-12-17 shipped text verbatim (never
            # edited): refresh to the current defaults.
            row.subject = d["subject"]
            row.body = d["body"]
            db.add(row)
            changed = True
        if d["key"] not in existing:
            db.add(
                OutreachTemplate(
                    key=d["key"],
                    step=d["step"],
                    subject=d["subject"],
                    body=d["body"],
                    delay_days=d["delay_days"],
                    is_active=True,
                )
            )
            changed = True
    if changed:
        db.commit()
    return db.query(OutreachTemplate).order_by(OutreachTemplate.step).all()


# ---------------------------------------------------------------------
# Import: parse / preview (dedup) / confirm
# ---------------------------------------------------------------------

IMPORT_FIELDS = (
    "company_name",
    "country",
    "city",
    "website",
    "lead_type",
    "source",
    "lead_score",
    "contact_name",
    "contact_email",
    "notes",
)

# Header aliases accepted in CSV/JSON (Chinese + English variants).
FIELD_ALIASES = {
    "company_name": {"company_name", "company", "公司", "公司名", "name"},
    "country": {"country", "国家"},
    "city": {"city", "城市"},
    "website": {"website", "官网", "网址"},
    "lead_type": {"lead_type", "type", "类型"},
    "source": {"source", "来源"},
    "lead_score": {"lead_score", "score", "分数"},
    "contact_name": {"contact_name", "contact", "联系人"},
    "contact_email": {"contact_email", "email", "邮箱"},
    "notes": {"notes", "note", "备注"},
}


def _norm_name(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def _norm_email(email: str) -> str:
    return (email or "").strip().lower()


def _domain_of(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    if "://" not in value:
        value = "https://" + value
    host = urlparse(value).hostname or ""
    return host[4:] if host.startswith("www.") else host


def _norm_row(raw: dict) -> dict:
    """Map one raw row (any alias) onto the canonical field names."""
    by_alias = {}
    for key, value in raw.items():
        by_alias[str(key).strip().lower()] = value
    row = {}
    for field in IMPORT_FIELDS:
        value = ""
        for alias in FIELD_ALIASES[field]:
            if alias.lower() in by_alias:
                value = by_alias[alias.lower()]
                break
        row[field] = value
    row["company_name"] = (row["company_name"] or "").strip()
    row["website"] = (row["website"] or "").strip()
    row["contact_email"] = _norm_email(row["contact_email"])
    row["contact_name"] = (row["contact_name"] or "").strip()
    row["country"] = (row["country"] or "").strip()
    row["city"] = (row["city"] or "").strip()
    row["lead_type"] = (row["lead_type"] or "").strip()
    row["source"] = (row["source"] or "").strip()
    row["notes"] = (row["notes"] or "").strip()
    try:
        row["lead_score"] = int(str(row["lead_score"]).strip() or 0)
    except (TypeError, ValueError):
        row["lead_score"] = 0
    return row


def parse_import_text(text: str) -> list[dict]:
    """Parse pasted JSON (a list of objects) or CSV text into rows.

    Raises ValueError with a human-readable message on bad input.
    Rows without a company name are dropped (they cannot be imported).
    """
    text = (text or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(f"JSON 解析失败：第 {e.lineno} 行，{e.msg}")
        if not isinstance(data, list):
            raise ValueError("JSON 必须是一个对象数组（[...]）。")
        rows = [_norm_row(r) if isinstance(r, dict) else {} for r in data]
    else:
        try:
            reader = csv.DictReader(io.StringIO(text))
            if reader.fieldnames is None:
                raise ValueError("CSV 没有表头行。")
            rows = [_norm_row(dict(r)) for r in reader]
        except csv.Error as e:
            raise ValueError(f"CSV 解析失败：{e}")
    return [r for r in rows if r.get("company_name")]


def _find_existing_company(db: Session, row: dict) -> Company | None:
    """Dedup against the CRM's companies: exact name (case-insensitive)
    or identical website domain. Returns the match, or None."""
    name = _norm_name(row["company_name"])
    if name:
        company = (
            db.query(Company)
            .filter(Company.name.ilike(row["company_name"]))
            .first()
        )
        if company is not None:
            return company
    domain = _domain_of(row["website"])
    if domain:
        for company in db.query(Company).all():
            if _domain_of(company.website) and _domain_of(company.website) == domain:
                return company
    return None


def _find_existing_lead(db: Session, row: dict) -> AcquisitionLead | None:
    """Dedup against already-imported leads: same name or same website
    domain. Email alone is not a dedup key (one company may have
    several contacts)."""
    name = _norm_name(row["company_name"])
    if name:
        lead = (
            db.query(AcquisitionLead)
            .filter(AcquisitionLead.company_name.ilike(row["company_name"]))
            .first()
        )
        if lead is not None:
            return lead
    domain = _domain_of(row["website"])
    if domain:
        for lead in db.query(AcquisitionLead).all():
            if _domain_of(lead.website) and _domain_of(lead.website) == domain:
                return lead
    return None


def preview_import(db: Session, rows: list[dict]) -> list[dict]:
    """Annotate each parsed row with its dedup verdict.

    status: "new" | "duplicate_company" | "duplicate_lead".
    """
    preview = []
    seen_names: set[str] = set()
    seen_domains: set[str] = set()
    for row in rows:
        name = _norm_name(row["company_name"])
        domain = _domain_of(row["website"])
        status = "new"
        existing = None
        if name in seen_names or (domain and domain in seen_domains):
            status = "duplicate_lead"
            existing = row["company_name"]
        else:
            company = _find_existing_company(db, row)
            if company is not None:
                status = "duplicate_company"
                existing = company.name
            elif _find_existing_lead(db, row) is not None:
                status = "duplicate_lead"
                existing = row["company_name"]
        seen_names.add(name)
        if domain:
            seen_domains.add(domain)
        preview.append({"row": row, "status": status, "existing": existing})
    return preview


# ---------------------------------------------------------------------
# Customs import: company names into the candidate queue ONLY
# ---------------------------------------------------------------------
#
# Customs data (Volza trial etc.) yields company names, not
# contacts: they go to /acquisition/candidates for AI screening
# and enrichment, never straight to leads and never into a
# sequence. Dedup covers the queue itself as well as the CRM
# companies and imported leads.

def parse_customs_text(text: str) -> list[dict]:
    """Parse pasted customs company names: one per line,
    "Company Name | Country | website" (country and website
    optional, separated by |). Lines starting with # are
    comments. Rows without a company name are dropped."""
    rows = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        name = parts[0] if parts else ""
        if not name:
            continue
        rows.append(
            {
                "company_name": name[:255],
                "country": parts[1][:100] if len(parts) > 1 else "",
                "city": "",
                "website": parts[2][:255] if len(parts) > 2 else "",
                "lead_type": "",
                "source": "customs-data",
                "lead_score": 0,
                "contact_name": "",
                "contact_email": "",
                "notes": "",
            }
        )
    return rows


def parse_customs_payload(text: str) -> list[dict]:
    """Parse a customs paste in whichever shape it arrives: JSON
    (starts with [) or CSV with a header row (first line names a
    company column) goes through the shared import parser; anything
    else is read as one company per line (see parse_customs_text).
    Raises ValueError with a human-readable message on bad input.
    """
    stripped = (text or "").strip()
    if not stripped:
        return []
    if stripped.startswith("["):
        return parse_import_text(text)
    lines = [line for line in text.splitlines() if line.strip()]
    if lines:
        header = [f.strip().lower() for f in lines[0].split(",")]
        if any(
            f in header
            for f in ("company_name", "company", "公司", "公司名")
        ):
            return parse_import_text(text)
    return parse_customs_text(text)


def _find_existing_candidate(db: Session, row: dict) -> AcquisitionCandidate | None:
    """Dedup against the candidate queue: same normalized company
    name or same website domain. Returns the match, or None."""
    name = _norm_name(row["company_name"])
    if name:
        for candidate in db.query(AcquisitionCandidate).all():
            if _norm_name(candidate.company_name) == name:
                return candidate
    domain = _domain_of(row["website"])
    if domain:
        for candidate in db.query(AcquisitionCandidate).all():
            if _domain_of(candidate.website) and _domain_of(candidate.website) == domain:
                return candidate
    return None


def preview_customs_import(db: Session, rows: list[dict]) -> list[dict]:
    """Annotate each customs row with its dedup verdict.

    status: "new" | "duplicate_candidate" | "duplicate_company" |
    "duplicate_lead". "new" means the row would land in the
    candidate queue (pending) — never a lead.
    """
    preview = []
    seen_names: set[str] = set()
    seen_domains: set[str] = set()
    for row in rows:
        name = _norm_name(row["company_name"])
        domain = _domain_of(row["website"])
        status = "new"
        existing = None
        if name in seen_names or (domain and domain in seen_domains):
            status = "duplicate_candidate"
            existing = row["company_name"]
        else:
            candidate = _find_existing_candidate(db, row)
            if candidate is not None:
                status = "duplicate_candidate"
                existing = candidate.company_name
            else:
                company = _find_existing_company(db, row)
                if company is not None:
                    status = "duplicate_company"
                    existing = company.name
                elif _find_existing_lead(db, row) is not None:
                    status = "duplicate_lead"
                    existing = row["company_name"]
        seen_names.add(name)
        if domain:
            seen_domains.add(domain)
        preview.append({"row": row, "status": status, "existing": existing})
    return preview


def confirm_customs_import(
    db: Session, rows: list[dict], source: str = "customs-data"
) -> dict:
    """Create PENDING candidates for the non-duplicate customs rows.

    Idempotent: re-running the same rows skips whatever already
    exists (dedup is re-checked per row), so a double-submit
    creates nothing twice. Nothing here becomes a lead, a company,
    or a sequence — the queue is reviewed by a human first.
    Returns counts.
    """
    from app.services import customs_sources

    source = customs_sources.normalize_source(source)
    label = customs_sources.source_label(source)
    created = skipped_candidate = skipped_company = skipped_lead = 0
    now = datetime.utcnow()
    for row in rows:
        if _find_existing_candidate(db, row) is not None:
            skipped_candidate += 1
            continue
        if _find_existing_company(db, row) is not None:
            skipped_company += 1
            continue
        if _find_existing_lead(db, row) is not None:
            skipped_lead += 1
            continue
        domain = _domain_of(row["website"])
        candidate = AcquisitionCandidate(
            company_name=row["company_name"],
            website=f"https://{domain}" if domain else "",
            country=row["country"],
            city=row["city"],
            source_query=f"海关数据导入·{label}",
            source=source,
            snippet="",
            score=0,
            status=CandidateStatus.PENDING,
            discovered_at=now,
            notes=f"来源：{label}（{source}）"
            + (f"；{row['notes']}" if row["notes"] else ""),
        )
        db.add(candidate)
        created += 1
    db.commit()
    return {
        "created": created,
        "skipped_candidate": skipped_candidate,
        "skipped_company": skipped_company,
        "skipped_lead": skipped_lead,
    }


def new_batch_id(db: Session) -> str:
    """Batch id for this import run: YYYY-MM-DD-NN, NN per-day counter."""
    today = datetime.utcnow().strftime("%Y-%m-%d")
    # Count distinct batches today, not rows — one import run = one id.
    batches = {
        r[0]
        for r in db.query(AcquisitionLead.batch)
        .filter(AcquisitionLead.batch.like(f"{today}-%"))
        .all()
    }
    return f"{today}-{len(batches) + 1:02d}"


def confirm_import(
    db: Session, rows: list[dict], batch: str, source_default: str = ""
) -> dict:
    """Create leads + CRM records for the non-duplicate rows.

    Idempotent: re-running the same rows skips whatever already exists
    (dedup is re-checked per row), so a double-submit creates nothing
    twice. Returns counts.
    """
    created = skipped_company = skipped_lead = 0
    for row in rows:
        if _find_existing_company(db, row) is not None:
            skipped_company += 1
            continue
        if _find_existing_lead(db, row) is not None:
            skipped_lead += 1
            continue
        source = row["source"] or source_default or "distributor-research"
        lead = AcquisitionLead(
            company_name=row["company_name"],
            country=row["country"],
            city=row["city"],
            website=row["website"],
            lead_type=row["lead_type"],
            source=source,
            lead_score=row["lead_score"],
            status=LeadStatus.NEW,
            contact_name=row["contact_name"],
            contact_email=row["contact_email"],
            # Tailored first email drafted before approval (e.g.
            # carried from the candidate at approval time).
            custom_subject=(row.get("custom_subject") or "").strip(),
            custom_body=(row.get("custom_body") or "").strip(),
            notes=row["notes"],
            batch=batch,
        )
        db.add(lead)
        db.flush()  # lead.id for the opportunity note
        company = Company(
            name=row["company_name"],
            website=row["website"],
            country=row["country"],
            type=row["lead_type"],
            source=source,
            notes=f"获客批次 {batch}，线索 #{lead.id}" + (
                f"；{row['notes']}" if row["notes"] else ""
            ),
        )
        db.add(company)
        db.flush()
        lead.company_id = company.id
        person = None
        if row["contact_email"] or row["contact_name"]:
            person = Person(
                company_id=company.id,
                name=row["contact_name"] or row["contact_email"],
                email=row["contact_email"],
            )
            db.add(person)
            db.flush()
            lead.person_id = person.id
        opportunity = Opportunity(
            company_id=company.id,
            person_id=person.id if person is not None else None,
            title=f"开发信：{row['company_name']}",
            stage=OpportunityStage.INQUIRY,
            notes=f"获客批次 {batch}；来源 {source}；线索 #{lead.id}",
        )
        db.add(opportunity)
        db.flush()
        lead.opportunity_id = opportunity.id
        db.add(lead)
        created += 1
        if lead.contact_email:
            start_sequence(db, lead)
    db.commit()
    return {
        "created": created,
        "skipped_company": skipped_company,
        "skipped_lead": skipped_lead,
        "batch": batch,
    }


# ---------------------------------------------------------------------
# Sequences
# ---------------------------------------------------------------------

def start_sequence(db: Session, lead: AcquisitionLead, now: datetime | None = None) -> OutreachSequence | None:
    """Start the 3-step sequence for a lead with a contact email.

    Returns None when there is no email to send to, or a sequence
    already exists (never two sequences per lead).
    """
    if not lead.contact_email:
        return None
    existing = (
        db.query(OutreachSequence)
        .filter(OutreachSequence.lead_id == lead.id)
        .first()
    )
    if existing is not None:
        return existing
    now = now or datetime.utcnow()
    # Guardrail (2026-12-17): a new sequence starts PAUSED. Nothing
    # sends until a human starts it (start_sequences) and the
    # outreach switch is on — approval alone never sends mail.
    seq = OutreachSequence(
        lead_id=lead.id,
        status=SequenceStatus.PAUSED,
        current_step=1,
        next_send_at=None,
        started_at=now,
    )
    db.add(seq)
    # Commit here (not just flush): the sequence must be durable even
    # when start_sequence is called standalone, and a pending write
    # transaction would lock the SQLite file for any other session
    # (e.g. the route that pauses it) until this one closes.
    db.commit()
    db.refresh(seq)
    return seq


def render_template(template: OutreachTemplate, lead: AcquisitionLead) -> tuple[str, str]:
    """Render subject + body, substituting the lead's placeholders."""
    contact = lead.contact_name.strip() or "there"
    subject = template.subject.replace("{{company_name}}", lead.company_name).replace(
        "{{contact_name}}", contact
    )
    body = template.body.replace("{{company_name}}", lead.company_name).replace(
        "{{contact_name}}", contact
    )
    return subject, body


def _substitute(text: str, lead: AcquisitionLead) -> str:
    contact = lead.contact_name.strip() or "there"
    return text.replace("{{company_name}}", lead.company_name).replace(
        "{{contact_name}}", contact
    )


def has_custom_step1(lead: AcquisitionLead) -> bool:
    """True when the lead carries a tailored first email."""
    return bool(
        (lead.custom_subject or "").strip() and (lead.custom_body or "").strip()
    )


def render_step1(db: Session, lead: AcquisitionLead) -> tuple[str, str]:
    """The step-1 subject + body this lead would receive: the
    per-lead tailored draft when set, else the shared step-1
    template. Placeholders are substituted either way. The
    compliance footer is NOT included (the sender appends it)."""
    if has_custom_step1(lead):
        return (
            _substitute(lead.custom_subject.strip(), lead),
            _substitute(lead.custom_body.strip(), lead),
        )
    template = (
        db.query(OutreachTemplate)
        .filter(OutreachTemplate.step == 1, OutreachTemplate.is_active == True)  # noqa: E712
        .first()
    )
    if template is None:
        ensure_templates(db)
        template = (
            db.query(OutreachTemplate)
            .filter(OutreachTemplate.step == 1)
            .first()
        )
    return render_template(template, lead)


# Standing cold-email draft rules, enforced on tailored drafts:
# subject shape, no em/en dash, plain text, word cap. Prices are
# banned outright; the checker looks for the obvious markers.
_DRAFT_PRICE_RE = re.compile(
    r"(\$\s?\d|USD\s?\d|€\s?\d|price\s*(is|:)|per\s+unit\s*[:$])", re.IGNORECASE
)


def validate_custom_step1(subject: str, body: str) -> list[str]:
    """Draft-rule violations for a tailored first email ([] = ok).

    Both fields empty means "use the template" and is valid.
    Exactly one field set is an error: a half override would send
    a mismatched subject/body pair."""
    subject = (subject or "").strip()
    body = (body or "").strip()
    if not subject and not body:
        return []
    errors: list[str] = []
    if not subject or not body:
        errors.append("主题和正文要么都填（定制首封），要么都留空（用模板）")
        return errors
    if not subject.lower().startswith("wholesale inquiry:"):
        errors.append("主题须以 “Wholesale inquiry:” 开头")
    if "—" in subject or "—" in body or "–" in subject or "–" in body:
        errors.append("正文/主题含破折号（— 或 –），请改用逗号或句号")
    words = len(re.findall(r"[A-Za-z0-9][A-Za-z0-9'./-]*", body))
    if words > 120:
        errors.append(f"正文 {words} 词，超过 120 词上限")
    if _DRAFT_PRICE_RE.search(body) or _DRAFT_PRICE_RE.search(subject):
        errors.append("正文/主题疑似含价格，开发信不得写价格")
    return errors


def set_custom_step1(
    db: Session, lead: AcquisitionLead, subject: str, body: str
) -> list[str]:
    """Save (or clear, when both empty) the lead's tailored first
    email. Returns draft-rule violations; nothing is saved when
    the list is non-empty."""
    errors = validate_custom_step1(subject, body)
    if errors:
        return errors
    lead.custom_subject = (subject or "").strip()
    lead.custom_body = (body or "").strip()
    db.add(lead)
    db.commit()
    return []


def unsubscribe_token(lead_id: int) -> str:
    """HMAC token for the one-click unsubscribe link of one lead."""
    raw = hmac.new(
        settings.secret_key.encode(),
        f"acq-unsub:{lead_id}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return raw[:32]


def verify_unsubscribe_token(lead_id: int, sig: str) -> bool:
    if not sig:
        return False
    return hmac.compare_digest(unsubscribe_token(lead_id), sig)


def unsubscribe_url(lead: AcquisitionLead) -> str | None:
    """Absolute one-click unsubscribe URL, or None when the public
    CRM origin is not configured (the footer then falls back to a
    reply-UNSUBSCRIBE instruction)."""
    base = (settings.uploads_base_url or "").rstrip("/")
    if not base:
        return None
    return (
        f"{base}/acquisition/unsubscribe"
        f"?lead_id={lead.id}&sig={unsubscribe_token(lead.id)}"
    )


def compliance_footer(lead: AcquisitionLead) -> str:
    """GDPR/CAN-SPAM footer: unsubscribe + sender identity + physical
    address. Appended to every outreach mail at send time."""
    lines = [
        "",
        "---",
        "You are receiving this email because your company distributes "
        "presentation and office electronics.",
    ]
    url = unsubscribe_url(lead)
    if url:
        lines.append(f"If you would rather not hear from us, unsubscribe here: {url}")
    else:
        lines.append(
            "If you would rather not hear from us, simply reply with UNSUBSCRIBE."
        )
    identity = settings.company_name
    if settings.company_address:
        identity += f" | {settings.company_address}"
    identity += f" | {settings.company_email}"
    if settings.company_website:
        identity += f" | {settings.company_website}"
    lines.append(identity)
    return "\n".join(lines)


def outreach_enabled(db: Session | None = None) -> bool:
    """Global outreach switch (default OFF). While off, the worker
    sends nothing, however many sequences are active."""
    from app.services import app_settings

    return app_settings.get_bool_setting(db, "outreach_enabled", False)


def outreach_daily_cap(db: Session | None = None) -> int:
    """Max outreach sends per UTC day (default 10)."""
    from app.services import app_settings

    return app_settings.get_int_setting(
        db, "outreach_daily_cap", 10, min_value=0, max_value=200
    )


def start_sequences(
    db: Session, lead_ids: list[int] | None = None,
    now: datetime | None = None,
) -> dict:
    """Start paused sequences (all, or the given leads), staggering
    first sends across days by the daily cap so a bulk start can
    never burst. Returns {"started": n}."""
    now = now or datetime.utcnow()
    cap = max(1, outreach_daily_cap(db))
    query = db.query(OutreachSequence).filter(
        OutreachSequence.status == SequenceStatus.PAUSED,
        OutreachSequence.current_step == 1,
    )
    if lead_ids:
        query = query.filter(OutreachSequence.lead_id.in_(lead_ids))
    seqs = query.order_by(OutreachSequence.id).all()
    # A bounced (invalid) address is never started again until a
    # human fixes the address and clears the flag. An unsubscribed
    # (DEAD) lead is terminal: never start its sequence again.
    seqs = [
        s for s in seqs
        if s.lead is not None and not s.lead.email_invalid
        and s.lead.status != LeadStatus.DEAD
    ]
    for i, seq in enumerate(seqs):
        day = i // cap
        slot = i % cap
        seq.status = SequenceStatus.ACTIVE
        seq.next_send_at = now + timedelta(days=day, minutes=45 * slot)
        db.add(seq)
    if seqs:
        db.commit()
    return {"started": len(seqs)}


def run_outreach(
    db: Session, now: datetime | None = None, send_fn=None
) -> dict:
    """Send every due sequence step (worker, hourly).

    `send_fn` defaults to mail_send.send_mail; tests pass a fake.
    Returns counts: sent / failed / skipped (no email) / no_account.
    A failure on one lead never blocks the others, and a failed step
    keeps its (past) next_send_at so the next hourly run retries it.
    """
    now = now or datetime.utcnow()
    send_fn = send_fn or send_mail
    ensure_templates(db)
    stats = {"sent": 0, "failed": 0, "skipped_no_email": 0, "no_account": 0}
    if not outreach_enabled(db):
        stats["disabled"] = 1
        return stats
    cap = outreach_daily_cap(db)
    if cap <= 0:
        stats["disabled"] = 1
        return stats
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    sent_today = (
        db.query(OutreachSend)
        .filter(
            OutreachSend.status == "sent",
            OutreachSend.sent_at >= day_start,
        )
        .count()
    )
    budget = cap - sent_today
    if budget <= 0:
        stats["capped"] = 1
        return stats
    from_email = resolve_from_email(db)
    if not from_email:
        return stats
    account = (
        db.query(MailAccount).filter(MailAccount.email == from_email).first()
    )
    if account is None or not account.can_send:
        stats["no_account"] = 1
        return stats
    due = (
        db.query(OutreachSequence)
        .filter(
            OutreachSequence.status == SequenceStatus.ACTIVE,
            OutreachSequence.next_send_at.isnot(None),
            OutreachSequence.next_send_at <= now,
        )
        .all()
    )
    for seq in due:
        if stats["sent"] >= budget:
            stats["capped"] = 1
            break
        lead = seq.lead
        if lead is not None and lead.status == LeadStatus.DEAD:
            # Unsubscribed after activation: terminal, never send again.
            seq.status = SequenceStatus.PAUSED
            seq.pause_reason = "unsubscribed"
            seq.next_send_at = None
            db.add(seq)
            db.commit()
            stats["skipped_dead"] = stats.get("skipped_dead", 0) + 1
            continue
        if lead is None or not lead.contact_email:
            seq.status = SequenceStatus.PAUSED
            db.add(seq)
            db.commit()
            stats["skipped_no_email"] += 1
            continue
        if lead.email_invalid:
            # The address bounced before: never send to it again.
            seq.status = SequenceStatus.PAUSED
            seq.pause_reason = "bounce"
            seq.next_send_at = None
            db.add(seq)
            db.commit()
            stats["skipped_no_email"] += 1
            continue
        template = (
            db.query(OutreachTemplate)
            .filter(
                OutreachTemplate.step == seq.current_step,
                OutreachTemplate.is_active == True,  # noqa: E712
            )
            .first()
        )
        if template is None:
            # No template for this step (disabled or past the last one):
            # the sequence is done — it never sends a 4th step.
            seq.status = SequenceStatus.COMPLETED
            seq.completed_at = now
            db.add(seq)
            db.commit()
            continue
        send_row = (
            db.query(OutreachSend)
            .filter(
                OutreachSend.sequence_id == seq.id,
                OutreachSend.step == seq.current_step,
            )
            .first()
        )
        if send_row is None:
            send_row = OutreachSend(
                sequence_id=seq.id,
                step=seq.current_step,
                planned_at=seq.next_send_at,
                status="pending",
            )
            db.add(send_row)
            db.flush()
        # Recipient-timezone send window (funnel batch): defer to
        # the next local business window instead of sending at 3am
        # their time. Unknown country = send as before.
        from app.services import funnel as _funnel

        window = _funnel.next_send_window(lead.country, now)
        if window is not None:
            seq.next_send_at = window
            db.add(seq)
            db.commit()
            stats["deferred_tz"] = stats.get("deferred_tz", 0) + 1
            continue
        variant = _funnel.ab_variant_for(lead, template)
        send_row.ab_variant = variant
        if not lead.ab_variant:
            lead.ab_variant = variant
        if seq.current_step == 1 and has_custom_step1(lead):
            subject, body = render_step1(db, lead)
        else:
            subject, body = render_template(template, lead)
            if variant == "b" and (template.subject_b or "").strip():
                subject = _substitute(template.subject_b.strip(), lead)
        body = body + compliance_footer(lead)
        try:
            sent_msg = send_fn(db, account, [lead.contact_email], [], subject, body)
            send_row.status = "sent"
            send_row.sent_at = now
            send_row.message_id = getattr(sent_msg, "id", None)
            send_row.error = ""
            if lead.status == LeadStatus.NEW:
                lead.status = LeadStatus.CONTACTED
            db.add(lead)
            next_step = seq.current_step + 1
            next_template = (
                db.query(OutreachTemplate)
                .filter(
                    OutreachTemplate.step == next_step,
                    OutreachTemplate.is_active == True,  # noqa: E712
                )
                .first()
            )
            if next_template is None:
                seq.status = SequenceStatus.COMPLETED
                seq.completed_at = now
                seq.next_send_at = None
            else:
                seq.current_step = next_step
                seq.next_send_at = now + timedelta(days=next_template.delay_days)
            db.add(seq)
            db.commit()
            stats["sent"] += 1
        except Exception as e:  # noqa: BLE001 — one bad send must not kill the run
            send_row.status = "failed"
            send_row.error = str(e)[:500]
            db.add(send_row)
            db.commit()
            stats["failed"] += 1
    return stats


# ---------------------------------------------------------------------
# Bounce detection
# ---------------------------------------------------------------------

_BOUNCE_SENDER_RE = re.compile(
    r"(mailer-daemon|postmaster|mail delivery|delivery subsystem)",
    re.IGNORECASE,
)
_BOUNCE_SUBJECT_RE = re.compile(
    r"(undeliverable|delivery status notification|mail delivery failed|"
    r"returned mail|delivery failure|failure notice|"
    r"message not delivered|delivery has failed)",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _looks_like_bounce(message: Message) -> bool:
    """A delivery-status notification: DSN sender or a failure
    subject. Deliberately narrow — a buyer writing "delivery
    failed" in a normal reply from their own address is not a
    bounce, so a failure subject only counts from a DSN-style
    sender or with a DSN subject shape."""
    sender = (message.sender or "").lower()
    subject = message.subject or ""
    if _BOUNCE_SENDER_RE.search(sender):
        return True
    return bool(_BOUNCE_SUBJECT_RE.search(subject)) and (
        "daemon" in sender or "postmaster" in sender or "noreply" in sender
        or "no-reply" in sender or "notification" in sender
    )


def detect_bounces(db: Session, now: datetime | None = None) -> list[int]:
    """Pause sequences whose sent step bounced; mark the address
    invalid. Returns the lead ids newly marked.

    Matching is strict so warm-up mail can never misfire: a
    candidate bounce must (a) look like a delivery-status
    notification, (b) arrive at/after the send it blames, and
    (c) either reference the sent message's Message-ID
    (In-Reply-To / References) or name the lead's exact contact
    email in its body. A bounce blames at most one send (the
    latest un-bounced send to that address before it arrived).
    Idempotent: sends already marked bounced are skipped.
    """
    now = now or datetime.utcnow()
    marked: list[int] = []
    sent_rows = (
        db.query(OutreachSend)
        .filter(
            OutreachSend.status == "sent",
            OutreachSend.bounced_at.is_(None),
            OutreachSend.sent_at.isnot(None),
        )
        .all()
    )
    if not sent_rows:
        return marked
    # Sent-message headers for Message-ID matching.
    header_by_send: dict[int, str] = {}
    msg_ids = [r.message_id for r in sent_rows if r.message_id]
    if msg_ids:
        for msg in db.query(Message).filter(Message.id.in_(msg_ids)).all():
            if msg.message_id_header:
                header_by_send[msg.id] = msg.message_id_header.strip().strip("<>")
    earliest_send = min(r.sent_at for r in sent_rows)
    bounces = (
        db.query(Message)
        .filter(
            Message.direction == MessageDirection.INCOMING,
            Message.is_deleted == False,  # noqa: E712
            Message.received_at >= earliest_send,
        )
        .order_by(Message.received_at.asc())
        .all()
    )
    for bounce in bounces:
        if not _looks_like_bounce(bounce):
            continue
        received = bounce.received_at or bounce.created_at
        refs = f"{bounce.in_reply_to or ''} {bounce.references_header or ''}"
        body_emails = {
            e.lower() for e in _EMAIL_RE.findall(bounce.body_text or "")
        }
        # Latest matching un-bounced send wins.
        match: OutreachSend | None = None
        for row in sorted(sent_rows, key=lambda r: r.sent_at, reverse=True):
            if row.bounced_at is not None or row.status != "sent":
                continue
            if received is not None and row.sent_at and received < row.sent_at:
                continue
            seq = row.sequence
            lead = seq.lead if seq is not None else None
            if lead is None or not lead.contact_email:
                continue
            header = header_by_send.get(row.message_id or -1, "")
            by_header = bool(header) and header in refs
            by_recipient = lead.contact_email.lower() in body_emails
            if by_header or by_recipient:
                match = row
                break
        if match is None:
            continue
        seq = match.sequence
        lead = seq.lead
        match.status = "bounced"
        match.bounced_at = received or now
        match.error = f"退信：{bounce.subject or '投递失败通知'}"
        db.add(match)
        if seq.status in (SequenceStatus.ACTIVE, SequenceStatus.PAUSED):
            seq.status = SequenceStatus.PAUSED
            seq.pause_reason = "bounce"
            seq.next_send_at = None
            db.add(seq)
        if not lead.email_invalid:
            lead.email_invalid = True
            db.add(lead)
            marked.append(lead.id)
        if lead.company_id:
            db.add(
                Note(
                    company_id=lead.company_id,
                    person_id=lead.person_id,
                    opportunity_id=lead.opportunity_id,
                    type=NoteType.EMAIL,
                    content=(
                        f"开发信退信：{lead.contact_email} 投递失败"
                        f"（{bounce.subject or '投递失败通知'}），序列已自动暂停，"
                        "该邮箱已标记无效。换可用邮箱后再手动恢复。"
                    ),
                    recorded_at=now,
                )
            )
        db.commit()
    return marked


# ---------------------------------------------------------------------
# Test send (pre-flight)
# ---------------------------------------------------------------------

def send_test_email(db: Session, lead: AcquisitionLead, recipient: str,
                    send_fn=None) -> dict:
    """Send this lead's rendered step-1 mail to the current user's
    own mailbox as a pre-flight check.

    ``recipient`` is the signed-in user's email (passed in by the
    router) — never a hardcoded address, so whoever clicks gets the
    test in their own inbox. The subject is prefixed "[TEST] "; no
    OutreachSend row is created (the daily cap is untouched) and no
    sequence state changes. Returns {"sent": bool, "error": str,
    "recipient": str}."""
    send_fn = send_fn or send_mail
    from_email = resolve_from_email(db)
    account = (
        db.query(MailAccount).filter(MailAccount.email == from_email).first()
        if from_email
        else None
    )
    recipient = (recipient or "").strip()
    if "@" not in recipient:
        return {"sent": False, "error": "当前账号没有可用邮箱，无法发送测试邮件",
                "recipient": recipient}
    if account is None or not account.can_send:
        return {"sent": False, "error": "发件邮箱未连接或无发送权限",
                "recipient": recipient}
    subject, body = render_step1(db, lead)
    body = body + compliance_footer(lead)
    try:
        send_fn(db, account, [recipient], [], f"[TEST] {subject}", body)
    except Exception as e:  # noqa: BLE001 — report, never raise to UI
        return {"sent": False, "error": str(e)[:300], "recipient": recipient}
    return {"sent": True, "error": "", "recipient": recipient}


# ---------------------------------------------------------------------
# Reply detection
# ---------------------------------------------------------------------

REPLY_TASK_PREFIX = "回复开发信："


def _ensure_reply_task(db: Session, lead: AcquisitionLead, reply: Message, now: datetime) -> None:
    """Same-day follow-up task for a sequence reply (deduped per
    opportunity: one open reply task at a time)."""
    if not lead.opportunity_id:
        return
    existing = (
        db.query(Task)
        .filter(
            Task.related_type == "opportunity",
            Task.related_id == lead.opportunity_id,
            Task.title.like(f"{REPLY_TASK_PREFIX}%"),
        )
        .first()
    )
    if existing is not None:
        return
    db.add(
        Task(
            title=f"{REPLY_TASK_PREFIX}{lead.company_name}",
            status=TaskStatus.OPEN,
            due_date=now.date(),
            related_type="opportunity",
            related_id=lead.opportunity_id,
            notes=(
                f"买家已回复开发信（{reply.subject or '无主题'}，"
                f"发件人 {reply.sender or lead.contact_email}）。"
                "请从 sales@gnker.com 跟进报价/样品。"
            ),
        )
    )


def detect_replies(db: Session, now: datetime | None = None) -> list[int]:
    """Mark leads whose buyer replied, and stop their sequences.

    Scans INCOMING mail (any account — a buyer may answer the
    outreach mailbox or the main mailbox) for a sender matching an
    active sequence's lead email, restricted to mail received after
    the sequence started. On a match: sequence -> replied, lead ->
    replied, the linked opportunity (still 询盘) -> 已确认, and a
    timeline note "买家已回复开发信". Never sends anything.
    Idempotent: only active sequences are considered, so a re-run
    after the first match is a no-op.
    """
    now = now or datetime.utcnow()
    marked: list[int] = []
    active = (
        db.query(OutreachSequence)
        .filter(OutreachSequence.status == SequenceStatus.ACTIVE)
        .all()
    )
    for seq in active:
        lead = seq.lead
        if lead is None or not lead.contact_email:
            continue
        if lead.status == LeadStatus.DEAD:
            continue  # unsubscribed is terminal, never resurrect to replied
        started = seq.started_at or seq.created_at
        reply = (
            db.query(Message)
            .filter(
                Message.direction == MessageDirection.INCOMING,
                Message.sender.ilike(lead.contact_email),
            )
            .order_by(Message.received_at.desc())
            .first()
        )
        if reply is None:
            continue
        received = reply.received_at or reply.created_at
        if started is not None and received is not None and received < started:
            continue
        seq.status = SequenceStatus.REPLIED
        seq.replied_at = now
        seq.next_send_at = None
        db.add(seq)
        lead.status = LeadStatus.REPLIED
        db.add(lead)
        if lead.opportunity_id:
            opp = (
                db.query(Opportunity)
                .filter(Opportunity.id == lead.opportunity_id)
                .first()
            )
            if opp is not None and opp.stage == OpportunityStage.INQUIRY:
                opp.stage = OpportunityStage.CONFIRMED
                db.add(opp)
        if lead.company_id:
            db.add(
                Note(
                    company_id=lead.company_id,
                    person_id=lead.person_id,
                    opportunity_id=lead.opportunity_id,
                    type=NoteType.EMAIL,
                    content=(
                        f"买家已回复开发信（{reply.subject or '无主题'}），"
                        "序列已自动停止，后续请从 sales@gnker.com 跟进。"
                    ),
                    recorded_at=now,
                )
            )
        _ensure_reply_task(db, lead, reply, now)
        db.commit()
        marked.append(lead.id)
    return marked


# ---------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------

def dashboard_stats(db: Session) -> dict:
    """All numbers the /acquisition dashboard needs, read live."""
    leads = db.query(AcquisitionLead).all()
    by_status: dict[str, int] = {s: 0 for s in LeadStatus.ALL}
    by_source: dict[str, int] = {}
    for lead in leads:
        by_status[lead.status] = by_status.get(lead.status, 0) + 1
        by_source[lead.source or "未标注"] = by_source.get(lead.source or "未标注", 0) + 1
    sequences = db.query(OutreachSequence).all()
    seq_by_status: dict[str, int] = {s: 0 for s in SequenceStatus.ALL}
    for seq in sequences:
        seq_by_status[seq.status] = seq_by_status.get(seq.status, 0) + 1
    sent_sequence_ids = {
        r[0]
        for r in db.query(OutreachSend.sequence_id)
        .filter(OutreachSend.status == "sent")
        .distinct()
        .all()
    }
    sent_steps = (
        db.query(OutreachSend).filter(OutreachSend.status == "sent").count()
    )
    bounced_steps = (
        db.query(OutreachSend).filter(OutreachSend.status == "bounced").count()
    )
    invalid_emails = sum(1 for lead in leads if lead.email_invalid)
    replied = seq_by_status.get(SequenceStatus.REPLIED, 0)
    reply_rate = (
        round(100.0 * replied / len(sent_sequence_ids), 1)
        if sent_sequence_ids
        else 0.0
    )
    opp_ids = [lead.opportunity_id for lead in leads if lead.opportunity_id]
    quotes = (
        db.query(Quote).filter(Quote.opportunity_id.in_(opp_ids)).count()
        if opp_ids
        else 0
    )
    recent_replies = (
        db.query(AcquisitionLead)
        .filter(AcquisitionLead.status == LeadStatus.REPLIED)
        .order_by(AcquisitionLead.updated_at.desc())
        .limit(10)
        .all()
    )
    since24 = datetime.utcnow() - timedelta(hours=24)
    auto_approved_24h = sum(
        1
        for lead in leads
        if lead.created_at
        and lead.created_at >= since24
        and "自动通过（ICP≥70·邮箱已验证）" in (lead.notes or "")
    )
    retailer_new_high_24h = (
        db.query(AcquisitionCandidate)
        .filter(
            AcquisitionCandidate.discovered_at >= since24,
            AcquisitionCandidate.icp_score >= 60,
            AcquisitionCandidate.buyer_type == "小零售商",
        )
        .count()
    )
    return {
        "total_leads": len(leads),
        "by_status": by_status,
        "by_source": by_source,
        "sequences": len(sequences),
        "seq_by_status": seq_by_status,
        "sent_steps": sent_steps,
        "bounced_steps": bounced_steps,
        "invalid_emails": invalid_emails,
        "auto_approved_24h": auto_approved_24h,
        "retailer_new_high_24h": retailer_new_high_24h,
        "sent_sequences": len(sent_sequence_ids),
        "replied": replied,
        "reply_rate": reply_rate,
        "opportunities": len(opp_ids),
        "quotes": quotes,
        "recent_replies": recent_replies,
    }
