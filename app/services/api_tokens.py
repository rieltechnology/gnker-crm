"""API tokens for the collector browser extension.

A token is a random string shown once at creation. Only its SHA-256 hash
is stored. Verification is a constant-time hash comparison; a revoked or
unknown token is rejected. The raw token is never written to a log or a
database column.
"""

import hashlib
import hmac

from sqlalchemy.orm import Session

from app.models import ApiToken


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def verify_token(db: Session, raw: str | None) -> ApiToken | None:
    """Return the live token row for a raw token, or None.

    Also stamps last_used_at on success (committed by the caller via the
    endpoint's own commit where it matters; here we commit directly so a
    read-only-looking verify still records use).
    """
    if not raw:
        return None
    digest = hash_token(raw)
    token = (
        db.query(ApiToken)
        .filter(ApiToken.token_hash == digest, ApiToken.revoked.is_(False))
        .first()
    )
    if token is None:
        return None
    # A revoked token's user may have been deactivated; treat that as dead.
    if token.user is not None and not token.user.is_active:
        return None
    from datetime import datetime

    token.last_used_at = datetime.utcnow()
    db.commit()
    return token


def token_matches(raw: str, token: ApiToken) -> bool:
    return hmac.compare_digest(hash_token(raw), token.token_hash)
