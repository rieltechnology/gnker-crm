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
  feedback. Quotes near expiry are highlighted.
- **Tasks** — follow-up tasks linked to opportunities or companies, with
  due dates and overdue highlighting.
- **External link platforms** — the backlink / directory registry with
  status （已上线 / 待审核 / 待注册 / 排队中 / 已跳过） and value （高 / 中 / 低 / 无）.
- **Sourcing (货源采集）** — paste a marketplace link, prefill title/image
  from the page, reverse-image-search to find a supplier on 1688 /
  Pinduoduo / Taobao, pick the best supplier link. Later, look a SKU up
  (top-bar quick search or `GET /api/sourcing/by-sku/{sku}`) and get the
  purchase link back.
- **Mail** — connected mail accounts, inbox, sending, signatures, quote
  attachments (see roadmap).
- **Documents** — a central library for documents, quotations and product
  images.

## Quick start

```bash
cp .env.example .env        # fill in your own values, never commit .env
docker compose up --build
```

Then open http://localhost:8000 — the dashboard is the home page.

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
| `SEED_DEMO` | Enable the fictional demo seed (`true`/`false`) | `false` |

Never put real credentials in the repository. `.env` is git-ignored.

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
│   └── ARCHITECTURE.md   # architecture, data flow, roadmap
├── tests/                # smoke + CRUD + sourcing tests (SQLite)
├── seed_demo.py          # optional fictional demo seed (off by default)
├── docker-compose.yml    # app + PostgreSQL
├── Dockerfile
└── .env.example          # placeholder configuration only
```

## Roadmap

1. **Skeleton** — app boots, health check, dashboard shell,
   models, migrations, Docker, tests.
2. **Core business + sourcing** (this commit) — companies, people,
   opportunities, quotes, samples, registry, tasks: full CRUD pages and
   APIs; sourcing module (SKU → purchase link). Dashboard reads real data.
3. **Mail** — account connect (Gmail API / IMAP+SMTP), sync worker, inbox,
   compose, signatures, quote attachments, read/unread, trash.
4. **Documents / reminders / backups** — document library, quote-expiry and
   stale-opportunity reminders, scheduled backups.
5. **Cutover** — migrate data from the previous CRM, run in parallel, then
   switch over.

## License

MIT. See [LICENSE](LICENSE).
