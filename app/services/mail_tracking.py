"""Mail open tracking — 1x1 pixel in outgoing HTML mail.

Each tracked outgoing message carries an unguessable token; the
recipient's mail client loading the pixel hits
GET /track/open/{token}.gif and we record the open on the message row.

Honesty note: Apple Mail Privacy Protection and Gmail's image proxy
prefetch images, so an "open" may be the client's automatic prefetch,
not the person reading. The UI labels it 打开记录（含客户端自动预取
可能） and never claims the customer personally read the mail.

Only a SHA-256 hash of the opener's IP is stored, never the raw IP.
"""

import hashlib
import html
import secrets
from datetime import datetime

from sqlalchemy.orm import Session

from app.config import settings
from app.models import Message
from app.services.app_settings import get_setting, set_setting

SETTING_KEY = "mail_open_tracking"

# 1x1 transparent GIF (43 bytes), generated in code — no binary file
# in the repo (snapshot push is UTF-8 only).
PIXEL_GIF = bytes.fromhex(
    "47494638396101000100800000000000ffffff"
    "21f90401000000002c00000000010001000002024401003b"
)


def tracking_enabled(db: Session) -> bool:
    """Default ON (owner-approved); only an explicit "0" turns it off."""
    return get_setting(db, SETTING_KEY).strip() != "0"


def set_tracking_enabled(db: Session, enabled: bool) -> None:
    set_setting(db, SETTING_KEY, "1" if enabled else "0")


def public_base_url() -> str:
    """Public base for the pixel URL. UPLOADS_BASE_URL is the server's
    public base (already used for hosted links); empty = cannot track."""
    return (settings.uploads_base_url or "").rstrip("/")


def new_token() -> str:
    return secrets.token_urlsafe(32)


def pixel_url(token: str) -> str:
    return f"{public_base_url()}/track/open/{token}.gif"


def pixel_img_html(token: str) -> str:
    return (
        f'<img src="{html.escape(pixel_url(token), quote=True)}" '
        'width="1" height="1" alt="" '
        'style="display:none;width:1px;height:1px;border:0">'
    )


def text_to_html(body_text: str) -> str:
    """Minimal HTML alternative for a plain-text body (escaped, line
    breaks preserved). The plain-text part is sent unchanged."""
    escaped = html.escape(body_text.rstrip())
    return "<div>" + escaped.replace("\n", "<br>") + "</div>"


def hash_ip(ip: str) -> str:
    return hashlib.sha256((ip or "").encode("utf-8")).hexdigest()


def record_open(
    db: Session, token: str, user_agent: str, client_ip: str
) -> bool:
    """Record one pixel load. Returns False for an unknown token
    (the endpoint still serves the pixel either way)."""
    if not token:
        return False
    message = (
        db.query(Message).filter(Message.tracking_token == token).first()
    )
    if message is None:
        return False
    now = datetime.utcnow()
    message.open_count = (message.open_count or 0) + 1
    if message.first_opened_at is None:
        message.first_opened_at = now
    message.last_opened_at = now
    message.last_open_ua = (user_agent or "")[:255]
    message.last_open_ip_hash = hash_ip(client_ip)
    db.add(message)
    db.commit()
    return True
