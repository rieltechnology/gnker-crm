"""Pricing calculator — platform fees, suggested price, net profit.

Fee data lives in the `fee_rates` table (editable in Settings → 费率设置，
seeded from app/data/fee_rates_seed.json with version + effective date +
source). Nothing here hard-codes a rate.

Two directions:
- forward: cost + target margin -> suggested selling price (solved
  iteratively because tiered commission depends on the price itself).
- backward: selling price -> full fee breakdown + net profit + margin.

Honesty rules:
- A null commission (the public rate is a range / category-specific and no
  point value is known) is treated as 0% and reported in `warnings` — never
  silently replaced by a made-up midpoint.
- FX is always user-entered (cost currency -> target currency). When the
  currencies differ and no rate is given, 1.0 is used and warned about.
- Shipping for OZON/Lazada is a user estimate, never a fixed constant.
"""

import json
from pathlib import Path

from sqlalchemy.orm import Session

from app.models import FeeRate

SEED_PATH = Path(__file__).resolve().parent.parent / "data" / "fee_rates_seed.json"


def load_seed_fee_rates() -> list:
    """The canonical 2026 fee-rate seed rows (shared by migration + tests)."""
    return json.loads(SEED_PATH.read_text(encoding="utf-8"))


def _active_rates(db: Session, platform: str) -> list:
    return (
        db.query(FeeRate)
        .filter(FeeRate.platform == platform, FeeRate.is_active.is_(True))
        .order_by(FeeRate.id.asc())
        .all()
    )


def rate_for(db: Session, platform: str, category: str = "") -> FeeRate | None:
    """Best commission row for a platform + category.

    Exact category match wins; otherwise the platform default row
    (category == ""). Rows that only carry a fulfillment fee (fulfillment
    mode set, no commission data) are not commission rows.
    """
    rows = _active_rates(db, platform)
    category = (category or "").strip()
    if category:
        for row in rows:
            if row.category == category and not row.fulfillment_mode:
                return row
    for row in rows:
        if row.category == "" and not row.fulfillment_mode:
            return row
    return None


def fulfillment_fee_for(db: Session, platform: str, mode: str) -> tuple:
    """(fee, warnings) for a fulfillment mode on a platform.

    Returns (0.0, [warning]) when no fee row exists for the mode — the
    caller shows the warning instead of pretending the fee is zero.
    """
    if not (mode or "").strip():
        return 0.0, []
    rows = _active_rates(db, platform)
    for row in rows:
        if row.fulfillment_mode == mode and row.fulfillment_fee is not None:
            return float(row.fulfillment_fee), []
    return 0.0, [f"{platform} 的 {mode} 履约费未在费率表里，按 0 估算，请在费率设置里补上"]


def commission_pct_for(rate: FeeRate | None, price: float) -> tuple:
    """(pct, warnings) for a selling price, honouring price-band tiers."""
    if rate is None:
        return 0.0, ["该平台没有费率行，按 0% 佣金估算，请在费率设置里补上"]
    tiers = rate.tiers
    if tiers:
        for tier in tiers:
            maximum = tier.get("max")
            if maximum is None or price <= float(maximum):
                pct = tier.get("pct")
                if pct is None:
                    return 0.0, [
                        f"{rate.platform} 该价格档的佣金按类目（{rate.category or '未指定类目'}），"
                        "费率表里没有具体值，按 0% 估算，请补上"
                    ]
                return float(pct), []
        return 0.0, ["价格超出费率分档范围，按 0% 估算"]
    if rate.commission_pct is None:
        return 0.0, [
            f"{rate.platform} 的佣金按类目是区间值（见费率表备注），"
            "没有具体值，按 0% 估算，请在费率设置里按实际类目填上"
        ]
    return float(rate.commission_pct), []


def _breakdown(
    db: Session,
    *,
    price: float,
    cost_target: float,
    platform: str,
    category: str,
    fulfillment_mode: str,
    shipping: float,
) -> dict:
    """Fee breakdown for a given selling price (all amounts in the target
    currency)."""
    rate = rate_for(db, platform, category)
    comm_pct, warnings = commission_pct_for(rate, price)
    commission = price * comm_pct / 100.0
    txn_pct = float(rate.transaction_fee_pct) if rate and rate.transaction_fee_pct is not None else 0.0
    txn_fee = price * txn_pct / 100.0
    fulfill_fee, fulfill_warnings = fulfillment_fee_for(db, platform, fulfillment_mode)
    warnings = warnings + fulfill_warnings
    fixed_fee = float(rate.fixed_fee) if rate and rate.fixed_fee is not None else 0.0
    if rate is not None and rate.commission_min is not None:
        commission = max(commission, float(rate.commission_min))
    net = price - cost_target - commission - txn_fee - fulfill_fee - shipping - fixed_fee
    margin_pct = (net / price * 100.0) if price else None
    return {
        "price": round(price, 2),
        "cost": round(cost_target, 2),
        "commission_pct": comm_pct,
        "commission": round(commission, 2),
        "transaction_fee_pct": txn_pct,
        "transaction_fee": round(txn_fee, 2),
        "fulfillment_fee": round(fulfill_fee, 2),
        "shipping": round(shipping, 2),
        "fixed_fee": round(fixed_fee, 2),
        "net_profit": round(net, 2),
        "margin_pct": round(margin_pct, 2) if margin_pct is not None else None,
        "warnings": warnings,
    }


def calc_backward(
    db: Session,
    *,
    price: float,
    cost: float,
    fx_rate: float | None,
    cost_currency: str,
    target_currency: str,
    platform: str,
    category: str = "",
    fulfillment_mode: str = "",
    shipping: float = 0.0,
) -> dict:
    """Given a selling price, return the full breakdown + warnings."""
    warnings = []
    fx = fx_rate
    if fx is None:
        if (cost_currency or "").upper() != (target_currency or "").upper():
            fx = 1.0
            warnings.append(
                f"成本币种 {cost_currency} 与售价币种 {target_currency} 不同，"
                "但未填汇率，按 1.0 估算，请填入实际汇率"
            )
        else:
            fx = 1.0
    cost_target = float(cost) * float(fx)
    result = _breakdown(
        db,
        price=float(price),
        cost_target=cost_target,
        platform=platform,
        category=category,
        fulfillment_mode=fulfillment_mode,
        shipping=float(shipping or 0.0),
    )
    result["warnings"] = warnings + result["warnings"]
    result["fx_rate"] = float(fx)
    result["currency"] = target_currency
    return result


def calc_forward(
    db: Session,
    *,
    cost: float,
    fx_rate: float | None,
    cost_currency: str,
    target_currency: str,
    platform: str,
    category: str = "",
    fulfillment_mode: str = "",
    shipping: float = 0.0,
    target_margin_pct: float = 30.0,
) -> dict:
    """Given a cost and a target margin, solve for the suggested price.

    Iterates because tiered commission depends on the price itself.
    Raises ValueError when the margin is unreachable (fees + margin >= 100%).
    """
    warnings = []
    fx = fx_rate
    if fx is None:
        if (cost_currency or "").upper() != (target_currency or "").upper():
            fx = 1.0
            warnings.append(
                f"成本币种 {cost_currency} 与售价币种 {target_currency} 不同，"
                "但未填汇率，按 1.0 估算，请填入实际汇率"
            )
        else:
            fx = 1.0
    cost_target = float(cost) * float(fx)
    price = max(cost_target * 1.5, cost_target + 10.0)
    result = None
    for _ in range(6):
        result = _breakdown(
            db,
            price=price,
            cost_target=cost_target,
            platform=platform,
            category=category,
            fulfillment_mode=fulfillment_mode,
            shipping=float(shipping or 0.0),
        )
        total_pct = (
            result["commission_pct"]
            + result["transaction_fee_pct"]
            + float(target_margin_pct)
        )
        if total_pct >= 100.0:
            raise ValueError(
                f"目标利润率 {target_margin_pct}% 加上平台费用 "
                f"（佣金 {result['commission_pct']}% + 交易费 "
                f"{result['transaction_fee_pct']}%）已 ≥100%，定不出价"
            )
        denom = 1.0 - total_pct / 100.0
        fixed = result["fixed_fee"] + result["fulfillment_fee"] + float(shipping or 0.0)
        new_price = (cost_target + fixed) / denom
        if abs(new_price - price) < 0.01:
            price = new_price
            break
        price = new_price
    result = _breakdown(
        db,
        price=price,
        cost_target=cost_target,
        platform=platform,
        category=category,
        fulfillment_mode=fulfillment_mode,
        shipping=float(shipping or 0.0),
    )
    result["warnings"] = warnings + result["warnings"]
    result["fx_rate"] = float(fx)
    result["currency"] = target_currency
    result["target_margin_pct"] = float(target_margin_pct)
    return result
