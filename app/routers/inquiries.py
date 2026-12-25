"""Website inquiry intake — POST /api/inquiries (plan A).

The gnker.com inquiry form posts here directly (browser -> gnker-crm),
replacing the old crm-hooks -> frozen-Twenty chain. FormSubmit mail
stays the first hop and the primary record; this endpoint is the CRM
record.

Auth: X-Api-Token, reusing the collector-token mechanism (verify_token).
The website token is scoped by convention: it is only ever sent to this
endpoint, and this endpoint can only create inquiry records (a Company,
a Person, an Opportunity in stage询盘， plus one Note) — it cannot read
or change anything else. The token lives in public site JS by design,
so the endpoint also enforces: per-IP rate limiting, a honeypot field,
and an Origin/Referer allowlist (see below).

Dedup (fixes the old chain creating a duplicate Company per inquiry):
- an existing Person with the same email (case-insensitive) is reused,
  together with their Company;
- otherwise an existing Company with the same name (case-insensitive)
  is reused;
- only when neither matches is a Company created. One inquiry always
  creates one new Opportunity — an inquiry is a deal, not a duplicate.
"""

import hashlib
import time
from datetime import datetime, timedelta
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Company, Note, Opportunity, Person, Task, User
from app.models.note import NoteType
from app.models.opportunity import OpportunityStage
from app.services.api_tokens import verify_token

router = APIRouter(tags=["inquiries"])

# Browser origins allowed to post inquiries (the public site only).
ALLOWED_ORIGINS = {"https://gnker.com", "https://www.gnker.com"}

# Per-IP rate limit: at most 10 inquiry posts per 60-second window.
# In-memory by design — the app runs as a single uvicorn process and
# the cap only needs to stop bulk spam, not to be exact across restarts.
RATE_LIMIT_WINDOW_SECONDS = 60
RATE_LIMIT_MAX = 10
_rate_buckets: dict[str, list[float]] = {}

REQUIRED_FIELDS = ["name", "email", "country", "category", "message"]

# Column lengths the payload is truncated to (never 500 on overlong input).
SHORT_LIMITS = {
    "name": 255,
    "company": 255,
    "email": 255,
    "country": 100,
    "category": 255,
    "model": 255,
}
LONG_LIMITS = {
    "message": 10000,
    "customization": 10000,
    "customization_details": 10000,
    "configuration": 255,
}


def _short(value, limit: int) -> str:
    """Coerce any JSON scalar to a truncated string.

    The site JS sends form values as strings, but a JSON client may
    send a number (quantity: 5) or an array — that used to 500 with
    AttributeError ('int' object has no attribute 'strip'). Coerce
    instead of crashing; a wrong type is still validated downstream.
    """
    if value is None:
        return ""
    if isinstance(value, list):
        value = ", ".join(str(v).strip() for v in value if str(v).strip())
    return str(value).strip()[:limit]


def _client_ip(request: Request) -> str:
    """First X-Forwarded-For hop (Nginx sets it), else the peer address."""
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")
    first = forwarded[0].strip() if forwarded else ""
    if first:
        return first
    return (request.client.host if request.client else "") or "unknown"


def _rate_limited(ip: str) -> bool:
    now = time.monotonic()
    window_start = now - RATE_LIMIT_WINDOW_SECONDS
    hits = [t for t in _rate_buckets.get(ip, []) if t > window_start]
    if len(hits) >= RATE_LIMIT_MAX:
        _rate_buckets[ip] = hits
        return True
    hits.append(now)
    _rate_buckets[ip] = hits
    return False


def _origin_allowed(request: Request) -> bool:
    """Browsers send Origin (or Referer); curl/server calls send neither.

    A present Origin/Referer must be the public site. Absent headers
    mean a non-browser caller, which the token + rate limit still cover.
    """
    origin = (request.headers.get("origin") or "").strip()
    if origin:
        return origin in ALLOWED_ORIGINS
    referer = (request.headers.get("referer") or "").strip()
    if referer:
        try:
            host = urlparse(referer)
            return f"{host.scheme}://{host.netloc}" in ALLOWED_ORIGINS
        except ValueError:
            return False
    return True


async def _payload(request: Request) -> dict:
    """Accept JSON or form-encoded bodies (the site JS sends JSON; a
    plain form post without JS sends form data)."""
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        try:
            data = await request.json()
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}
    try:
        form = await request.form()
    except Exception:
        return {}
    data = {}
    for key in form.keys():
        values = form.getlist(key)
        data[key] = values[0] if len(values) == 1 else values
    # AIO checkboxes arrive as customization[] (possibly several values).
    if "customization[]" in data:
        raw = data.pop("customization[]")
        picked = raw if isinstance(raw, list) else [raw]
        picked = [str(v).strip() for v in picked if str(v).strip()]
        if picked:
            data["customization"] = ", ".join(picked)
    return data


def _summary(data: dict) -> str:
    """Structured summary for Opportunity.notes (one line per field)."""
    lines = [
        f"类别：{data.get('category') or '—'}",
        f"型号：{data.get('model') or '—'}",
        f"配置：{data.get('configuration') or '—'}",
        f"数量：{data.get('quantity') or '—'}",
        f"定制：{data.get('customization') or '—'}",
    ]
    details = (data.get("customization_details") or "").strip()
    if details:
        lines.append(f"定制详情：{details}")
    source = (data.get("sourceWebsite") or "").strip()
    if source:
        lines.append(f"来源页面：{source}")
    from app.services.attribution import parse_utm

    utm = parse_utm(data, source)
    if utm:
        lines.append(
            "UTM：" + " / ".join(
                utm[k] for k in ("utm_source", "utm_medium", "utm_campaign")
                if utm.get(k)
            )
        )
    return "\n".join(lines)


def _full_text(data: dict) -> str:
    """Complete inquiry text for the Note (the message plus every field
    the old chain dropped: category / model / quantity / configuration /
    customization)."""
    lines = [
        "【网站询盘】",
        f"联系人：{data.get('name')}",
        f"公司：{data.get('company') or '—'}",
        f"邮箱：{data.get('email')}",
        f"国家：{data.get('country')}",
        f"类别：{data.get('category')}",
        f"型号：{data.get('model') or '—'}",
        f"数量：{data.get('quantity') or '—'}",
        f"配置：{data.get('configuration') or '—'}",
        f"定制：{data.get('customization') or '—'}",
    ]
    details = (data.get("customization_details") or "").strip()
    if details:
        lines.append(f"定制详情：{details}")
    source = (data.get("sourceWebsite") or "").strip()
    if source:
        lines.append(f"来源页面：{source}")
    lines.append("")
    lines.append(data.get("message") or "")
    return "\n".join(lines)


# Idempotency: the same inquiry (email + message + model + category)
# re-submitted within 10 minutes returns the original record instead
# of creating a duplicate opportunity/note/task. The fingerprint is
# stored as a marker on the Note so dedup survives restarts; model /
# category are part of it so a genuinely different inquiry from the
# same buyer with the same message text still creates a new deal.
DEDUP_WINDOW = timedelta(minutes=10)


def _dedup_fingerprint(clean: dict) -> str:
    raw = "\x00".join([
        (clean.get("email") or "").strip().lower(),
        (clean.get("message") or "").strip(),
        (clean.get("model") or "").strip(),
        (clean.get("category") or "").strip(),
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@router.post("/api/inquiries", status_code=201)
async def create_inquiry(request: Request, db: Session = Depends(get_db)):
    token = verify_token(db, request.headers.get("X-Api-Token"))
    if token is None:
        return JSONResponse(
            {"error": "invalid or missing API token"}, status_code=401
        )
    ip = _client_ip(request)
    if _rate_limited(ip):
        print(f"[inquiries] rate-limited {ip}", flush=True)
        return JSONResponse(
            {"error": "too many requests, please try again later"},
            status_code=429,
        )
    if not _origin_allowed(request):
        print(f"[inquiries] blocked origin from {ip}", flush=True)
        return JSONResponse({"error": "origin not allowed"}, status_code=403)
    data = await _payload(request)
    # Honeypot: a filled _honey means a bot — reject without writing.
    if str(data.get("_honey") or "").strip():
        print(f"[inquiries] honeypot hit from {ip}", flush=True)
        return JSONResponse({"error": "invalid submission"}, status_code=400)
    clean = {}
    for field, limit in SHORT_LIMITS.items():
        clean[field] = _short(data.get(field), limit)
    for field, limit in LONG_LIMITS.items():
        clean[field] = _short(data.get(field), limit)
    clean["quantity"] = _short(data.get("quantity"), 100)
    clean["sourceWebsite"] = _short(data.get("sourceWebsite"), 500)
    for _utm_field in ("utm_source", "utm_medium", "utm_campaign"):
        clean[_utm_field] = _short(data.get(_utm_field), 120)
    missing = [f for f in REQUIRED_FIELDS if not clean.get(f)]
    if missing:
        return JSONResponse(
            {"error": "missing required field(s)", "fields": missing},
            status_code=400,
        )
    if "@" not in clean["email"]:
        return JSONResponse(
            {"error": "missing required field(s)", "fields": ["email"]},
            status_code=400,
        )
    company_name = clean["company"] or clean["name"]
    email_lower = clean["email"].lower()
    fingerprint = _dedup_fingerprint(clean)
    recent_note = (
        db.query(Note)
        .join(Person, Note.person_id == Person.id)
        .filter(
            func.lower(Person.email) == email_lower,
            Note.content.like(f"%[inquiry-dedup:{fingerprint}]%"),
            Note.created_at >= datetime.utcnow() - DEDUP_WINDOW,
        )
        .order_by(Note.id.desc())
        .first()
    )
    if recent_note is not None and recent_note.opportunity_id:
        opp = db.get(Opportunity, recent_note.opportunity_id)
        if opp is not None:
            return {
                "opportunityId": opp.id,
                "companyId": recent_note.company_id,
                "personId": recent_note.person_id,
                "companyName": opp.company.name if opp.company else company_name,
                "duplicate": True,
            }
    person = (
        db.query(Person)
        .filter(func.lower(Person.email) == email_lower)
        .first()
    )
    company = None
    if person is not None:
        company = person.company
    if company is None:
        company = (
            db.query(Company)
            .filter(func.lower(Company.name) == company_name.lower())
            .first()
        )
    if company is None:
        company = Company(
            name=company_name,
            country=clean["country"],
            # "网站" = the public site; Twenty's equivalent was
            # laiYuan DU_LI_ZHAN (独立站).
            source="网站",
            website=clean["sourceWebsite"],
        )
        db.add(company)
        db.flush()
    else:
        # Fill gaps on a reused company, never overwrite what is there.
        if not company.country:
            company.country = clean["country"]
        if not company.website:
            company.website = clean["sourceWebsite"]
    if person is None:
        person = Person(
            company_id=company.id,
            name=clean["name"],
            email=clean["email"],
        )
        db.add(person)
        db.flush()
    from app.services.attribution import parse_utm, stamp

    if stamp(person, parse_utm(clean, clean["sourceWebsite"])):
        db.add(person)
    opportunity = Opportunity(
        company_id=company.id,
        person_id=person.id,
        title=f"询盘 - {company_name}",
        stage=OpportunityStage.INQUIRY,
        source="网站询盘",
        notes=_summary(clean),
    )
    db.add(opportunity)
    db.flush()
    from app.services.permissions import pick_assignee
    _assignee = pick_assignee(db, clean.get("country", ""))
    if _assignee:
        opportunity.owner_user_id = _assignee
        if not company.owner_user_id:
            company.owner_user_id = _assignee
        if not person.owner_user_id:
            person.owner_user_id = _assignee
    db.add(
        Note(
            company_id=company.id,
            person_id=person.id,
            opportunity_id=opportunity.id,
            type=NoteType.NOTE,
            content=_full_text(clean) + f"\n[inquiry-dedup:{fingerprint}]",
        )
    )
    # A new inquiry must never sit unanswered: same-day reply task,
    # retired by hand once the customer has been answered (the
    # stuck-deal rule takes over after 7 quiet days).
    from datetime import date

    _assignee_user = db.get(User, _assignee) if _assignee else None
    db.add(
        Task(
            title=f"回复网站询盘：{company_name}",
            owner_user_id=_assignee,
            owner=(
                (_assignee_user.display_name or _assignee_user.email)
                if _assignee_user else ""
            ),
            due_date=date.today(),
            related_type="opportunity",
            related_id=opportunity.id,
            notes=(
                "[inquiry:auto] 网站询盘自动建单，尽快回复客户。"
                f"客户邮箱：{clean['email']}"
            ),
        )
    )
    db.commit()
    return {
        "opportunityId": opportunity.id,
        "companyId": company.id,
        "personId": person.id,
        "companyName": company.name,
    }
