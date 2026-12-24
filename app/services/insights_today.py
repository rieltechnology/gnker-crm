"""Batch C: today insight card — funnel, source mix, response
median, stale opportunities. Honest zeros, never invented."""

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.models import Opportunity
from app.models.opportunity import OpportunityStage

# Funnel steps: label -> stages counted at-or-beyond that step is
# NOT used; each step counts opportunities currently in the mapped
# stages, conversion = step / 询盘 total (all non-lost + lost).
FUNNEL = (
    ("询盘", (OpportunityStage.INQUIRY, OpportunityStage.CONFIRMED)),
    ("报价", (OpportunityStage.QUOTE_SENT,)),
    ("样品", (OpportunityStage.SAMPLE_SENT, OpportunityStage.NEGOTIATION)),
    ("成交", (OpportunityStage.WON,)),
)

SOURCE_BUCKETS = (
    ("网站", ("网站", "website", "web", "询盘表单", "报价申请")),
    ("WhatsApp", ("whatsapp",)),
    ("Messenger", ("messenger", "facebook")),
    ("邮件", ("邮件", "email", "mail", "开发信")),
    ("获客", ("获客", "acquisition", "tradekey", "b2b", "平台",
              "展会", "海关", "volza", "ted", "ungm")),
)


def _stage_value(opp) -> str:
    stage = opp.stage
    return stage.value if hasattr(stage, "value") else str(stage)


def today_insight(db: Session, whatsapp: dict | None = None) -> dict:
    opps = db.query(Opportunity).all()
    total = len(opps)
    funnel = []
    for label, stages in FUNNEL:
        values = {s.value for s in stages}
        count = sum(1 for o in opps if _stage_value(o) in values)
        funnel.append({
            "label": label,
            "count": count,
            "conversion": (
                f"{round(count * 100 / total)}%" if total else "—"
            ),
        })
    lost = sum(
        1 for o in opps if _stage_value(o) == OpportunityStage.LOST.value
    )

    source_counts = {label: 0 for label, _ in SOURCE_BUCKETS}
    source_counts["其他"] = 0
    for opp in opps:
        source = (opp.source or "").strip().lower()
        bucket = "其他"
        if source:
            for label, needles in SOURCE_BUCKETS:
                if any(n in source for n in needles):
                    bucket = label
                    break
        source_counts[bucket] += 1
    source_mix = [
        {"label": label, "count": count,
         "share": f"{round(count * 100 / total)}%" if total else "—",
         "share_pct": round(count * 100 / total) if total else 0}
        for label, count in source_counts.items()
    ]
    # Donut conic-gradient segments (real counts only).
    _colors = ["#0f766e", "#0a2138", "#2dd4bf", "#64748b", "#94a3b8", "#cbd5e1"]
    _acc, _segs = 0.0, []
    for i, row in enumerate(source_mix):
        row["color"] = _colors[i % len(_colors)]
        if total and row["count"]:
            start = _acc * 100 / total
            _acc += row["count"]
            _segs.append(f"{row['color']} {start:.1f}% {_acc * 100 / total:.1f}%")
    donut_gradient = ", ".join(_segs) if _segs else "#e2e8f0 0% 100%"
    # Funnel bar heights relative to the largest step.
    _fmax = max((f["count"] for f in funnel), default=0)
    for f in funnel:
        f["height_pct"] = max(18, round(f["count"] * 100 / _fmax)) if _fmax else 18
    # Trend: new opportunities per month, last 6 months (real).
    _now = datetime.utcnow()
    trend = []
    for back in range(5, -1, -1):
        y, m = _now.year, _now.month - back
        while m <= 0:
            m += 12; y -= 1
        cnt = sum(1 for o in opps if o.created_at and o.created_at.year == y and o.created_at.month == m)
        trend.append({"label": f"{m}月", "count": cnt})
    _tmax = max((t["count"] for t in trend), default=0) or 1
    _pts = []
    for i, t in enumerate(trend):
        x = 40 + i * 100
        y = 180 - round(t["count"] * 140 / _tmax)
        t["x"], t["y"] = x, y
        _pts.append(f"{x},{y}")
    trend_points = " ".join(_pts)

    # Caller (today page) computes whatsapp_stats once and passes
    # it in; only compute here when called standalone.
    if whatsapp is not None:
        stats = whatsapp
    else:
        from app.services import whatsapp_stats

        stats = whatsapp_stats.whatsapp_stats(db)
    response = stats.get("first_response") or {}

    cutoff = datetime.utcnow() - timedelta(days=14)
    open_stages = {
        OpportunityStage.INQUIRY.value, OpportunityStage.CONFIRMED.value,
        OpportunityStage.QUOTE_SENT.value, OpportunityStage.SAMPLE_SENT.value,
        OpportunityStage.NEGOTIATION.value,
    }
    stale = [
        o for o in opps
        if _stage_value(o) in open_stages
        and (o.updated_at or datetime.min) < cutoff
    ]
    stale.sort(key=lambda o: o.updated_at or datetime.min)
    stale_rows = [
        {
            "opportunity": o,
            "days": max(
                0, (datetime.utcnow() - (o.updated_at or datetime.utcnow())).days
            ),
        }
        for o in stale[:5]
    ]
    return {
        "funnel": funnel,
        "total_opportunities": total,
        "lost": lost,
        "source_mix": source_mix,
        "donut_gradient": donut_gradient,
        "trend": trend,
        "trend_points": trend_points,
        "response_median_label": response.get("median_label") or "—",
        "response_sample_count": response.get("sample_count") or 0,
        "stale_count": len(stale),
        "stale_rows": stale_rows,
    }
