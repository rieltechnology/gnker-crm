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

# Last product-catalogue sync (monotonic seconds, process-local).
# None means "never synced", so the first loop iteration after a
# (re)start syncs immediately — that is also how the first import
# happens. Only a successful run moves the timer, so a failed run
# retries on the next mail cycle instead of waiting out the full
# hour. (A 0.0 sentinel does NOT work here: on a host booted less
# than one interval ago, time.monotonic() < interval, so the first
# cycle would wrongly skip the sync.)
_last_product_sync_at: float | None = None


def _product_sync_due() -> bool:
    if _last_product_sync_at is None:
        return True
    interval = max(1, settings.product_sync_interval_minutes) * 60
    return time.monotonic() - _last_product_sync_at >= interval


# Last WhatsApp fallback refresh (monotonic seconds, process-local).
# None means "never ran", so the first loop iteration runs it.
_last_whatsapp_refresh_at: float | None = None


def _whatsapp_refresh_due() -> bool:
    if _last_whatsapp_refresh_at is None:
        return True
    return time.monotonic() - _last_whatsapp_refresh_at >= 30 * 60


# Last outreach-sequence run (monotonic seconds, process-local).
# None means "never ran", so the first loop iteration sends any due
# step immediately — a sequence confirmed minutes ago does not wait
# out the full hour for its first step. Only a successful run moves
# the timer; a failed run retries on the next mail cycle.
_last_outreach_at: float | None = None


def _outreach_due() -> bool:
    if _last_outreach_at is None:
        return True
    return time.monotonic() - _last_outreach_at >= 60 * 60


# Last candidate-mining run (monotonic seconds, process-local).
# None means "never ran", so the first loop iteration mines
# immediately — the review queue starts filling on the first day.
# Only a successful run moves the timer; a skipped/failed run (e.g.
# the search engine rate-limited the request) retries on the next
# mail cycle instead of waiting out the full interval.
_last_candidate_mining_at: float | None = None

# Last official open-data customs auto-pull attempt (HMRC monthly /
# Canada quarterly, due-ness from the source registry). Attempts are
# throttled to every 6h so a failing endpoint is not hammered; a
# successful pull marks the registry card and moves its due date.
_last_customs_auto_at: float | None = None


def _candidate_mining_due(db=None) -> bool:
    """True when a mining run is due. With the run's session given,
    the on/off switch and interval come from the workbench
    (/settings/acquisition) when set there, else the env defaults;
    without one (tests, manual calls) the env values apply exactly
    as before."""
    if db is not None:
        from app.services import candidate_mining

        if not candidate_mining.effective_mining_enabled(db):
            return False
        interval = (
            max(1, candidate_mining.effective_mining_interval_hours(db)) * 60 * 60
        )
    else:
        if not settings.candidate_mining_enabled:
            return False
        interval = max(1, settings.candidate_mining_interval_hours) * 60 * 60
    if _last_candidate_mining_at is None:
        return True
    return time.monotonic() - _last_candidate_mining_at >= interval


def sync_all_once() -> None:
    db = SessionLocal()
    try:
        accounts = db.query(MailAccount).all()
        for account in accounts:
            # Archive placeholders from the Twenty migration carry no
            # credentials (the user reconnects them in place); there is
            # nothing to sync until then.
            if not (account.credentials_encrypted or "").strip():
                print(f"[worker] skip unconnected account {account.email}", flush=True)
                continue
            try:
                sync_account(db, account)
                print(f"[worker] synced {account.email}", flush=True)
            except Exception as e:
                # Roll back FIRST: the failed sync may have left the
                # session in a failed transaction (e.g. a unique
                # constraint hit during flush). Committing on such a
                # session raises PendingRollbackError, which used to
                # escape to main() and kill the worker process
                # (2026-12-01 restart loop). Rolling back also drops
                # the failed account's partial, uncommitted sync work
                # instead of committing it alongside the error note.
                try:
                    db.rollback()
                except Exception:
                    pass
                try:
                    account.last_sync_error = str(e)[:500]
                    db.add(account)
                    db.commit()
                except Exception as record_error:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    print(
                        f"[worker] {account.email} failed AND error could "
                        f"not be recorded: {record_error}",
                        flush=True,
                    )
                print(f"[worker] {account.email} failed: {e}", flush=True)
                traceback.print_exc()
        try:
            from app.services import product_sync

            if _product_sync_due():
                stats = product_sync.sync_products(db)
                global _last_product_sync_at
                _last_product_sync_at = time.monotonic()
                print(f"[worker] products: {stats}", flush=True)
        except Exception as e:
            # A failed catalogue sync must never break mail sync or
            # workflows; the timer is not moved, so the next cycle
            # retries.
            print(f"[worker] products failed: {e}", flush=True)
            traceback.print_exc()
        try:
            from app.services import workflows as workflow_service

            ran = workflow_service.run_workflows(db)
            for workflow, created in ran:
                print(
                    f"[worker] workflow {workflow.key}: +{created} tasks",
                    flush=True,
                )
        except Exception as e:
            print(f"[worker] workflows failed: {e}", flush=True)
            traceback.print_exc()
        try:
            from app.services import image_store

            stats = image_store.download_pending(db)
            if stats.get("downloaded") or stats.get("failed"):
                print(f"[worker] images: {stats}", flush=True)
        except Exception as e:
            # A bad image must never break mail sync or workflows.
            print(f"[worker] images failed: {e}", flush=True)
            traceback.print_exc()
        try:
            from app.services import whatsapp_sync

            if _whatsapp_refresh_due():
                stats = whatsapp_sync.worker_fallback(db)
                global _last_whatsapp_refresh_at
                _last_whatsapp_refresh_at = time.monotonic()
                if stats.get("refreshed") or stats.get("failed") or stats.get("events_cleaned"):
                    print(f"[worker] whatsapp: {stats}", flush=True)
        except Exception as e:
            # WhatsApp fallback must never break mail sync or workflows.
            print(f"[worker] whatsapp fallback failed: {e}", flush=True)
            traceback.print_exc()
        try:
            from app.services import acquisition

            # Reply detection runs every cycle (cheap: only active
            # sequences are scanned), so a buyer's reply stops its
            # sequence within minutes, before the next step can go out.
            replied = acquisition.detect_replies(db)
            if replied:
                print(f"[worker] acquisition replies: {replied}", flush=True)
            # Bounce detection runs on the same cadence: a bounced
            # step pauses its sequence before the next step can go
            # to the dead address.
            bounced = acquisition.detect_bounces(db)
            if bounced:
                print(f"[worker] acquisition bounces: {bounced}", flush=True)
            if _outreach_due():
                stats = acquisition.run_outreach(db)
                global _last_outreach_at
                _last_outreach_at = time.monotonic()
                if stats.get("sent") or stats.get("failed"):
                    print(f"[worker] acquisition outreach: {stats}", flush=True)
        except Exception as e:
            # Outreach must never break mail sync or workflows; a
            # failed run leaves the timer unmoved, so the next cycle
            # retries.
            print(f"[worker] acquisition failed: {e}", flush=True)
            traceback.print_exc()
        try:
            from app.services import funnel

            stats = funnel.run_funnel_automation(db)
            temps = funnel.refresh_lead_temperatures(db)
            if stats.get("tasks") or stats.get("escalated"):
                print(f"[worker] funnel: {stats} temps={temps}", flush=True)
        except Exception as e:
            print(f"[worker] funnel failed: {e}", flush=True)
            traceback.print_exc()
        try:
            from app.services import candidate_mining

            # Free candidate mining (phase 2): a scheduled web search
            # for new distributor/retailer candidates. Candidates only
            # land in the review queue — nothing is auto-imported and
            # no mail is sent. mine_candidates() never raises (a
            # rate-limited provider just marks the run skipped), and
            # this block is wrapped anyway, so mining can never break
            # mail sync, outreach, or workflows.
            if _candidate_mining_due(db):
                stats = candidate_mining.mine_candidates(db)
                global _last_candidate_mining_at
                _last_candidate_mining_at = time.monotonic()
                if stats.get("new_candidates") or stats.get("errors"):
                    print(f"[worker] candidates: {stats}", flush=True)
                # ICP pipeline (2026-12-17): screen the backlog,
                # rescore, auto-enrich high scorers, auto-reject
                # clear misfits. Never imports, never sends.
                try:
                    from app.services import icp

                    pipe = icp.run_pipeline(db)
                    if any(pipe.get(k) for k in ("screened", "enriched", "auto_rejected")) or pipe.get("errors"):
                        print(f"[worker] icp pipeline: {pipe}", flush=True)
                except Exception as e:
                    print(f"[worker] icp pipeline failed: {e}", flush=True)
                    traceback.print_exc()
                # Auto-approve (2026-12-18): ICP>=threshold +
                # verified email candidates become leads (paused
                # sequences; never sends).
                try:
                    aa = candidate_mining.run_auto_approve(db)
                    if aa.get("approved") or aa.get("skipped_duplicate"):
                        print(f"[worker] auto-approve: {aa}", flush=True)
                except Exception as e:
                    print(f"[worker] auto-approve failed: {e}", flush=True)
                    traceback.print_exc()
        except Exception as e:
            print(f"[worker] candidates failed: {e}", flush=True)
            traceback.print_exc()
        try:
            from app.services import customs_auto_pull

            global _last_customs_auto_at
            if (_last_customs_auto_at is None
                    or time.monotonic() - _last_customs_auto_at >= 6 * 60 * 60):
                _last_customs_auto_at = time.monotonic()
                stats = customs_auto_pull.run_auto_pull(db)
                if stats:
                    print(f"[worker] customs auto-pull: {stats}", flush=True)
        except Exception as e:
            # Open-data pull must never break mail sync or workflows;
            # the source stays due and retries after the 6h throttle.
            try:
                db.rollback()
            except Exception:
                pass
            print(f"[worker] customs auto-pull failed: {e}", flush=True)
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
