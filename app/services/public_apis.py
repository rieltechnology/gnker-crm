"""Keyless public APIs screened from public-apis/public-apis (2026-12-26).

Only official/keyless sources are wired here; nothing scrapes a site
whose terms ban automation, and no customer data is sent out beyond
the lookup value itself (currency pair, country code, VAT number).

- Frankfurter (ECB reference rates): daily FX, no key. Indicative
  only -- never a quote price; the price table stays owner-filled.
- Nager.Date: public holidays per country, no key. Used to avoid
  follow-ups landing on a customer's public holiday.
- EU VIES (European Commission): VAT validation, no key, EU-27 + XI.
  Returns validity and, where the member state shares it, the
  registered name/address -- a cheap buyer-legitimacy check.

Responses are cached in-process (FX/holidays change daily at most);
failures return None/empty instead of raising into page renders.
"""

import time

import httpx

FRANKFURTER_BASE = "https://api.frankfurter.dev/v1"
NAGER_BASE = "https://date.nager.at/api/v3"
VIES_BASE = "https://ec.europa.eu/taxation_customs/vies/rest-api"

_cache: dict = {}
_TTL = 6 * 3600


def _cached(key, loader):
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit[0] < _TTL:
        return hit[1]
    value = loader()
    if value is not None:
        _cache[key] = (now, value)
    return value


def fx_rate(base: str, quote: str, get=httpx.get) -> dict | None:
    """ECB daily rate base->quote: {base, quote, rate, date} or None."""
    base, quote = base.upper().strip(), quote.upper().strip()
    if len(base) != 3 or len(quote) != 3 or base == quote:
        return {"base": base, "quote": quote, "rate": 1.0, "date": None} \
            if base == quote and len(base) == 3 else None

    def load():
        try:
            resp = get(f"{FRANKFURTER_BASE}/latest",
                       params={"base": base}, timeout=10)
            resp.raise_for_status()
            data = resp.json()
            rate = (data.get("rates") or {}).get(quote)
            if rate is None:
                return None
            return {"base": base, "quote": quote, "rate": float(rate),
                    "date": data.get("date")}
        except Exception:
            return None

    return _cached(("fx", base, quote), load)


def convert(amount: float, base: str, quote: str, get=httpx.get) -> dict | None:
    info = fx_rate(base, quote, get=get)
    if not info:
        return None
    return {**info, "amount": amount,
            "converted": round(amount * info["rate"], 2)}


def public_holidays(country: str, year: int, get=httpx.get) -> list[dict]:
    """[{date, local_name, name}] for an ISO-2 country; [] on failure."""
    country = country.upper().strip()
    if len(country) != 2:
        return []

    def load():
        try:
            resp = get(f"{NAGER_BASE}/PublicHolidays/{year}/{country}",
                       timeout=10)
            resp.raise_for_status()
            return [{"date": h.get("date"),
                     "local_name": h.get("localName"),
                     "name": h.get("name")}
                    for h in resp.json() if h.get("date")]
        except Exception:
            return None

    return _cached(("hol", country, year), load) or []


def is_public_holiday(country: str, day, get=httpx.get) -> bool:
    iso = day.isoformat() if hasattr(day, "isoformat") else str(day)
    return any(h["date"] == iso
               for h in public_holidays(country, int(iso[:4]), get=get))


def validate_vat(country: str, vat_number: str, get=httpx.get) -> dict | None:
    """EU VIES check: {valid, name, address, request_date} or None.

    GB is not in VIES post-Brexit (XI = Northern Ireland). A None
    result means the service/member state was unreachable -- never
    treat it as invalid.
    """
    country = country.upper().strip()
    number = "".join(vat_number.split()).upper()
    if number.startswith(country):
        number = number[len(country):]
    if len(country) != 2 or not number:
        return None
    try:
        resp = get(f"{VIES_BASE}/ms/{country}/vat/{number}", timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        return None
    if data.get("userError") not in (None, "VALID", "INVALID"):
        return None
    return {"valid": bool(data.get("isValid")),
            "name": (data.get("name") or "").strip() or None,
            "address": (data.get("address") or "").strip() or None,
            "request_date": data.get("requestDate")}
