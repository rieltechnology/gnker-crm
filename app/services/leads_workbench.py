"""Leads workbench (2026-12-18): queue classification, filtering,
bulk actions and CSV export for /acquisition/leads.

Queues (operator-facing work queues, computed server-side):
- needs_action 需要处理： bounced/invalid email, or a replied
  lead whose follow-up task is still open.
- waiting 待启动： sequence paused at step 1 (never started), or
  no sequence yet (no contact email found).
- active 进行中： sequence active, or paused mid-sequence by a
  human (step > 1).
- replied 已回复： sequence replied and no open follow-up task.
- done 已完成/已失效： sequence completed, or lead dead
  (unsubscribed / marked invalid-and-closed).

Precedence: needs_action first (a bounced lead is always an
exception), then done, replied, active, waiting.

Nothing here sends mail. Bulk start delegates to
acquisition.start_sequences, so the daily cap, 45-minute slot
staggering and the outreach switch keep their exact phase-1
semantics: starting marks sequences ACTIVE, and the worker
still sends nothing while the switch is off.
"""

from __future__ import annotations

import csv
import io
from datetime import datetime

from sqlalchemy.orm import Session

from app.models import (
    AcquisitionCandidate,
    AcquisitionLead,
    LeadStatus,
    Note,
    OutreachSend,
    OutreachSequence,
    SequenceStatus,
    Task,
)
from app.models.task import TaskStatus
from app.services import acquisition as acq

WAVES = ("首波", "第二波", "待定")

QUEUES = ("needs_action", "waiting", "active", "replied", "done")
QUEUE_LABELS = {
    "needs_action": "需要处理",
    "waiting": "待启动",
    "active": "进行中",
    "replied": "已回复",
    "done": "已完成/已失效",
}

EMAIL_STATUS_LABELS = {
    "verified": "已验证",
    "mx_ok": "域名可收信",
    "invalid": "无效（退信）",
    "none": "无邮箱",
    "unlabeled": "未标注",
}


def _open_reply_task_opp_ids(db: Session) -> set[int]:
    rows = (
        db.query(Task.related_id)
        .filter(
            Task.related_type == "opportunity",
            Task.status == TaskStatus.OPEN,
            Task.title.like(f"{acq.REPLY_TASK_PREFIX}%"),
        )
        .all()
    )
    return {r[0] for r in rows if r[0]}


def classify_queue(
    lead: AcquisitionLead,
    seq: OutreachSequence | None,
    open_reply_opps: set[int],
) -> str:
    """The work queue one lead belongs to (see module docstring)."""
    if lead.email_invalid or (
        seq is not None
        and seq.status == SequenceStatus.PAUSED
        and seq.pause_reason == "bounce"
    ):
        return "needs_action"
    if (
        lead.status == LeadStatus.REPLIED
        and lead.opportunity_id in open_reply_opps
    ):
        return "needs_action"
    if lead.status == LeadStatus.DEAD or (
        seq is not None and seq.status == SequenceStatus.COMPLETED
    ):
        return "done"
    if seq is not None and seq.status == SequenceStatus.REPLIED:
        return "replied"
    if seq is not None and (
        seq.status == SequenceStatus.ACTIVE
        or (seq.status == SequenceStatus.PAUSED and seq.current_step > 1)
    ):
        return "active"
    return "waiting"


def _sequences_by_lead(db: Session) -> dict[int, OutreachSequence]:
    return {s.lead_id: s for s in db.query(OutreachSequence).all()}


def queue_counts(db: Session) -> dict[str, int]:
    seqs = _sequences_by_lead(db)
    open_opps = _open_reply_task_opp_ids(db)
    counts = {q: 0 for q in QUEUES}
    for lead in db.query(AcquisitionLead).all():
        counts[classify_queue(lead, seqs.get(lead.id), open_opps)] += 1
    return counts


def _email_status_map(db: Session) -> dict[str, str]:
    """contact email -> enrichment status, from candidates whose
    enriched/AI email matches. Only verified/mx_ok are surfaced;
    everything else is honestly 未标注."""
    out: dict[str, str] = {}
    for cand in db.query(AcquisitionCandidate).all():
        for email in (cand.enrich_email, cand.ai_contact_email):
            email = (email or "").strip().lower()
            if email and cand.enrich_status in ("verified", "mx_ok"):
                out[email] = cand.enrich_status
    return out


def email_status_of(lead: AcquisitionLead, status_map: dict[str, str]) -> str:
    if lead.email_invalid:
        return "invalid"
    email = (lead.contact_email or "").strip().lower()
    if not email:
        return "none"
    return status_map.get(email, "unlabeled")


def tier_of_score(score: int) -> str:
    if score >= 70:
        return "70+"
    if score >= 60:
        return "60-69"
    if score >= 40:
        return "40-59"
    return "<40"


def _step_states(db: Session) -> dict[int, dict[int, str]]:
    """lead_id -> {step: sent|bounced|failed|pending}."""
    out: dict[int, dict[int, str]] = {}
    rows = (
        db.query(OutreachSend, OutreachSequence.lead_id)
        .join(OutreachSequence, OutreachSend.sequence_id == OutreachSequence.id)
        .all()
    )
    for send, lead_id in rows:
        out.setdefault(lead_id, {})[send.step] = send.status
    return out


def _last_activity(
    lead: AcquisitionLead,
    seq: OutreachSequence | None,
    sends: list[OutreachSend],
) -> datetime | None:
    stamps = []
    for send in sends:
        if send.sent_at:
            stamps.append(send.sent_at)
        if send.bounced_at:
            stamps.append(send.bounced_at)
    if seq is not None and seq.replied_at:
        stamps.append(seq.replied_at)
    if stamps:
        return max(stamps)
    return lead.created_at


def list_leads(
    db: Session,
    *,
    queue: str = "",
    q: str = "",
    country: str = "",
    batch: str = "",
    tier: str = "",
    email_status: str = "",
    custom: str = "",
    wave: str = "",
    buyer_type: str = "",
    sort: str = "score",
) -> list[dict]:
    """Filtered, sorted workbench rows (dicts ready for the
    template and CSV export). Queue counts are computed by
    queue_counts() separately so tabs always show live totals."""
    seqs = _sequences_by_lead(db)
    open_opps = _open_reply_task_opp_ids(db)
    status_map = _email_status_map(db)
    step_states = _step_states(db)
    sends_by_lead: dict[int, list[OutreachSend]] = {}
    for send, lead_id in (
        db.query(OutreachSend, OutreachSequence.lead_id)
        .join(OutreachSequence, OutreachSend.sequence_id == OutreachSequence.id)
        .all()
    ):
        sends_by_lead.setdefault(lead_id, []).append(send)

    query = db.query(AcquisitionLead)
    if q:
        like = f"%{q.strip()}%"
        query = query.filter(
            (AcquisitionLead.company_name.ilike(like))
            | (AcquisitionLead.contact_email.ilike(like))
            | (AcquisitionLead.website.ilike(like))
        )
    if country:
        query = query.filter(AcquisitionLead.country == country)
    if batch:
        query = query.filter(AcquisitionLead.batch == batch)
    if wave in WAVES:
        query = query.filter(AcquisitionLead.wave == wave)
    if buyer_type:
        query = query.filter(AcquisitionLead.lead_type == buyer_type)
    if custom == "custom":
        query = query.filter(
            AcquisitionLead.custom_subject != "",
            AcquisitionLead.custom_body != "",
        )
    elif custom == "template":
        query = query.filter(
            (AcquisitionLead.custom_subject == "")
            | (AcquisitionLead.custom_body == "")
        )

    rows: list[dict] = []
    for lead in query.all():
        seq = seqs.get(lead.id)
        lead_queue = classify_queue(lead, seq, open_opps)
        if queue in QUEUES and lead_queue != queue:
            continue
        lead_tier = tier_of_score(lead.lead_score or 0)
        if tier and lead_tier != tier:
            continue
        estatus = email_status_of(lead, status_map)
        if email_status and estatus != email_status:
            continue
        rows.append(
            {
                "lead": lead,
                "seq": seq,
                "queue": lead_queue,
                "tier": lead_tier,
                "email_status": estatus,
                "email_status_label": EMAIL_STATUS_LABELS[estatus],
                "custom": acq.has_custom_step1(lead),
                "auto_approved": "自动通过（ICP≥70·邮箱已验证）" in (lead.notes or ""),
                "steps": step_states.get(lead.id, {}),
                "last_activity": _last_activity(
                    lead, seq, sends_by_lead.get(lead.id, [])
                ),
                "next_send_at": seq.next_send_at if seq else None,
            }
        )

    if sort == "next_send":
        rows.sort(
            key=lambda r: (
                r["next_send_at"] is None,
                r["next_send_at"] or datetime.max,
                -(r["lead"].lead_score or 0),
            )
        )
    elif sort == "updated":
        rows.sort(key=lambda r: r["lead"].updated_at or datetime.min, reverse=True)
    else:  # score (default)
        rows.sort(
            key=lambda r: (
                -(r["lead"].lead_score or 0),
                r["lead"].company_name.lower(),
            )
        )
    return rows


def filter_options(db: Session) -> dict:
    """Distinct filter values present in the data."""
    countries = sorted(
        {r[0] for r in db.query(AcquisitionLead.country).all() if r[0]}
    )
    batches = sorted(
        {r[0] for r in db.query(AcquisitionLead.batch).all() if r[0]},
        reverse=True,
    )
    return {"countries": countries, "batches": batches}


def wave_counts(db: Session) -> dict[str, int]:
    counts = {w: 0 for w in WAVES}
    for (wave,) in db.query(AcquisitionLead.wave).all():
        counts[wave if wave in WAVES else "待定"] += 1
    return counts


# ---------------------------------------------------------------------
# Bulk actions
# ---------------------------------------------------------------------

def bulk_start(db: Session, lead_ids: list[int]) -> dict:
    """Start the selected paused sequences via the phase-1 path
    (daily-cap staggering, invalid emails skipped). Returns
    {"started": n, "skipped": m}; the outreach switch still
    governs actual sending in the worker."""
    ids = [i for i in lead_ids if i]
    if not ids:
        return {"started": 0, "skipped": 0}
    eligible = (
        db.query(OutreachSequence)
        .join(AcquisitionLead, OutreachSequence.lead_id == AcquisitionLead.id)
        .filter(
            OutreachSequence.lead_id.in_(ids),
            OutreachSequence.status == SequenceStatus.PAUSED,
            OutreachSequence.current_step == 1,
            AcquisitionLead.email_invalid == False,  # noqa: E712
            AcquisitionLead.contact_email != "",
        )
        .count()
    )
    result = acq.start_sequences(db, ids)
    started = int(result.get("started", 0))
    return {"started": started, "skipped": max(0, len(ids) - started),
            "eligible": eligible}


def bulk_pause(db: Session, lead_ids: list[int]) -> dict:
    paused = 0
    for seq in (
        db.query(OutreachSequence)
        .filter(
            OutreachSequence.lead_id.in_(lead_ids),
            OutreachSequence.status == SequenceStatus.ACTIVE,
        )
        .all()
    ):
        seq.status = SequenceStatus.PAUSED
        db.add(seq)
        paused += 1
    if paused:
        db.commit()
    return {"paused": paused, "skipped": max(0, len(lead_ids) - paused)}


def set_wave(db: Session, lead_ids: list[int], wave: str) -> dict:
    if wave not in WAVES:
        return {"updated": 0}
    updated = 0
    for lead in (
        db.query(AcquisitionLead)
        .filter(AcquisitionLead.id.in_(lead_ids))
        .all()
    ):
        lead.wave = wave
        db.add(lead)
        updated += 1
    if updated:
        db.commit()
    return {"updated": updated}


# ---------------------------------------------------------------------
# Detail timeline + CSV
# ---------------------------------------------------------------------

def lead_timeline(db: Session, lead: AcquisitionLead) -> list[dict]:
    """Chronological events for the detail panel: sends (with
    subject), bounces, replies, notes. Newest first."""
    events: list[dict] = []
    seq = lead.sequence
    if seq is not None:
        for send in seq.sends:
            if send.sent_at:
                subject = ""
                if send.message_id:
                    from app.models import Message

                    msg = db.query(Message).filter_by(id=send.message_id).first()
                    subject = msg.subject if msg else ""
                events.append(
                    {
                        "at": send.sent_at,
                        "kind": "sent",
                        "label": f"已发送第 {send.step} 封",
                        "detail": subject,
                    }
                )
            if send.bounced_at:
                events.append(
                    {
                        "at": send.bounced_at,
                        "kind": "bounced",
                        "label": f"第 {send.step} 封退信",
                        "detail": send.error or "",
                    }
                )
            if send.status == "failed" and send.error:
                events.append(
                    {
                        "at": send.planned_at or send.created_at,
                        "kind": "failed",
                        "label": f"第 {send.step} 封发送失败",
                        "detail": send.error,
                    }
                )
        if seq.replied_at:
            events.append(
                {
                    "at": seq.replied_at,
                    "kind": "replied",
                    "label": "买家已回复",
                    "detail": "",
                }
            )
    if lead.company_id:
        for note in (
            db.query(Note)
            .filter(Note.company_id == lead.company_id)
            .order_by(Note.recorded_at.desc())
            .limit(20)
            .all()
        ):
            events.append(
                {
                    "at": note.recorded_at,
                    "kind": "note",
                    "label": "时间线记录",
                    "detail": note.content,
                }
            )
    events.sort(key=lambda e: e["at"] or datetime.min, reverse=True)
    return events


CSV_COLUMNS = [
    ("company", "公司"),
    ("country", "国家"),
    ("contact_email", "联系邮箱"),
    ("icp_score", "ICP分"),
    ("status", "线索状态"),
    ("sequence_state", "序列状态"),
    ("wave", "波次"),
    ("batch", "批次"),
]


def export_csv(rows: list[dict]) -> str:
    """CSV for the given workbench rows (no prices anywhere)."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([label for _, label in CSV_COLUMNS])
    for row in rows:
        lead = row["lead"]
        seq = row["seq"]
        if seq is None:
            seq_state = "无序列"
        elif seq.status == SequenceStatus.PAUSED and seq.current_step == 1:
            seq_state = "待启动"
        else:
            seq_state = {
                SequenceStatus.ACTIVE: "进行中",
                SequenceStatus.PAUSED: "已暂停",
                SequenceStatus.REPLIED: "已回复",
                SequenceStatus.COMPLETED: "已完成",
            }.get(seq.status, seq.status)
            if seq.pause_reason == "bounce":
                seq_state += "（退信）"
        from app.services.security_guards import sanitize_spreadsheet_row

        writer.writerow(sanitize_spreadsheet_row(
            [
                lead.company_name,
                lead.country or "",
                lead.contact_email or "",
                lead.lead_score or 0,
                LeadStatus.LABELS.get(lead.status, lead.status),
                seq_state,
                lead.wave or "待定",
                lead.batch or "",
            ]
        ))
    return buf.getvalue()
