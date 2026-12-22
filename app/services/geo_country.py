"""Visitor source country for website chat.

Source order (no external API call, no raw IP stored):
1. Cloudflare ``CF-IPCountry`` header (ISO 3166-1 alpha-2; "XX" =
   unknown, "T1" = Tor — both treated as unknown, never guessed).
2. Offline GeoIP database when ``GEOIP_DB_PATH`` points at a
   MaxMind .mmdb file and the ``maxminddb`` package is installed.
   Optional by design: without it the header alone decides.

Unknown stays empty and the UI hides it / shows 暂无.
"""

import os

# ISO code -> (English name, IANA timezone). Covers our B2B markets;
# an unmapped valid code still displays as the code itself.
COUNTRIES = {
    "DE": ("Germany", "Europe/Berlin"), "FR": ("France", "Europe/Paris"),
    "IT": ("Italy", "Europe/Rome"), "ES": ("Spain", "Europe/Madrid"),
    "PT": ("Portugal", "Europe/Lisbon"), "NL": ("Netherlands", "Europe/Amsterdam"),
    "BE": ("Belgium", "Europe/Brussels"), "PL": ("Poland", "Europe/Warsaw"),
    "AT": ("Austria", "Europe/Vienna"), "CH": ("Switzerland", "Europe/Zurich"),
    "CZ": ("Czechia", "Europe/Prague"), "HU": ("Hungary", "Europe/Budapest"),
    "RO": ("Romania", "Europe/Bucharest"), "GR": ("Greece", "Europe/Athens"),
    "SE": ("Sweden", "Europe/Stockholm"), "NO": ("Norway", "Europe/Oslo"),
    "DK": ("Denmark", "Europe/Copenhagen"), "FI": ("Finland", "Europe/Helsinki"),
    "IE": ("Ireland", "Europe/Dublin"), "GB": ("United Kingdom", "Europe/London"),
    "TR": ("Turkey", "Europe/Istanbul"), "RU": ("Russia", "Europe/Moscow"),
    "UA": ("Ukraine", "Europe/Kyiv"), "US": ("United States", "America/New_York"),
    "CA": ("Canada", "America/Toronto"), "MX": ("Mexico", "America/Mexico_City"),
    "BR": ("Brazil", "America/Sao_Paulo"), "AR": ("Argentina", "America/Argentina/Buenos_Aires"),
    "CL": ("Chile", "America/Santiago"), "CO": ("Colombia", "America/Bogota"),
    "PE": ("Peru", "America/Lima"), "AE": ("United Arab Emirates", "Asia/Dubai"),
    "SA": ("Saudi Arabia", "Asia/Riyadh"), "QA": ("Qatar", "Asia/Qatar"),
    "KW": ("Kuwait", "Asia/Kuwait"), "IL": ("Israel", "Asia/Jerusalem"),
    "EG": ("Egypt", "Africa/Cairo"), "ZA": ("South Africa", "Africa/Johannesburg"),
    "NG": ("Nigeria", "Africa/Lagos"), "KE": ("Kenya", "Africa/Nairobi"),
    "MA": ("Morocco", "Africa/Casablanca"), "IN": ("India", "Asia/Kolkata"),
    "PK": ("Pakistan", "Asia/Karachi"), "BD": ("Bangladesh", "Asia/Dhaka"),
    "CN": ("China", "Asia/Shanghai"), "HK": ("Hong Kong", "Asia/Hong_Kong"),
    "TW": ("Taiwan", "Asia/Taipei"), "JP": ("Japan", "Asia/Tokyo"),
    "KR": ("South Korea", "Asia/Seoul"), "SG": ("Singapore", "Asia/Singapore"),
    "MY": ("Malaysia", "Asia/Kuala_Lumpur"), "TH": ("Thailand", "Asia/Bangkok"),
    "VN": ("Vietnam", "Asia/Ho_Chi_Minh"), "ID": ("Indonesia", "Asia/Jakarta"),
    "PH": ("Philippines", "Asia/Manila"), "AU": ("Australia", "Australia/Sydney"),
    "NZ": ("New Zealand", "Pacific/Auckland"),
}

_UNKNOWN = {"", "XX", "T1", "A1", "A2", "O1"}


def normalize_code(raw: str | None) -> str:
    code = (raw or "").strip().upper()
    if code in _UNKNOWN or len(code) != 2 or not code.isalpha():
        return ""
    return code


def country_name(code: str) -> str:
    code = normalize_code(code)
    if not code:
        return ""
    return COUNTRIES.get(code, (code, ""))[0]


def country_timezone(code: str) -> str:
    return COUNTRIES.get(normalize_code(code), ("", ""))[1]


def _geoip_lookup(ip: str) -> str:
    path = os.environ.get("GEOIP_DB_PATH", "").strip()
    if not path or not ip or not os.path.exists(path):
        return ""
    try:
        import maxminddb  # optional dependency
    except Exception:
        return ""
    try:
        with maxminddb.open_database(path) as reader:
            record = reader.get(ip) or {}
        return normalize_code(
            ((record.get("country") or {}).get("iso_code") or "")
        )
    except Exception:
        return ""


def visitor_country(headers, client_ip: str = "") -> tuple[str, str]:
    """(code, name) for a new web-chat session; ("", "") unknown."""
    code = normalize_code(headers.get("cf-ipcountry", ""))
    if not code:
        code = _geoip_lookup(client_ip)
    return code, country_name(code)
