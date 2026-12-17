"""Service-account auth for GA4/GSC: JWT signing, token cache,
and the sync modules preferring it over the expiring OAuth token."""

import base64
import json
import time

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.database import SessionLocal
from app.services import service_account


@pytest.fixture()
def db():
    session = SessionLocal()
    yield session
    session.close()


def _make_keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return key, pem


def _b64d(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def test_sign_jwt_structure_and_signature():
    key, pem = _make_keypair()
    config = {
        "email": "gnker-crm-analytics@demo.iam.gserviceaccount.com",
        "key_id": "abc123",
        "private_key_pem": pem,
    }
    jwt = service_account._sign_jwt(config, [service_account.GA4_SCOPE], now=1000)
    header_b64, claims_b64, sig_b64 = jwt.split(".")
    header = json.loads(_b64d(header_b64))
    claims = json.loads(_b64d(claims_b64))
    assert header == {"alg": "RS256", "typ": "JWT", "kid": "abc123"}
    assert claims["iss"] == config["email"]
    assert claims["scope"] == service_account.GA4_SCOPE
    assert claims["aud"] == service_account.TOKEN_URL
    assert claims["iat"] == 1000 and claims["exp"] == 4600
    # Signature verifies against the public key.
    key.public_key().verify(
        _b64d(sig_b64),
        f"{header_b64}.{claims_b64}".encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_get_config_empty_when_unconfigured(db):
    assert service_account.get_config(db) == {}
    assert service_account.is_configured(db) is False


def test_get_config_round_trip(db):
    from app.services import app_settings
    from app.services.crypto import encrypt_str

    _, pem = _make_keypair()
    app_settings.set_setting(db, "service_account_email", "sa@demo.iam.gserviceaccount.com")
    app_settings.set_setting(db, "service_account_key_id", "kid42")
    app_settings.set_setting(db, "service_account_private_key", encrypt_str(pem))
    config = service_account.get_config(db)
    assert config["email"] == "sa@demo.iam.gserviceaccount.com"
    assert config["key_id"] == "kid42"
    assert config["private_key_pem"] == pem


def test_get_access_token_exchanges_and_caches(db, monkeypatch):
    from app.services import app_settings
    from app.services.crypto import encrypt_str

    _, pem = _make_keypair()
    app_settings.set_setting(db, "service_account_email", "sa@demo.iam.gserviceaccount.com")
    app_settings.set_setting(db, "service_account_key_id", "kid42")
    app_settings.set_setting(db, "service_account_private_key", encrypt_str(pem))
    service_account._cache.clear()

    calls = []

    class FakeResp:
        status_code = 200

        def json(self):
            return {"access_token": "tok-1", "expires_in": 3600}

    def fake_post(url, data=None, timeout=None):
        calls.append((url, data))
        return FakeResp()

    monkeypatch.setattr(service_account.httpx, "post", fake_post)
    token = service_account.get_access_token(db, [service_account.GA4_SCOPE])
    assert token == "tok-1"
    assert calls[0][0] == service_account.TOKEN_URL
    assert calls[0][1]["grant_type"] == service_account.GRANT_TYPE
    assert len(calls[0][1]["assertion"].split(".")) == 3
    # Second call hits the cache, no new exchange.
    assert service_account.get_access_token(db, [service_account.GA4_SCOPE]) == "tok-1"
    assert len(calls) == 1


def test_sync_prefers_service_account(db, monkeypatch):
    from app.services import ga4_sync, gsc_sync

    monkeypatch.setattr(
        service_account, "get_access_token", lambda db_, scopes: "sa-token"
    )
    monkeypatch.setattr(service_account, "is_configured", lambda db_: True)
    assert ga4_sync._access_token(db) == "sa-token"
    assert gsc_sync._access_token(db) == "sa-token"
    assert ga4_sync.is_connected(db) is True
    assert gsc_sync.is_connected(db) is True


def test_sync_falls_back_to_oauth_without_sa(db, monkeypatch):
    from app.services import ga4_sync

    monkeypatch.setattr(service_account, "is_configured", lambda db_: False)
    assert ga4_sync.is_connected(db) is False
    with pytest.raises(Exception, match="refresh token"):
        ga4_sync._access_token(db)
