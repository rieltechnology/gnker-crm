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
    company_address: str = _get("COMPANY_ADDRESS", "")
    # Shenzhen office address. Kept configured (used by the website
    # footer / contact page); no longer rendered in the quote PDF
    # letterhead — quotations show only the Hong Kong registered
    # address (user decision 2026-11-29).
    company_shenzhen_address: str = _get("COMPANY_SHENZHEN_ADDRESS", "")

    # Electronic company seal (chop) for the quote PDF signature block.
    # Path to the seal image file; when empty the bundled
    # app/static/img/company-seal.png.b64 is used. Accepts a .b64 file
    # (base64 text) or a raw PNG. When the file is missing the PDF
    # renders a clean signature line with no placeholder box.
    company_seal_path: str = _get("COMPANY_SEAL_PATH", "")

    # Bank details for the quote PDF (template A only). All empty by
    # default: the block is hidden entirely until these are configured
    # in the deployment environment. Never put real values here.
    bank_name: str = _get("BANK_NAME", "")
    bank_beneficiary: str = _get("BANK_BENEFICIARY", "")
    bank_account: str = _get("BANK_ACCOUNT", "")
    bank_swift: str = _get("BANK_SWIFT", "")
    bank_currency: str = _get("BANK_CURRENCY", "")
    bank_address: str = _get("BANK_ADDRESS", "")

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

    # Mail credential encryption. When empty, the key is derived from
    # SECRET_KEY — see app/services/crypto.py. Changing this key (or
    # SECRET_KEY) makes stored mail credentials unreadable.
    mail_encryption_key: str = _get("MAIL_ENCRYPTION_KEY", "")

    # Gmail OAuth (phase 3). The redirect URI must be registered in the
    # Google Cloud Console OAuth client; see README.
    google_client_id: str = _get("GOOGLE_CLIENT_ID", "")
    google_client_secret: str = _get("GOOGLE_CLIENT_SECRET", "")
    google_redirect_uri: str = _get(
        "GOOGLE_REDIRECT_URI", "https://crm-preview.gnker.com/auth/google/callback"
    )

    # Sync worker interval in minutes (worker service only).
    sync_interval_minutes: int = int(_get("SYNC_INTERVAL_MINUTES", "5") or "5")

    # Product catalogue sync (worker service only): the public site's
    # product listing pages are the source of truth; see
    # app/services/product_sync.py. No auth — the WP REST API pages
    # endpoint is public.
    product_sync_url: str = _get(
        "PRODUCT_SYNC_URL", "https://www.gnker.com/wp-json/wp/v2/pages"
    )
    product_sync_interval_minutes: int = int(
        _get("PRODUCT_SYNC_INTERVAL_MINUTES", "60") or "60"
    )

    # Rehosted product images (phase 5): the worker downloads collected
    # images into UPLOADS_DIR and serves them at
    # UPLOADS_BASE_URL + /uploads/<relative path>. The DB only stores
    # relative paths, so the domain can change without rewriting rows.
    uploads_dir: str = _get("UPLOADS_DIR", "/app/uploads")
    uploads_base_url: str = _get("UPLOADS_BASE_URL", "")
    uploads_cap_gb: float = float(_get("UPLOADS_CAP_GB", "20") or "20")

    # WhatsApp Business Platform (Cloud API). App-level credentials
    # live in the deployment .env; per-number credentials (Phone Number
    # ID / WABA ID / System User token) are stored encrypted in the
    # database — see app/services/whatsapp_api.py. The API version is
    # configurable because Meta retires versions on a schedule
    # (v27.0 is current as of 2026-11-29; v26.0 still supported).
    whatsapp_api_version: str = _get("WHATSAPP_API_VERSION", "v27.0")
    whatsapp_graph_base: str = _get(
        "WHATSAPP_GRAPH_BASE", "https://graph.facebook.com"
    )
    whatsapp_verify_token: str = _get("WHATSAPP_VERIFY_TOKEN", "")
    whatsapp_app_secret: str = _get("WHATSAPP_APP_SECRET", "")

    # Agnes AI (free, OpenAI-compatible). The API key reuses the
    # existing Twenty-CRM Agnes key and lives only in the deployment
    # .env — never in the repo. When empty, the AI buttons are disabled
    # with a hint and the /api/ai/* endpoints answer 503.
    agnes_api_key: str = _get("AGNES_API_KEY", "")
    agnes_api_base: str = _get(
        "AGNES_API_BASE", "https://apihub.agnes-ai.com/v1"
    )
    agnes_model: str = _get("AGNES_MODEL", "agnes-3.0-flash")

    # Acquisition (outbound cold-outreach sequences). The dedicated
    # sending mailbox for development mail — a subdomain mailbox,
    # deliberately separate from the main sales@ address so cold mail
    # never burns the main domain's deliverability. Sequences send
    # FROM this address only; replies to it are answered from the main
    # sales@ mailbox by a human (user rule 2026-11-23), never by the
    # sequence. Empty = sequences are disabled (the worker skips them).
    acquisition_from_email: str = _get(
        "ACQUISITION_FROM_EMAIL", "sales@mail.gnker.com"
    )

    # Demo seed is off by default; see seed_demo.py.
    seed_demo: bool = _get("SEED_DEMO", "false").lower() in ("1", "true", "yes")


settings = Settings()
