"""WhatsApp template-message pricing (Meta rate card, USD).

Per DELIVERED message, priced by template category + recipient
number's country calling code. Table transcribed from Meta's
2026-10-01 USD rate card (three independent transcriptions cross-
checked 2026-12-21; see workspace pricing note). Meta adjusts the
card quarterly (1/1, 4/1, 7/1, 10/1) — re-verify against the Meta
backend before any real send and update RATE_CARD_DATE + prices.

Authentication templates are priced at the utility rate here (the
UI labels this). US numbers: Meta does not currently deliver
marketing templates to US numbers, and +1 cannot be split into
US/Canada by calling code alone, so every +1 marketing recipient
is auto-skipped with a reason instead of being charged an estimate
for a message that will not arrive.
"""

RATE_CARD_DATE = "2026-10-01"

# bucket key -> (label, marketing unit USD, utility unit USD)
BUCKETS = {
    "DE": ("德国", 0.1365, 0.0550),
    "NL": ("荷兰", 0.1597, 0.0500),
    "FR": ("法国", 0.0859, 0.0300),
    "IT": ("意大利", 0.0795, 0.0300),
    "GB": ("英国", 0.0635, 0.0220),
    "WEST_EU": ("西欧其他", 0.0592, 0.0171),
    "CEE": ("中东欧其他", 0.0860, 0.0212),
    "NORTH_AMERICA": ("北美（美/加）", 0.0250, 0.0034),
    "IN": ("印度", 0.0118, 0.0014),
    "AE": ("阿联酋", 0.0576, 0.0157),
    "SA": ("沙特", 0.0576, 0.0107),
    "APAC": ("亚太其他", 0.0842, 0.0113),
    "OTHER": ("Other（未单列国家）", 0.0604, 0.0077),
}

# Calling code -> bucket. Longest prefix wins, so 971 (AE) beats
# any shorter match and 353 (IE) is not swallowed by a 35x rule.
CALLING_CODE_BUCKETS = {
    "49": "DE",
    "31": "NL",
    "33": "FR",
    "39": "IT",
    "44": "GB",
    # West Europe other: AT BE DK FI IE NO PT SE CH
    "43": "WEST_EU", "32": "WEST_EU", "45": "WEST_EU", "358": "WEST_EU",
    "353": "WEST_EU", "47": "WEST_EU", "351": "WEST_EU", "46": "WEST_EU",
    "41": "WEST_EU",
    # Central/East Europe other
    "48": "CEE", "420": "CEE", "421": "CEE", "36": "CEE", "40": "CEE",
    "359": "CEE", "385": "CEE", "386": "CEE", "372": "CEE", "371": "CEE",
    "370": "CEE", "30": "CEE", "357": "CEE", "356": "CEE", "355": "CEE",
    "381": "CEE", "387": "CEE", "389": "CEE", "382": "CEE", "373": "CEE",
    "380": "CEE", "375": "CEE",
    "1": "NORTH_AMERICA",
    "91": "IN",
    "971": "AE",
    "966": "SA",
    # APAC other: AU JP PH TH VN MY SG ID KR NZ HK MO TW CN MM KH LA
    # BD LK NP PK UZ
    "61": "APAC", "81": "APAC", "63": "APAC", "66": "APAC", "84": "APAC",
    "60": "APAC", "65": "APAC", "62": "APAC", "82": "APAC", "64": "APAC",
    "852": "APAC", "853": "APAC", "886": "APAC", "86": "APAC",
    "95": "APAC", "855": "APAC", "856": "APAC", "880": "APAC",
    "94": "APAC", "977": "APAC", "92": "APAC", "998": "APAC",
}

US_MARKETING_SKIP_REASON = (
    "Meta 目前不向美国号码投递 marketing 模板（+1 无法区分美/加，整段跳过）"
)


def normalize_category(category: str | None) -> str:
    """Template category -> pricing category. Authentication (and
    anything unrecognised) prices as utility."""
    return "marketing" if (category or "").strip().upper() == "MARKETING" else "utility"


def market_for(wa_id: str) -> tuple[str, str, str]:
    """(bucket key, bucket label, matched calling code) for a wa_id.

    Unknown calling codes land in OTHER with an empty code."""
    digits = "".join(ch for ch in (wa_id or "") if ch.isdigit())
    for length in (3, 2, 1):
        code = digits[:length]
        bucket = CALLING_CODE_BUCKETS.get(code)
        if bucket:
            return bucket, BUCKETS[bucket][0], code
    return "OTHER", BUCKETS["OTHER"][0], ""


def price_recipient(wa_id: str, category: str | None) -> dict:
    """Price one recipient.

    Returns {bucket, market_label, country_code, unit_price_usd,
    skip_reason}. unit_price_usd is 0 and skip_reason non-empty for
    recipients that must not be sent (US/+1 marketing)."""
    bucket, label, code = market_for(wa_id)
    pricing_category = normalize_category(category)
    if bucket == "NORTH_AMERICA" and pricing_category == "marketing":
        return {
            "bucket": bucket,
            "market_label": label,
            "country_code": code,
            "unit_price_usd": 0.0,
            "skip_reason": US_MARKETING_SKIP_REASON,
        }
    _label, marketing_price, utility_price = BUCKETS[bucket]
    unit = marketing_price if pricing_category == "marketing" else utility_price
    return {
        "bucket": bucket,
        "market_label": label,
        "country_code": code,
        "unit_price_usd": round(unit, 4),
        "skip_reason": "",
    }
