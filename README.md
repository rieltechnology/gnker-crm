# gnker-crm

A standalone, self-hosted CRM for small B2B sales teams — companies, pipeline,
quotes, samples, mail, documents and a workbench dashboard in one app.

It does **not** depend on Twenty or any other CRM. It has its own database, its
own login, its own mail sync and its own reminders. The repository holds **source
code only**: no customer data, no mail content, no database dumps and no
credentials. Everything business-specific (company name, brand, mail accounts)
is configured through environment variables, so anyone can run it for their
own business.

> Origin note: this project was originally started for GNKER's B2B sales
> workflow (presentation remotes and all-in-one PCs). It contains no GNKER
> data and nothing GNKER-specific is hard-coded.

## Features

- **Workbench dashboard** — KPI cards, trend charts, pipeline overview, recent
  activity. Light, minimal, card-based B2B style.
- **Companies & contacts** — companies, people, types, countries, sources.
- **Opportunities** — pipeline stages: 询盘 / 已确认 / 报价已发 / 样品已发 /
  谈判 / 成交 / 丢单. List and kanban board views; drag cards to move stages.
- **Quotes & samples** — quote records with amount, currency, validity,
  Incoterms, MOQ and payment terms; sample tracking with shipping and
  feedback. Quotes near expiry are highlighted. A quote downloads as a
  branded PDF (`/quotes/{id}/pdf`, CJK font in the image); samples link
  out to 17track from their tracking number.
- **Products & quote lines** — a product catalogue (name, SKU, category,
  spec, default price). Quote lines pick products (price auto-filled) or
  are typed by hand; the quote total is the line sum when lines exist.
- **Customer timeline** — each company page shows notes, opportunities,
  quotes, samples and tasks in one chronological feed; add a call /
  meeting / email / note inline.
- **Excel import/export** — companies, opportunities and sourcing lists
  export to .xlsx; companies import from a template with per-row
  validation (duplicates are skipped and reported, never overwritten).
- **Sales reports** — funnel by stage with amounts per currency (never
  converted), win rate, 12-month new-opportunity and won-amount trends,
  expiring-quote reminders. The dashboard has a mini funnel bar.
- **Tasks** — follow-up tasks linked to opportunities or companies, with
  due dates and overdue highlighting.
- **External link platforms** — the backlink / directory registry with
  status （已上线 / 待审核 / 待注册 / 排队中 / 已跳过） and value （高 / 中 / 低 / 无）.
- **Trends panel (趋势面板）** — Google Trends keyword tool at `/trends`:
  interest-over-time chart, related Top/Rising queries, top regions,
  growth metrics and anchor-based estimated search volume (set
  `TRENDS_ANCHOR_KEYWORD` / `TRENDS_ANCHOR_MONTHLY_SEARCHES` in
  `.env`, from Keyword Planner); results cached 6h. Uses Trends'
  unofficial public endpoints (same as pytrends) — no API key.
- **Sourcing (货源采集）** — paste a marketplace link, prefill title/image
  from the page, reverse-image-search to find a supplier on 1688 /
  Pinduoduo / Taobao, pick the best supplier link. Each item also carries
  a purchase cost price (采购成本价， separate from the supplier's listed
  price) with gross margin against the sales price. Later, look a SKU up
  (top-bar quick search or `GET /api/sourcing/by-sku/{sku}`) and get the
  purchase link back.
- **WhatsApp** — contacts with a phone number get a wa.me shortcut
  (numbers without a country code are flagged in the tooltip).
- **Mobile-friendly** — responsive layout: the sidebar becomes a slide-over
  menu, tables scroll horizontally, touch targets are at least 44px.
- **Mail** — connected mail accounts, inbox, sending, signatures, quote
  attachments (see roadmap).
- **Documents** — a central library for documents, quotations and product
  images.
- **Acquisition (海外获客， phase 1 pilot)** — import lead lists (JSON/CSV,
  preview + dedup), create Company + Person + Opportunity （询盘） per lead,
  and run a 3-step English outreach sequence from the dedicated outreach
  mailbox; the worker sends one step per hour and stops a sequence the
  moment its buyer replies. Dashboard at `/acquisition`. **Candidate mining
  (phase 2, free route)** — the worker also runs a daily scheduled web
  search (DuckDuckGo HTML by default, Brave Search API when BRAVE_API_KEY
  is set) for new distributor/retailer candidates; results land in a review
  queue at `/acquisition/candidates` — a human approves (reuses the import
  path) or rejects each one. Nothing is auto-imported and no mail is ever
  sent from mining. Free-route limits: search engines rate-limit bots, so
  a run may be skipped and retried the next day; results are candidates,
  not verified buyers — check the product page and contact email before
  approving. **AI deep research** — every new candidate is then
  deep-researched before review: the worker fetches the homepage plus up
  to 4 more same-domain pages (product/about/contact/distributor links
  first, max 5 pages, ~12000 chars of evidence) and sends the pack once to
  an AI engine for a structured verdict (fit, score, products with
  price/stock, B2B signals, evidence quotes, risks). Static fetch (httpx)
  first; pages whose static text is under 500 chars are re-fetched in a
  headless browser (Playwright + Chromium — ego lite has no Linux build,
  so it cannot run on the server; the effect is the same, a real browser
  rendering). The default engine is Agnes (free, built-in); DeepSeek is an
  optional paid engine for precision tests (key only in the server .env),
  and the review page can re-run a candidate under either engine to
  compare. Limits: the engine only judges fetched page text — it cannot
  verify that a contact email is deliverable, cannot confirm live stock,
  and a site that needs JS still yields little text if the browser render
  fails; approval stays human.
- **Platform export (phase 4)** — batch-generate marketplace upload files
  from sourcing items: Walmart (Excel), Amazon (tab-delimited .txt), Lazada
  (Excel), OZON (Excel). Templates are versioned JSON data files in
  `app/data/platform_templates/` (columns, required flags, max lengths).
  Flow: pick items → pick a target platform → fill in missing required
  fields and per-platform prices → download the file → upload it in the
  platform's Seller Center yourself. The CRM never uploads to a platform.
  **Iron rule: an item collected from a platform can never be exported
  back to the same platform** — the UI never offers it, the server refuses
  it, and every export is logged (source → target, SKU, time).
- **Pricing calculator (phase 4)** — fee rates are editable data
  (`Settings → 费率设置`, seeded with 2026 public rates incl. version /
  effective date / source). From a purchase cost price + target platform +
  category + fulfillment mode + target margin it solves for a suggested
  selling price, or from a selling price it breaks down commission /
  transaction / fulfillment / shipping, net profit and margin. FX is
  entered by hand; OZON/Lazada shipping is a user estimate, never a
  fixed constant.
- **Collector extension (phase 4)** — a lightweight MV3 Chrome extension
  in `extension/` ("GNKER 采集助手"): a "采到 CRM" button on Walmart /
  Amazon / Lazada / OZON / eBay / Shopee / AliExpress product pages posts
  the product to `POST /api/sourcing/collect` (API token from
  `Settings → API 令牌`), and a Chrome side panel shows the CRM sourcing
  list next to the page being browsed (1688 included). Load it unpacked in
  developer mode; it is not published to the Chrome Web Store. The CRM
  also has a "1688 以图搜图" button that opens 1688's similar-image search
  page (the official 1688 plugin does the actual image search there).

## Quick start

```bash
cp .env.example .env        # fill in your own values, never commit .env
docker compose up --build
```

Then open http://localhost:8000 — the dashboard is the home page.

### First setup and login

The app has no default account. On first use, open `/setup` and create the
first administrator (email + password, at least 8 characters). Once any user
exists, `/setup` stops working — new members are added by an admin on the
**用户管理** page (admin only; an admin cannot deactivate their own account).

Every page except `/login`, `/setup` and `/health` requires a signed-in
session. Sessions are HMAC-signed cookies (`SECRET_KEY`, httponly,
samesite=lax, 30 days). Roles are minimal for now: `admin` can manage users,
`member` can use everything else.

> **Set `SECRET_KEY` (and `MAIL_ENCRYPTION_KEY`, below) once and never change
> them after connecting mail accounts** — stored mail credentials are
> encrypted with a key derived from them, and changing the key makes those
> credentials unreadable.

For local development without Docker:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Run the smoke tests:

```bash
pytest -q
```

## Configuration

All configuration comes from environment variables (see `.env.example`):

| Variable | Purpose | Default |
| --- | --- | --- |
| `DATABASE_URL` | PostgreSQL connection string | `postgresql://user:password@localhost:5432/gnker_crm` |
| `SECRET_KEY` | Session / token signing key | `change-me-in-production` |
| `APP_NAME` | Display name in the UI | `gnker-crm` |
| `COMPANY_NAME` | Your company name | `My Company` |
| `COMPANY_EMAIL` | Your public contact email | `sales@example.com` |
| `COMPANY_PHONE` | Your public contact phone | _(empty)_ |
| `COMPANY_WEBSITE` | Your website | _(empty)_ |
| `MAIL_DEFAULT_FROM` | Default sender for outgoing mail | `sales@example.com` |
| `MAIL_ENCRYPTION_KEY` | Fernet key / passphrase for stored mail credentials; when empty, derived from `SECRET_KEY` — set once, never change after connecting mail | _(empty)_ |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | Gmail OAuth client (Google Cloud Console) | _(empty)_ |
| `GOOGLE_REDIRECT_URI` | Gmail OAuth callback URL — add this exact URI to the OAuth client in Google Cloud Console | `https://crm-preview.gnker.com/auth/google/callback` |
| `SYNC_INTERVAL_MINUTES` | Mail sync worker interval | `5` |
| `SEED_DEMO` | Enable the fictional demo seed (`true`/`false`) | `false` |

Never put real credentials in the repository. `.env` is git-ignored.

## Mail

Connect mail accounts from **邮件 → 邮箱设置** in the app (never from the
command line, and never paste a password anywhere else):

- **Gmail**: click **连接 Gmail 账号**, authorize in Google, and the account
  is stored with its access + refresh tokens encrypted in the database.
  Before connecting, add the redirect URI above
  (`GOOGLE_REDIRECT_URI`, default
  `https://crm-preview.gnker.com/auth/google/callback`) to your OAuth client
  in Google Cloud Console (APIs & Services → Credentials → OAuth 2.0 Client
  IDs). Tokens refresh automatically when they expire.
- **IMAP / SMTP** (e.g. Tencent Exmail): fill in the form (hosts, ports,
  SSL, email, password) and use **测试连接** to check it. The password is
  encrypted in the database and never written to logs.

A separate `worker` service (`docker-compose.yml`, `python -m app.worker`)
syncs every `SYNC_INTERVAL_MINUTES` minutes: Gmail via `history.list`
(incremental, falls back to a full list when the history id is stale), IMAP
via UIDVALIDITY/UID per folder. Folders: 收件箱 / 已发送 / 垃圾箱. Messages
are de-duplicated by provider id (and by Message-ID when a message moves
folders), grouped into threads from References / In-Reply-To / subject, and
matched to companies/people by email address or website domain — unmatched
mail stays in the inbox only.

The inbox shows sync status per account (last sync time, error message) and
an empty state when there is no mail. Marking a message read or deleting it
in the app writes the change back to the provider (best effort; the local
state stands if the provider call fails). Compose and reply attach the
signature from `COMPANY_*` automatically and can attach a quote PDF.

> Real mail sync can only be verified after you connect an account in the
> deployed app — the test suite covers parsing, threading and de-duplication
> with fixture messages, not a live mailbox.

## Demo data (optional)

`seed_demo.py` inserts clearly fictional demo records (Acme Corp, John Doe,
…) so you can see the dashboard with data. It is **off by default** and runs
only when you ask for it:

```bash
SEED_DEMO=true python seed_demo.py
```

## Database migrations

```bash
alembic upgrade head            # apply migrations
alembic revision --autogenerate -m "describe the change"
```

## Directory structure

```
gnker-crm/
├── app/                  # FastAPI application
│   ├── main.py           # entrypoint, /health, page routes
│   ├── config.py         # settings from environment variables
│   ├── database.py       # SQLAlchemy engine / session
│   ├── rendering.py      # shared Jinja2 templates object
│   ├── models/           # company, person, opportunity, quote, sample,
│   │                     # task, mail, document, external_link, sourcing
│   ├── api/              # JSON APIs (dashboard stats, …)
│   ├── routers/          # page + JSON API routers, one per module
│   ├── services/         # OG fetch, reverse-image-search links
│   ├── templates/        # Jinja2 pages (base, dashboard, …)
│   └── static/           # css / js (Chart.js via CDN, no build step)
├── alembic/              # database migrations
├── docs/
│   ├── ARCHITECTURE.md   # architecture, data flow, roadmap
│   └── MIGRATION_FROM_TWENTY.md  # one-way import from Twenty CRM
├── scripts/
│   └── migrate_from_twenty.py  # Twenty → gnker-crm ETL (code only)
├── tests/                # smoke + CRUD + sourcing tests (SQLite)
├── seed_demo.py          # optional fictional demo seed (off by default)
├── docker-compose.yml    # app + PostgreSQL
├── Dockerfile
└── .env.example          # placeholder configuration only
```

## Roadmap

1. **Skeleton** — app boots, health check, dashboard shell,
   models, migrations, Docker, tests.
2. **Core business + sourcing** — companies, people, opportunities,
   quotes, samples, registry, tasks: full CRUD pages and APIs; sourcing
   module (SKU → purchase link). Dashboard reads real data.
3. **Practical features** (this commit) — sourcing cost price + margin,
   quote PDF, product catalogue + quote lines, customer timeline, Excel
   import/export, sales reports + funnel, 17track links, WhatsApp
   shortcuts, mobile layout.
4. **Login + mail** (this commit) — user accounts with bcrypt + signed-cookie
   sessions, first-admin setup, Gmail OAuth + IMAP/SMTP connect, sync worker
   (Gmail history / IMAP UID incremental), inbox with folders/search/threads,
   compose + reply with signature and quote-PDF attach, read/trash write-back,
   mail events on the customer timeline.
5. **Platform export + collector (phase 4, this commit)** — marketplace
   upload-file generation (Walmart / Amazon / Lazada / OZON) with the
   same-platform ban, pricing calculator with editable fee rates, per-item
   rich edit page with a per-platform price table, collector Chrome
   extension (MV3) with side-panel CRM, 1688 image-search handoff.
6. **Documents (done 2026-11-29 — library live, 104 product images migrated from the old library; folders + hosted image URLs added 2026-11-29) / reminders / backups** — quote-expiry and
   stale-opportunity reminders, scheduled backups.
7. **Cutover** — migrate data from the previous CRM, run in parallel, then
   switch over.

## License

MIT. See [LICENSE](LICENSE).
