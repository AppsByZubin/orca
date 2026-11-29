"""Market events: central bank meetings, data releases, OPEC+, exchange holidays.

Filled by the daily events job (orca.jobs.scheduler.events_job); the refresh
endpoint runs the same pull on demand.
"""

from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from orca.db import db_session
from orca.schemas.api import EventSourceOut, MarketEventOut
from orca.services import events as svc

router = APIRouter(prefix="/events", tags=["events"])


@router.get("", response_model=list[MarketEventOut])
def list_events(
    start: date | None = Query(None, description="first IST date (default: today)"),
    end: date | None = Query(None, description="last IST date (default: start + days)"),
    days: int = Query(60, ge=1, le=400),
    source: list[str] | None = Query(None),
    category: list[str] | None = Query(None),
    region: list[str] | None = Query(None),
    impact: list[str] | None = Query(None, description="high | medium | low"),
    session: Session = Depends(db_session),
) -> list[dict]:
    start = start or svc.today_ist()
    end = end or start + timedelta(days=days)
    if end < start:
        raise HTTPException(400, "end is before start")
    rows = svc.list_events(
        session, start, end, sources=source, categories=category, regions=region, impacts=impact
    )
    return [svc.event_out(r) for r in rows]


@router.get("/sources", response_model=list[EventSourceOut])
def sources(session: Session = Depends(db_session)) -> list[dict]:
    """Each source's cadence and last pull. No network calls."""
    return svc.source_statuses(session)


@router.post("/refresh", response_model=list[EventSourceOut])
def refresh(
    force: bool = Query(True, description="pull even if the source is not due"),
    source: list[str] | None = Query(None, description="limit to these sources"),
) -> list[dict]:
    """Pull now. Fetches the publishers' pages, so it can take several seconds."""
    try:
        return svc.refresh_events(force=force, only=source)
    except KeyError as exc:
        raise HTTPException(404, str(exc.args[0])) from exc
