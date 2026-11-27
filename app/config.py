"""Application settings.

Every setting comes from an environment variable. Nothing business-specific
is hard-coded here: company name, brand, mail accounts and all credentials
are configured per deployment. Defaults are neutral, generic values.
"""

import os


def _get(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


class Settings:
    app_name: str = _get("APP_NAME", "gnker-crm")
    secret_key: str = _get("SECRET_KEY", "change-me-in-production")

    database_url: str = _get(
        "DATABASE_URL", "postgresql://user:password@localhost:5432/gnker_crm"
    )

    # Company identity shown in the UI and in outgoing mail signatures.
    company_name: str = _get("COMPANY_NAME", "My Company")
    company_email: str = _get("COMPANY_EMAIL", "sales@example.com")
    company_phone: str = _get("COMPANY_PHONE", "")
    company_website: str = _get("COMPANY_WEBSITE", "")

    # Mail (placeholders until mail sync is configured in phase 3).
    mail_default_from: str = _get("MAIL_DEFAULT_FROM", "sales@example.com")
    mail_smtp_host: str = _get("MAIL_SMTP_HOST", "")
    mail_smtp_port: int = int(_get("MAIL_SMTP_PORT", "465") or "465")
    mail_smtp_user: str = _get("MAIL_SMTP_USER", "")
    mail_smtp_password: str = _get("MAIL_SMTP_PASSWORD", "")
    mail_imap_host: str = _get("MAIL_IMAP_HOST", "")
    mail_imap_port: int = int(_get("MAIL_IMAP_PORT", "993") or "993")
    mail_imap_user: str = _get("MAIL_IMAP_USER", "")
    mail_imap_password: str = _get("MAIL_IMAP_PASSWORD", "")

    # Demo seed is off by default; see seed_demo.py.
    seed_demo: bool = _get("SEED_DEMO", "false").lower() in ("1", "true", "yes")


settings = Settings()
