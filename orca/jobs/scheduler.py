"""Background jobs: snapshot capture, position tracking, periodic scan, and
the daily market-event pull.

Runs inside the web process via APScheduler (`ORCA_SCHEDULER_ENABLED=true`),
or standalone with `orca worker`. Every job is market-hours gated and wrapped
so one failure never kills the schedule.

Each run that did work (or failed) is written to `job_runs`; a job returns
SKIPPED when it had nothing to do, so idle ticks are not recorded.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta

from apscheduler.schedulers.background import BackgroundScheduler

from orca.config import get_settings, get_universe
from orca.db import session_scope
from orca.logging_setup import get_logger
from orca.market_hours import is_market_open
from orca.services.market_data import MarketDataService
from orca.services.scanner import Scanner
from orca.services.tracker import Tracker

log = get_logger(__name__)

SKIPPED = False  # a job's return value meaning "nothing to do, don't record"
JOB_RUN_RETENTION_DAYS = 14
SETTLE_INTERVAL_SEC = 900


def recorded(job_id: str, fn: Callable[[], object]) -> Callable[[], None]:
    """Run a job, log any failure, and keep a job_runs row unless it skipped."""

    @functools.wraps(fn)
    def run() -> None:
        started = datetime.now(UTC)
        try:
            outcome = fn()
        except Exception as exc:  # noqa: BLE001 - one failure never kills the schedule
            log.exception("job %s failed", job_id)
            _save_run(job_id, started, ok=False, message=f"{type(exc).__name__}: {exc}"[:2000])
            return
        if outcome is SKIPPED:
            return
        _save_run(job_id, started, ok=True, message=outcome if isinstance(outcome, str) else None)

    return run


def _save_run(job_id: str, started: datetime, ok: bool, message: str | None) -> None:
    from orca.models import JobRun

    try:
        with session_scope() as session:
            session.add(
                JobRun(
                    job_id=job_id,
                    started_at=started,
                    finished_at=datetime.now(UTC),
                    ok=ok,
                    message=message,
                )
            )
    except Exception:  # noqa: BLE001 - bookkeeping must not break the job loop
        log.exception("could not record run of job %s", job_id)


def snapshot_job() -> str | bool:
    """Capture chains - this is how the ML training set gets built."""
    from orca.feeds import feed_is_fallback

    if not is_market_open():
        return SKIPPED
    if feed_is_fallback():
        log.warning("snapshot skipped: no current Upstox token, the mock feed is standing in")
        return SKIPPED
    with session_scope() as session:
        rows = MarketDataService().capture_all(session)
        log.debug("captured %d chain snapshot(s)", len(rows))
    return f"{len(rows)} snapshot(s)"


def tracker_job() -> str | bool:
    """Mark open multi-leg positions and fire exit rules.

    Market hours only, and never on the fallback mock: overnight there is
    nothing to mark but the last close, and the mock's made-up prices once fired
    a stop-loss (and "filled" the exit) at 03:30 when the Upstox token expired."""
    from orca.feeds import feed_is_fallback

    if not is_market_open():
        return SKIPPED
    if feed_is_fallback():
        log.warning("tracker skipped: no current Upstox token, the mock feed is standing in")
        return SKIPPED
    with session_scope() as session:
        results = Tracker().track_all(session)
    for r in results:
        if r.action != "hold":
            log.info("trade %s -> %s (P&L %.0f)", r.trade_id, r.action, r.mtm)
    if not results:
        return SKIPPED
    actions = [f"{r.trade_id}:{r.action}" for r in results if r.action != "hold"]
    return f"{len(results)} trade(s) marked" + (f"; {', '.join(actions)}" if actions else "")


def settle_job() -> str | bool:
    """Close trades whose contracts have expired, at the settlement price.

    Not market-hours gated: it runs after the close on expiry day, and catches
    up on any expiry missed while the worker was down or had no token."""
    from orca.services.settlement import settle_expired

    with session_scope() as session:
        result = settle_expired(session)
    if not result.settled and not result.waiting:
        return SKIPPED
    message = f"{len(result.settled)} trade(s) settled"
    if result.waiting:
        message += f"; waiting for a settlement price: {result.waiting}"
    return message


def scan_job() -> str | bool:
    """Refresh the ranked candidate list."""
    from orca.feeds import feed_is_fallback

    if not is_market_open() or feed_is_fallback():
        return SKIPPED
    with session_scope() as session:
        signals = Scanner().scan(session, persist=True)
    return f"{len(signals)} candidate(s)"


def instruments_job() -> str:
    """Retire expired contracts; sync lot/tick size and tradingsymbol from Kite."""
    from orca.services.instruments import refresh_instruments

    with session_scope() as session:
        result = refresh_instruments(session)
    return f"{result['retired']} retired, {result['updated']} updated"


def daily_rollup_job() -> str:
    """End-of-day housekeeping hook (retrain, export, report)."""
    from sqlalchemy import delete

    from orca.models import JobRun

    cutoff = datetime.now(UTC) - timedelta(days=JOB_RUN_RETENTION_DAYS)
    with session_scope() as session:
        pruned = session.execute(delete(JobRun).where(JobRun.started_at < cutoff)).rowcount
    log.info("daily rollup for %s - add retraining/reporting here", date.today())
    return f"pruned {pruned} job run(s)"


def token_check_job() -> None:
    from orca.services.broker_tokens import recheck_saved

    recheck_saved()


def events_job() -> None:
    """Pull market events (central banks, data releases, OPEC+, holidays).

    Runs once a day; each source re-fetches only when its own cadence is due,
    so the Fed page is read weekly and the OPEC releases daily.
    """
    from orca.services.events import refresh_events

    refresh_events()


def build_scheduler() -> BackgroundScheduler:
    settings = get_settings()
    tz = get_universe().market.timezone
    scheduler = BackgroundScheduler(
        timezone=tz, job_defaults={"coalesce": True, "max_instances": 1}
    )

    scheduler.add_job(
        recorded("snapshot", snapshot_job),
        "interval",
        seconds=settings.snapshot_interval_sec,
        id="snapshot",
        name="capture option chains",
    )
    scheduler.add_job(
        recorded("tracker", tracker_job),
        "interval",
        seconds=settings.tracker_interval_sec,
        id="tracker",
        name="track open trades",
    )
    scheduler.add_job(
        recorded("settle", settle_job),
        "interval",
        seconds=SETTLE_INTERVAL_SEC,
        id="settle",
        name="settle expired trades",
        next_run_time=datetime.now(get_universe().market.tz) + timedelta(seconds=15),
    )
    scheduler.add_job(
        recorded("scan", scan_job),
        "interval",
        # Independent of snapshot cadence: the scanner fetches its own live chain.
        seconds=300,
        id="scan",
        name="rank candidates",
    )
    if settings.token_check_interval_sec > 0:
        scheduler.add_job(
            recorded("token-check", token_check_job),
            "interval",
            seconds=settings.token_check_interval_sec,
            id="token-check",
            name="re-verify broker tokens",
        )
    if settings.events_enabled:
        at = time.fromisoformat(settings.events_refresh_time)
        scheduler.add_job(
            recorded("events", events_job),
            "cron",
            hour=at.hour,
            minute=at.minute,
            id="events",
            name="pull market events",
            # Also once shortly after start, so a fresh install (or a worker
            # that was down at the scheduled time) is not empty until tomorrow.
            # Only due sources are fetched, so restarts cost nothing.
            next_run_time=datetime.now(get_universe().market.tz) + timedelta(seconds=30),
        )
    # Kite publishes the day's dump before 08:45 IST (see orca.symbols).
    scheduler.add_job(
        recorded("instruments", instruments_job),
        "cron",
        hour=8,
        minute=50,
        id="instruments",
        name="refresh instruments",
    )
    scheduler.add_job(
        recorded("rollup", daily_rollup_job),
        "cron",
        hour=16,
        minute=0,
        id="rollup",
        name="daily rollup",
    )
    return scheduler


_scheduler: BackgroundScheduler | None = None


def start_scheduler() -> BackgroundScheduler | None:
    global _scheduler
    if not get_settings().scheduler_enabled:
        log.info("scheduler disabled (ORCA_SCHEDULER_ENABLED=false)")
        return None
    if _scheduler is None:
        _scheduler = build_scheduler()
        _scheduler.start()
        log.info("scheduler started: %s", [j.id for j in _scheduler.get_jobs()])
    return _scheduler


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
