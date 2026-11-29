"""The daily market-event pull: run due sources, store what they return, and
answer the Events page's queries.

Each source has a cadence (daily / weekly / monthly, or "config" for the
hand-maintained schedules in config/events.yaml). The job runs once a day and
only fetches the sources that are due, so it follows the refresh schedule of
each publisher rather than hammering all of them daily.

Storage rules, per source and only after a successful pull:
- rows are upserted by (source, external_id);
- future rows the source no longer lists are deleted (a moved or cancelled
  meeting disappears), past rows are kept as history;
- a scraper that parses nothing raises instead, so a changed page layout can
  never wipe the schedule fetched last time.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from orca.config import get_events_config, get_universe
from orca.db import session_scope
from orca.events import CADENCE, SOURCES, EventRecord, EventSource, FetchContext, SourceError
from orca.events.base import IST, USER_AGENT
from orca.logging_setup import get_logger
from orca.models.base import utcnow
from orca.models.events import EventSourceStatus, MarketEvent

log = get_logger(__name__)

# Display order on the Events page.
ORDER = [
    "fed",
    "rbi",
    "ecb",
    "boj",
    "opec",
    "mospi",
    "bls",
    "forexfactory",
    "upstox_holidays",
    "budget",
]
# A daily source pulled at 07:30:05 yesterday is due at 07:30 today.
DUE_SLACK = timedelta(hours=2)
HTTP_TIMEOUT = 20.0

_lock = threading.Lock()  # the API button and the in-process scheduler share one pull


def _aware(dt: datetime | None) -> datetime | None:
    # SQLite hands timezone-aware columns back naive (in UTC).
    if dt is None or dt.tzinfo is not None:
        return dt
    return dt.replace(tzinfo=UTC)


def ordered_sources() -> list[EventSource]:
    rank = {name: i for i, name in enumerate(ORDER)}
    return sorted(SOURCES.values(), key=lambda s: rank.get(s.name, len(ORDER)))


def is_enabled(name: str, config: dict) -> bool:
    return bool((config.get("sources") or {}).get(name, True))


def next_due(source: EventSource, status: EventSourceStatus | None) -> datetime | None:
    """When the source should next be pulled; None = now and on every run
    (config sources), or straight away (never pulled successfully)."""
    every = CADENCE[source.cadence]
    last = _aware(status.last_success_at) if status else None
    if every == timedelta(0) or last is None:
        return None
    return last + every - DUE_SLACK


def is_due(source: EventSource, status: EventSourceStatus | None, now: datetime) -> bool:
    due = next_due(source, status)
    return due is None or due <= now


def today_ist(now: datetime | None = None) -> date:
    return (now or utcnow()).astimezone(IST).date()


# --- pulling -----------------------------------------------------------------
def refresh_events(
    force: bool = False,
    only: Iterable[str] | None = None,
    transport: httpx.BaseTransport | None = None,  # tests inject a mock
) -> list[dict]:
    """Pull every enabled source that is due (all selected ones with force).

    One source failing never stops the others; its error is recorded and shown
    in the UI. Returns the status of every source.
    """
    wanted = set(only) if only else None
    unknown = (wanted or set()) - set(SOURCES)
    if unknown:
        raise KeyError(f"unknown event source(s): {', '.join(sorted(unknown))}")
    config = get_events_config()

    with (
        _lock,
        httpx.Client(
            headers={"User-Agent": USER_AGENT},
            timeout=HTTP_TIMEOUT,
            follow_redirects=True,
            transport=transport,
        ) as http,
    ):
        for source in ordered_sources():
            if wanted is not None and source.name not in wanted:
                continue
            if not is_enabled(source.name, config):
                continue
            now = utcnow()
            with session_scope() as db:
                status = db.get(EventSourceStatus, source.name)
                if not force and not is_due(source, status, now):
                    continue
            _pull(source, config, http, now)

    with session_scope() as db:
        return source_statuses(db, config)


def _pull(source: EventSource, config: dict, http: httpx.Client, now: datetime) -> None:
    ctx = FetchContext(http=http, config=config.get(source.name) or {}, today=today_ist(now))
    ok, fetched, message = False, 0, ""
    try:
        records = source.fetch(ctx)
        if not records and not source.allow_empty:
            raise SourceError(
                "parsed 0 events: the page layout may have changed, or the source "
                "has nothing current"
            )
        with session_scope() as db:
            added, updated, removed = store(db, source.name, records, ctx.today)
        ok, fetched = True, len(records)
        message = "; ".join(
            [f"{fetched} events ({added} new, {updated} updated, {removed} removed)", *ctx.notes]
        )
        log.info("events: %s -> %s", source.name, message)
    except Exception as exc:  # noqa: BLE001 - one bad source must not stop the rest
        message = str(exc) if isinstance(exc, SourceError) else f"{type(exc).__name__}: {exc}"
        log.warning("events: %s failed: %s", source.name, message)

    with session_scope() as db:
        status = db.get(EventSourceStatus, source.name) or EventSourceStatus(source=source.name)
        status.last_attempt_at = now
        status.ok = ok
        status.message = message[:1000]
        if ok:
            status.last_success_at = now
            status.fetched = fetched
        db.add(status)


def store(
    db: Session, source: str, records: list[EventRecord], today: date
) -> tuple[int, int, int]:
    """Upsert one source's records; drop its future rows that are gone."""
    existing = {
        row.external_id: row
        for row in db.scalars(select(MarketEvent).where(MarketEvent.source == source))
    }
    seen: set[str] = set()
    added = updated = 0
    for rec in records:
        if rec.external_id in seen:
            continue
        seen.add(rec.external_id)
        row = existing.get(rec.external_id)
        if row is None:
            row = MarketEvent(source=source, external_id=rec.external_id)
            db.add(row)
            added += 1
        else:
            updated += 1
        row.category = rec.category
        row.region = rec.region
        row.title = rec.title[:200]
        row.event_date = rec.event_date
        row.event_time = rec.event_time.astimezone(UTC) if rec.event_time else None
        row.span_start = rec.span_start
        row.span_end = rec.span_end
        row.impact = rec.impact
        row.tentative = rec.tentative
        row.is_decision = rec.is_decision
        row.details = rec.details
        row.url = rec.url
        row.meta = rec.meta or {}
    removed = 0
    for ext_id, row in existing.items():
        if ext_id not in seen and row.event_date >= today:
            db.delete(row)
            removed += 1
    return added, updated, removed


# --- reading -------------------------------------------------------------------
def list_events(
    db: Session,
    start: date,
    end: date,
    sources: list[str] | None = None,
    categories: list[str] | None = None,
    regions: list[str] | None = None,
    impacts: list[str] | None = None,
) -> list[MarketEvent]:
    stmt = select(MarketEvent).where(MarketEvent.event_date >= start, MarketEvent.event_date <= end)
    if sources:
        stmt = stmt.where(MarketEvent.source.in_(sources))
    if categories:
        stmt = stmt.where(MarketEvent.category.in_(categories))
    if regions:
        stmt = stmt.where(MarketEvent.region.in_([r.upper() for r in regions]))
    if impacts:
        stmt = stmt.where(MarketEvent.impact.in_([i.lower() for i in impacts]))
    rows = list(db.scalars(stmt))
    # Within a day: all-day items first, then by time.
    rows.sort(
        key=lambda e: (
            e.event_date,
            e.event_time is not None,
            _aware(e.event_time) or datetime.min.replace(tzinfo=UTC),
            e.title,
        )
    )
    return rows


def reaction(event: MarketEvent) -> str | None:
    """When the Indian market can first trade on the event.

    "intraday" = during NSE hours on a weekday; "next_open" = after the close,
    before the open, or on a weekend - the overnight gap risk for positions
    held to the next day. None when the time is not published.
    """
    if event.event_date.weekday() >= 5:
        return "next_open"
    moment = _aware(event.event_time)
    if moment is None:
        return None
    market = get_universe().market
    local = moment.astimezone(market.tz)
    if local.date().weekday() >= 5:
        return "next_open"
    return "intraday" if market.open <= local.time() <= market.close else "next_open"


def event_out(event: MarketEvent) -> dict:
    source = SOURCES.get(event.source)
    return {
        "id": event.id,
        "source": event.source,
        "source_label": source.label if source else event.source,
        "category": event.category,
        "region": event.region,
        "title": event.title,
        "event_date": event.event_date,
        "event_time": _aware(event.event_time),
        "span_start": event.span_start,
        "span_end": event.span_end,
        "impact": event.impact,
        "tentative": event.tentative,
        "is_decision": event.is_decision,
        "reaction": reaction(event),
        "details": event.details,
        "url": event.url,
        "meta": event.meta or {},
        "updated_at": _aware(event.updated_at),
    }


def source_statuses(db: Session, config: dict | None = None) -> list[dict]:
    config = get_events_config() if config is None else config
    today = today_ist()
    rows = {s.source: s for s in db.scalars(select(EventSourceStatus))}
    upcoming = dict(
        db.execute(
            select(MarketEvent.source, func.count())
            .where(MarketEvent.event_date >= today)
            .group_by(MarketEvent.source)
        ).all()
    )
    out = []
    for source in ordered_sources():
        st = rows.get(source.name)
        out.append(
            {
                "source": source.name,
                "label": source.label,
                "category": source.category,
                "cadence": source.cadence,
                "url": source.source_url(config.get(source.name)),
                "enabled": is_enabled(source.name, config),
                "last_attempt_at": _aware(st.last_attempt_at) if st else None,
                "last_success_at": _aware(st.last_success_at) if st else None,
                "ok": st.ok if st else None,
                "message": st.message if st else None,
                "fetched": st.fetched if st else 0,
                "upcoming": int(upcoming.get(source.name, 0)),
                "next_due_at": next_due(source, st) if st else None,
            }
        )
    return out
