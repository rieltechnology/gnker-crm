# Architecture

## What this is

gnker-crm is a standalone, self-hosted CRM. One Python process serves the
workbench pages and the JSON APIs; one PostgreSQL database holds all data.
There is no dependency on Twenty or any other CRM, and no separate frontend
build step: pages are Jinja2 templates with vanilla JavaScript and Chart.js
loaded from a CDN.

## Modules

```
Browser ──► FastAPI (app/main.py)
              ├── pages (Jinja2 templates + static CSS/JS)
              ├── api/ (dashboard stats, later: CRUD APIs)
              ├── models/ (SQLAlchemy 2.0: company, person, opportunity,
              │            quote, sample, task, mail, document)
              └── database.py (engine + session)
                         │
                    PostgreSQL (docker-compose service `db`)
```

- **Workbench dashboard** — KPI cards, trend/donut charts, recent-activity
  table. Data comes from `GET /api/dashboard/summary`.
- **Core business** (phase 2) — companies, people, opportunities, quotes,
  samples, tasks, external link platforms. One router + pages per module
  under `app/routers/`; JSON APIs live in the same router files.
- **Sourcing** (phase 2) — `sourcing_items` + `supplier_candidates`. The
  detail page opens Google Lens / Bing Visual Search with the product
  photo and keyword searches on 1688 / Pinduoduo; the user pastes candidate
  links back and picks the best one. `GET /api/sourcing/by-sku/{sku}`
  returns the purchase link for an order. No fake auto-matching: there is
  no public API for it, so the module is an assisted workflow, not a
  scraper.
- **Mail** (phase 3) — a sync worker per provider (Gmail API, IMAP+SMTP)
  writes into `mail_accounts` / `messages`; the inbox UI reads those tables.
  Sending reuses the same provider clients. Secrets stay in environment
  variables, never in the database dump or the repository.
- **Documents** (built 2026-11-29) — files under the uploads directory
  (git-ignored), metadata in the `documents` table (plus `legacy_id` /
  `sha256` / `width` / `height` for the migrated old library, plus
  `folder_id` into `document_folders` for user-created folders). Library
  page `/documents` with category tabs, note-group chips, search,
  upload (≤ 8 MB, executable suffixes refused, admin-only delete),
  inline preview (`/documents/files/<id>`) and download; old
  crm-hooks links redirect via `/mail/api/docs/file/<legacy_id>`.
  Folders are DB rows only (nested, create/rename/delete-when-empty,
  per-file and bulk move); the 12 product groups were auto-filed by
  the folder migration. Every file shows its public hosted URL
  (`UPLOADS_BASE_URL + /uploads/<stored path>`, built from the stored
  path, never the display name) with a copy button; a detail page
  (`/documents/<id>`) shows the same link plus a folder move control.
  One-off import: `scripts/migrate_docs_library.py`.
- **Reminders** (phase 4) — scheduled jobs (cron-style) that scan quotes
  near expiry and stale opportunities and create tasks / notifications.

## Data flow

1. A user opens the workbench; the page fetches `/api/dashboard/summary`.
2. The API counts rows per table and groups opportunities by stage.
3. Mail sync (phase 3) runs in the background, independent of page loads.
4. Migrations are the only way the schema changes (`alembic upgrade head`).

## Why not Twenty

Twenty is a good product, but this project needs a UI and a workflow shaped
entirely around one team's B2B sales process (inquiry → quote → sample →
negotiation → close), with mail and documents built in as native modules
instead of bolted-on side pages. Owning the code means owning the trade-offs:
no upstream UI changes, no plugin limits, and the freedom to shape every
screen. The cost is maintenance: auth, mail sync and backups are our
responsibility now.

## Conventions

- No real data, credentials or dumps in the repository — ever. See
  `.gitignore` and `.env.example`.
- Company name, brand and mail accounts come from environment variables.
- Keep the stack boring: Python + PostgreSQL + Docker. No Node build step.
- Every new table gets a model, a migration and a smoke test.

## Roadmap

1. Skeleton.
2. Core business CRUD + sourcing.
3. Mail sync + inbox + sending.
4. Documents, reminders, backups.
5. Cutover from the previous CRM.
