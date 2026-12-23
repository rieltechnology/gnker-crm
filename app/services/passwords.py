"""Password hashing with bcrypt (used directly, not via passlib).

passlib is incompatible with bcrypt >= 4.1, so the app calls bcrypt
itself. Hashes are stored as ascii strings.

bcrypt only uses the first 72 *bytes* of a password and bcrypt>=4.1
raises on longer input. ``hash_password`` turns that into a friendly
ValueError the routers can show; ``verify_password`` simply fails.
"""

import bcrypt

MAX_PASSWORD_BYTES = 72
TOO_LONG_MESSAGE = "密码太长：最多 72 字节（英文 72 个字符，中文约 24 个字），请缩短后重试"


def password_too_long(password: str) -> bool:
    return len((password or "").encode("utf-8")) > MAX_PASSWORD_BYTES


def hash_password(password: str) -> str:
    if password_too_long(password):
        raise ValueError(TOO_LONG_MESSAGE)
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    if password_too_long(password):
        return False
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("ascii"))
    except (ValueError, TypeError):
        return False
