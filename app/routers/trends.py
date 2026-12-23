"""Trends panel — Google Trends keyword tool (page + CSV export + test).

One authenticated page (the app's AuthMiddleware already requires a
login for every route here): keyword input with up to 5 comparison
terms, geo / time / category selectors, a server-rendered SVG interest
chart, growth metrics, related Top/Rising tables, a top-regions table,
anchor-based estimated search volume, and CSV export. The Trends
fetch itself lives in app.services.trends (same method as the
WordPress Trends Panel plugin); this router only validates params,
applies the anchor rule and renders.
"""

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from app.config import settings
from app.rendering import templates
from app.models import User
from app.routers.common import page_ctx
from app.services.auth import get_current_user, get_manager_or_admin
from app.services import trends as trends_svc
from app.services.trends import (
    CATEGORY_OPTIONS,
    GEO_OPTIONS,
    SERIES_COLORS,
    TIME_OPTIONS,
    TrendsError,
    average_index,
    build_csv,
    estimate_volume,
    format_change,
    growth_metrics,
    parse_keywords,
    resolve_anchor,
    svg_multi_line_chart,
)

router = APIRouter(tags=["trends"])


def _validate(geo, time_range, category):
    """Coerce the three selectors to allowed values (bad input falls
    back to the defaults instead of erroring)."""
    if geo not in GEO_OPTIONS:
        geo = ""
    if time_range not in TIME_OPTIONS:
        time_range = "today 12-m"
    try:
        category = int(category)
    except (TypeError, ValueError):
        category = 0
    if category not in CATEGORY_OPTIONS:
        category = 0
    return geo, time_range, category


def _load(keywords_raw, geo, time_range, category, refresh=False):
    """Parse keywords, apply the anchor rule, fetch (cached unless
    ``refresh``). Returns the template context pieces; on any failure
    ``error`` carries a Chinese message and ``result`` stays None."""
    ctx = {
        "keywords": [],
        "error": None,
        "result": None,
        "chart_svg": "",
        "chart_colors": [],
        "metrics": [],
        "estimates": None,
        "anchor": None,
        "anchor_index": None,
        "cached": False,
    }
    keywords = parse_keywords(keywords_raw)
    if keywords_raw.strip() and not keywords:
        ctx["error"] = "请至少输入一个关键词。"
        return ctx
    if not keywords:
        return ctx
    ctx["keywords"] = keywords
    query_keywords, anchor_index, anchor_error = resolve_anchor(
        keywords,
        settings.trends_anchor_keyword,
        settings.trends_anchor_monthly_searches,
    )
    if anchor_error:
        ctx["error"] = anchor_error
        return ctx
    ctx["anchor_index"] = anchor_index
    if anchor_index is not None:
        ctx["anchor"] = {
            "keyword": settings.trends_anchor_keyword,
            "volume": settings.trends_anchor_monthly_searches,
        }
    try:
        data, cached = trends_svc.trends_client.fetch_cached(
            query_keywords, geo, time_range, category, force=refresh
        )
    except TrendsError as exc:
        ctx["error"] = str(exc)
        return ctx
    ctx["result"] = data
    ctx["cached"] = cached
    anchor_avg = None
    if anchor_index is not None:
        anchor_avg = average_index(data["timeline"], anchor_index)
    metrics = []
    for i, kw in enumerate(data["keywords"]):
        metric = growth_metrics(data["timeline"], i, data["resolution"])
        metric["keyword"] = kw
        metric["recent_change_text"] = format_change(metric["recent_change"])
        metric["yoy_text"] = format_change(metric["yoy"])
        metrics.append(metric)
    ctx["metrics"] = metrics
    if anchor_index is not None and anchor_avg and anchor_avg > 0:
        estimates = []
        for i, kw in enumerate(data["keywords"]):
            avg = average_index(data["timeline"], i)
            volume = estimate_volume(
                settings.trends_anchor_monthly_searches, avg, anchor_avg
            )
            estimates.append(
                {
                    "keyword": kw,
                    "avg_index": round(avg, 1),
                    "volume": volume,
                    "volume_text": f"{volume:,}" if volume is not None else "待补",
                    "is_anchor": i == anchor_index,
                }
            )
        ctx["estimates"] = estimates
    ctx["chart_svg"] = svg_multi_line_chart(data["timeline"], data["keywords"])
    ctx["chart_colors"] = SERIES_COLORS[: len(data["keywords"])]
    return ctx


@router.get("/trends")
def trends_page(
    request: Request,
    keywords: str = "",
    geo: str = "",
    time: str = "today 12-m",
    category: str = "0",
    refresh: str = "",
    user: User = Depends(get_current_user),
):
    # Force-refresh burns the shared Trends quota: manager/admin only.
    if refresh == "1" and not user.is_manager_or_admin:
        raise HTTPException(status_code=403, detail="manager required")
    geo, time, category = _validate(geo, time, category)
    loaded = _load(keywords, geo, time, category, refresh=refresh == "1")
    qs = urlencode(
        {
            "keywords": keywords,
            "geo": geo,
            "time": time,
            "category": category,
        }
    )
    return templates.TemplateResponse(
        request,
        "trends/page.html",
        page_ctx(
            request,
            "trends",
            keywords_raw=keywords,
            keywords=loaded["keywords"],
            geo=geo,
            time=time,
            category=category,
            geo_options=GEO_OPTIONS,
            time_options=TIME_OPTIONS,
            cat_options=CATEGORY_OPTIONS,
            error=loaded["error"],
            result=loaded["result"],
            cached=loaded["cached"],
            metrics=loaded["metrics"],
            estimates=loaded["estimates"],
            anchor=loaded["anchor"],
            anchor_index=loaded["anchor_index"],
            chart_svg=loaded["chart_svg"],
            chart_colors=loaded["chart_colors"],
            anchor_configured=bool(
                settings.trends_anchor_keyword
                and settings.trends_anchor_monthly_searches > 0
            ),
            anchor_keyword=settings.trends_anchor_keyword,
            anchor_volume=settings.trends_anchor_monthly_searches,
            export_qs=qs,
        ),
    )


@router.get("/trends/export")
def trends_export(
    keywords: str = "",
    geo: str = "",
    time: str = "today 12-m",
    category: str = "0",
):
    """CSV download of the current query (time series + related
    queries + regions). Hits the same 6h cache as the page, so the
    export link only ever re-fetches when the page did not just do so.
    A failed fetch answers 502 with the Chinese message as plain text
    instead of a broken download."""
    geo, time, category = _validate(geo, time, category)
    loaded = _load(keywords, geo, time, category)
    if loaded["error"] or not loaded["result"]:
        return PlainTextResponse(
            loaded["error"] or "请先输入关键词并查询。", status_code=502
        )
    return Response(
        content=build_csv(loaded["result"]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="trends-export.csv"'},
    )


@router.get("/trends/test")
def trends_test(_manager: User = Depends(get_manager_or_admin)):
    """Connection test: one explore call. Never raises; the JSON
    always carries {ok, status, message}."""
    return JSONResponse(trends_svc.trends_client.test_connection())
