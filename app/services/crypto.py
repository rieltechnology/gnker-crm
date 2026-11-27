"""Encryption for stored mail-account credentials (Fernet, AES-128-CBC +
HMAC-SHA256 via the `cryptography` package).

The key comes from MAIL_ENCRYPTION_KEY when set; otherwise it is derived
from SECRET_KEY with SHA-256 so a deployment without a dedicated key still
works. The key itself is never written to the repository or the database.
Changing SECRET_KEY (or MAIL_ENCRYPTION_KEY) makes previously stored
credentials unreadable — treat the key as permanent once mail accounts
are connected.
"""

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

from app.config import settings


def _fernet() -> Fernet:
    raw_key = settings.mail_encryption_key
    if raw_key:
        # Accept a Fernet key as-is, or a plain passphrase (hashed to 32
        # bytes the same way as the SECRET_KEY fallback).
        try:
            return Fernet(raw_key.encode("utf-8"))
        except (ValueError, TypeError):
            digest = hashlib.sha256(raw_key.encode("utf-8")).digest()
            return Fernet(base64.urlsafe_b64encode(digest))
    digest = hashlib.sha256(settings.secret_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_str(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_str(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return ""
