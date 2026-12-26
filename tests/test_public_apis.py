"""Keyless public APIs: Frankfurter FX, Nager holidays, EU VIES VAT."""

from datetime import date

from app.services import public_apis


class FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("http error")

    def json(self):
        return self._payload


def setup_function():
    public_apis._cache.clear()


def test_fx_rate_and_convert():
    def get(url, params=None, timeout=None):
        assert params == {"base": "USD"}
        return FakeResp({"date": "2026-12-24", "rates": {"EUR": 0.92}})

    info = public_apis.convert(100, "usd", "eur", get=get)
    assert info["rate"] == 0.92 and info["converted"] == 92.0
    assert info["date"] == "2026-12-24"


def test_fx_same_currency_and_failure():
    assert public_apis.fx_rate("USD", "USD")["rate"] == 1.0

    def boom(url, params=None, timeout=None):
        raise RuntimeError("down")

    assert public_apis.fx_rate("USD", "GBP", get=boom) is None
    assert public_apis.fx_rate("US", "EUR", get=boom) is None


def test_holidays_and_is_holiday():
    def get(url, timeout=None):
        assert url.endswith("/PublicHolidays/2026/DE")
        return FakeResp([{"date": "2026-12-25", "localName": "1. Weihnachtstag",
                          "name": "Christmas Day"}])

    assert public_apis.is_public_holiday("de", date(2026, 12, 25), get=get)
    assert not public_apis.is_public_holiday("DE", date(2026, 12, 24), get=get)
    assert public_apis.public_holidays("DEU", 2026, get=get) == []


def test_validate_vat_strips_prefix():
    seen = {}

    def get(url, timeout=None):
        seen["url"] = url
        return FakeResp({"isValid": True, "userError": "VALID",
                         "name": "Example GmbH", "address": "Berlin",
                         "requestDate": "2026-12-26"})

    result = public_apis.validate_vat("DE", "DE 811 569 869", get=get)
    assert seen["url"].endswith("/ms/DE/vat/811569869")
    assert result["valid"] is True and result["name"] == "Example GmbH"


def test_validate_vat_unreachable_is_none_not_invalid():
    def get(url, timeout=None):
        return FakeResp({"isValid": False, "userError": "MS_UNAVAILABLE"})

    assert public_apis.validate_vat("FR", "123", get=get) is None
