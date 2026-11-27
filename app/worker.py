"""Mail sync worker: loops over connected accounts and syncs each one.

Run as a separate docker-compose service:
    python -m app.worker
Pass --once to sync once and exit (useful for manual runs and tests).
"""

import argparse
import time
import traceback

from app.config import settings
from app.database import SessionLocal
from app.models import MailAccount
from app.services.mail_sync import sync_account


def sync_all_once() -> None:
    db = SessionLocal()
    try:
        accounts = db.query(MailAccount).all()
        for account in accounts:
            try:
                sync_account(db, account)
                print(f"[worker] synced {account.email}", flush=True)
            except Exception as e:
                account.last_sync_error = str(e)[:500]
                db.add(account)
                db.commit()
                print(f"[worker] {account.email} failed: {e}", flush=True)
                traceback.print_exc()
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="gnker-crm mail sync worker")
    parser.add_argument("--once", action="store_true", help="sync once and exit")
    args = parser.parse_args()
    if args.once:
        sync_all_once()
        return
    interval = max(1, settings.sync_interval_minutes) * 60
    print(f"[worker] started, syncing every {settings.sync_interval_minutes} min", flush=True)
    while True:
        sync_all_once()
        time.sleep(interval)


if __name__ == "__main__":
    main()
