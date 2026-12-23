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
    company_name: str = _get("COMPANY_NAME", "RIEL TECHNOLOGY CO., LIMITED")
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

    # Visitor stats (GA4 + Search Console + nginx log), see
    # app/services/ga4.py, app/services/gsc.py and
    # app/services/logstats.py. The GA4 and Search Console OAuth flows
    # reuse the same Google client as Gmail (GOOGLE_CLIENT_ID /
    # GOOGLE_CLIENT_SECRET above) but need their own redirect URIs
    # registered in the same OAuth client, plus the Analytics Data API
    # and Search Console API enabled. The authorizing Google account
    # must own the GA4 property and the Search Console property:
    # rieltechnology@gmail.com (the business account); authorizing
    # with any other account is rejected on the callback.
    # GA4_PROPERTY_ID is the NUMERIC property ID (Admin -> Property
    # Settings), NOT the G- measurement ID on the website.
    ga4_property_id: str = _get("GA4_PROPERTY_ID", "")
    ga4_redirect_uri: str = _get(
        "GA4_REDIRECT_URI", "https://crm-preview.gnker.com/auth/google/ga4/callback"
    )
    gsc_site_url: str = _get("GSC_SITE_URL", "https://www.gnker.com/")
    gsc_redirect_uri: str = _get(
        "GSC_REDIRECT_URI", "https://crm-preview.gnker.com/auth/google/gsc/callback"
    )
    google_analytics_email: str = _get(
        "GOOGLE_ANALYTICS_EMAIL", "rieltechnology@gmail.com"
    )
    # Dedicated nginx access log for gnker.com (combined format +
    # trailing " country=XX" from Cloudflare, same shape as the
    # WagNest panel's wagnestco-access.log). The app container needs
    # the host's /var/log/nginx mounted read-only to read it; when
    # the file is absent the visitors page shows the log section as
    # "not connected" instead of failing.
    visitor_log_path: str = _get(
        "VISITOR_LOG_PATH", "/var/log/nginx/gnker-access.log"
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

    # DeepSeek (paid, OpenAI-compatible) — optional engine for
    # candidate deep research only. Agnes stays the built-in default
    # (free). The key lives only in the deployment .env — never in
    # the repo. When empty, DeepSeek is unconfigured and screening
    # falls back to Agnes automatically.
    deepseek_api_key: str = _get("DEEPSEEK_API_KEY", "")
    deepseek_api_base: str = _get(
        "DEEPSEEK_API_BASE", "https://api.deepseek.com/v1"
    )
    deepseek_model: str = _get("DEEPSEEK_MODEL", "deepseek-chat")

    # Hunter (hunter.io, free 50 credits/month, no card) — email
    # finding + verification for the customs enrichment pipeline.
    # The key lives in the workbench settings (hunter_api_key,
    # DB-first) with this env var as fallback. Empty = enrichment
    # runs without Hunter (site crawl + pattern guesses, marked
    # unverified).
    hunter_api_key: str = _get("HUNTER_API_KEY", "")

    # Bright Data (brightdata.com, free 5,000 records/month, no
    # card) — read-only LinkedIn profile lookup for the customs
    # enrichment pipeline: checks a public /in/ profile is still
    # the same person at the same company in the same role. The
    # token lives in the workbench settings (brightdata_api_key,
    # DB-first) with this env var as fallback. Empty = enrichment
    # keeps recording LinkedIn links only, no verified profile.
    brightdata_api_key: str = _get("BRIGHTDATA_API_KEY", "")

    # Custom AI (generic OpenAI-compatible entry) — a third
    # screening engine the admin configures on
    # /settings/search-keys (key + base URL + model, DB-first with
    # these env vars as fallback). Defaults point at OpenAI
    # (api.openai.com, gpt-4o-mini); the base URL and model can be
    # pointed at any OpenAI-compatible provider instead. Empty key
    # = the engine is unconfigured and screening falls back to
    # Agnes automatically, like DeepSeek.
    custom_ai_api_key: str = _get("CUSTOM_AI_API_KEY", "")
    custom_ai_base_url: str = _get("CUSTOM_AI_BASE_URL", "")
    custom_ai_model: str = _get("CUSTOM_AI_MODEL", "")

    # Custom AI slots 2-5 — four more generic OpenAI-compatible
    # entries, same shape as slot 1 (key + base URL + model,
    # DB-first with these env vars as fallback). Together with slot
    # 1 they form the AI chain's free legs (slot 1 -> 2 -> 3 -> 4
    # -> 5 -> Agnes -> DeepSeek); a slot with an empty key is
    # skipped. No provider names are hardcoded anywhere — each
    # slot just points at whatever compatible endpoint the admin
    # fills in (e.g. slot 1 Gemini, slot 2 Groq).
    custom_ai_2_api_key: str = _get("CUSTOM_AI_2_API_KEY", "")
    custom_ai_2_base_url: str = _get("CUSTOM_AI_2_BASE_URL", "")
    custom_ai_2_model: str = _get("CUSTOM_AI_2_MODEL", "")
    custom_ai_3_api_key: str = _get("CUSTOM_AI_3_API_KEY", "")
    custom_ai_3_base_url: str = _get("CUSTOM_AI_3_BASE_URL", "")
    custom_ai_3_model: str = _get("CUSTOM_AI_3_MODEL", "")
    custom_ai_4_api_key: str = _get("CUSTOM_AI_4_API_KEY", "")
    custom_ai_4_base_url: str = _get("CUSTOM_AI_4_BASE_URL", "")
    custom_ai_4_model: str = _get("CUSTOM_AI_4_MODEL", "")
    custom_ai_5_api_key: str = _get("CUSTOM_AI_5_API_KEY", "")
    custom_ai_5_base_url: str = _get("CUSTOM_AI_5_BASE_URL", "")
    custom_ai_5_model: str = _get("CUSTOM_AI_5_MODEL", "")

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

    # Candidate mining (phase 2, free route): the worker runs a
    # scheduled web search for new distributor/retailer candidates.
    # Free providers only — Serper by default (2500 free queries,
    # no card required), Tavily next (1000 free credits/month, no
    # card required), Brave Search API when BRAVE_API_KEY is set
    # ($5/1000 requests, $5 monthly credit, card required since the
    # old free tier was retired in 2026), Google Programmable Search
    # kept only as a fallback branch (DEAD: new projects get 403
    # PERMISSION_DENIED on the Custom Search JSON API, which is
    # discontinued 2027-01-01, and new engines cannot search the
    # entire web since 2026-01-20), DuckDuckGo HTML as last resort
    # (currently unusable: HTTP 202 to plain requests, 403 to the
    # headless browser). Candidates always land in a review queue;
    # nothing is auto-imported and no mail is ever sent from mining.
    # The search itself is the fragile part (search engines
    # rate-limit bots); a failed run only logs and is retried the
    # next day.
    serper_api_key: str = _get("SERPER_API_KEY", "")
    # Tavily (tavily.com, POST https://api.tavily.com/search with a
    # Bearer key, 1000 free credits/month, no card required). Second
    # in the chain after Serper: it is selected while Serper has no
    # key, and Serper takes over automatically once its key is set.
    tavily_api_key: str = _get("TAVILY_API_KEY", "")
    brave_api_key: str = _get("BRAVE_API_KEY", "")
    # Google Programmable Search (Custom Search JSON API) — DEAD,
    # kept only as a fallback branch: new projects get 403
    # PERMISSION_DENIED ("This project does not have the access to
    # Custom Search JSON API"), the API is discontinued 2027-01-01,
    # and new engines cannot search the entire web (retired
    # 2026-01-20, max 50 designated domains). Do not select it for
    # production use; the keys live only in the deployment .env —
    # never in the repo. Either one missing falls back to
    # DuckDuckGo.
    google_search_api_key: str = _get("GOOGLE_SEARCH_API_KEY", "")
    google_search_cx: str = _get("GOOGLE_SEARCH_CX", "")
    candidate_mining_enabled: bool = _get(
        "CANDIDATE_MINING_ENABLED", "true"
    ).lower() in ("1", "true", "yes")
    candidate_mining_interval_hours: int = int(
        _get("CANDIDATE_MINING_INTERVAL_HOURS", "24") or "24"
    )
    candidate_mining_queries_per_run: int = int(
        _get("CANDIDATE_MINING_QUERIES_PER_RUN", "6") or "6"
    )

    # Agnes deep research for mined candidates (phase 2): after the
    # daily search finds new candidates, the worker crawls each
    # candidate's site (homepage + up to 4 same-domain pages) and
    # asks Agnes once for a structured verdict (fit, score, products,
    # B2B signals, evidence, risks). The verdict is a proposal for
    # the human reviewer, never an auto-import. Deep research is
    # heavy (up to 5 page fetches + one Agnes call per candidate),
    # so the per-run cap is 5, not 6. Set
    # CANDIDATE_AI_SCREENING_ENABLED=false to keep keyword scores
    # only. Screening is also skipped when AGNES_API_KEY is absent.
    candidate_ai_screening_enabled: bool = _get(
        "CANDIDATE_AI_SCREENING_ENABLED", "true"
    ).lower() in ("1", "true", "yes")
    candidate_ai_max_per_run: int = int(
        _get("CANDIDATE_AI_MAX_PER_RUN", "5") or "5"
    )
    # Customs enrichment per-run cap (default 5, same as the AI
    # screening cap): how many high-fit candidates one enrichment
    # batch may process. Enrichment is human-triggered only — this
    # cap bounds the batch helper, not a schedule.
    candidate_enrichment_max_per_run: int = int(
        _get("CANDIDATE_ENRICHMENT_MAX_PER_RUN", "5") or "5"
    )
    # Default engine for candidate deep research: "auto" (the AI
    # chain — custom slots 1-5, then Agnes, then DeepSeek when its
    # key is set), "agnes" (free, built-in), "deepseek" (paid, for
    # precision tests) or "custom" (slot 1 only). A per-call engine
    # (e.g. the review page's rescreen buttons) overrides this. An
    # unknown value falls back to "auto".
    candidate_ai_engine: str = _get("CANDIDATE_AI_ENGINE", "auto")

    # Headless browser for candidate deep research (Playwright +
    # Chromium). False skips the browser entirely — static fetch only.
    candidate_browser_enabled: bool = _get(
        "CANDIDATE_BROWSER_ENABLED", "true"
    ).lower() in ("1", "true", "yes")

    # Demo seed is off by default; see seed_demo.py.
    seed_demo: bool = _get("SEED_DEMO", "false").lower() in ("1", "true", "yes")

    # Google Trends panel (see app/services/trends.py): the anchor
    # keyword + its known monthly searches (e.g. from Keyword Planner)
    # used to estimate other keywords' search volume. Empty = the
    # panel shows only the 0–100 index, no estimates.
    trends_anchor_keyword: str = _get("TRENDS_ANCHOR_KEYWORD", "")
    trends_anchor_monthly_searches: int = int(
        _get("TRENDS_ANCHOR_MONTHLY_SEARCHES", "0") or "0"
    )


settings = Settings()
