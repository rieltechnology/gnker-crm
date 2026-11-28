# Migrating from Twenty CRM

One-way, read-only migration from a Twenty CRM database into gnker-crm.
Twenty is never written to. The script lives in the repo; the mapping
record (Twenty ID → new ID) lives on the server only, never in git.

## Run

On the server, from the deployed checkout (the script imports `app`
from the checkout it sits next to):

```bash
TWENTY_DATABASE_URL=postgresql://<user>:<pass>@<twenty-db-host>:5432/default \
TARGET_DATABASE_URL=postgresql://<user>:<pass>@<gnker-db-host>:5432/gnker_crm \
python scripts/migrate_from_twenty.py [--dry-run]
```

- `--dry-run` counts and maps everything, writes nothing.
- The mapping file defaults to `/opt/gnker-crm/migration/mapping-twenty.json`
  (`--mapping` to override). Re-runs skip rows already recorded there.
- A summary JSON is written next to the mapping file on live runs.

Back up the target database (`pg_dump`) and remove demo seed rows
before the first live run.

## What moves (live rows only; Twenty soft-deleted rows are skipped)

| Twenty | gnker-crm | Notes |
| --- | --- | --- |
| messageChannel | mail_accounts | Placeholder rows named "Twenty 存档", no credentials. Reconnecting the same mailbox in place reuses the row, so synced messages dedup by (account, provider_id). Demo channels (`*.invalid`) are skipped. |
| company | companies | Name/website/country/address. Custom type/source fields are empty in Twenty and migrate as empty. |
| person | people | Linked to the migrated company. |
| opportunity | opportunities | Stage mapped by name: NEW→询盘， SCREENING→已确认， PROPOSAL→报价已发， MEETING→谈判， CUSTOMER→成交. |
| _baoJie | quotes | Number/amount/currency/validity/Incoterms/MOQ/payment terms/file link. Needs a migrated opportunity. |
| _externalLinkPlatform | external_link_platforms | All fields except the login account/password columns: the target has no such fields and passwords never move. Empty status defaults to 排队中， empty value to 中. |
| message | messages | History only. provider_id is the Gmail id, or `<folder>:<uid>` for IMAP, so a later reconnect does not re-import. Read state comes from the mail area's read log, not from Twenty (Twenty stores none). Drafts are skipped; one row per message (primary channel copy). |
| task | tasks | Unlinked in Twenty (no target links); they migrate without a related record. |
| note | notes | Only when linked to a migrated company. |
| attachment | — | Not moved: file bodies are unrecoverable (empty fullPath, nothing in Twenty local storage). Counted as skipped. |

Also not migrated: soft-deleted opportunities/quotes, unlinked notes,
the Dashboard object (Twenty-internal), mail credentials (encrypted in
Twenty; the user reconnects each mailbox), and the `yangPin` object
when empty.

## Workflows rebuilt from Twenty

See `app/services/workflows.py` and `/workflows` in the app:

- **7天未更新商机跟进提醒** (daily): open opportunities untouched for
  7+ days get a follow-up task due today; never duplicated while one is
  open; won/lost stages excluded. The count shows as a KPI card on the
  workbench.
- **报价/样品已发自动跟进任务** (hourly): a quote created or a sample
  shipped in the last 7 days gets a follow-up task due 3 days after the
  event. (Quote/Sample have no "sent" status; creation / shipped_date
  is the trigger.)

Both run inside the existing worker loop; every execution writes a
`workflow_runs` row. Enable/disable and run-now live on `/workflows`.
