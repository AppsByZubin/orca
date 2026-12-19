"""Market data endpoints."""

from __future__ import annotations

from datetime import UTC, date, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from orca.config import get_settings, get_universe
from orca.db import db_session
from orca.feeds import FeedError, feed_is_fallback, get_feed, reset_feed
from orca.logging_setup import get_logger
from orca.schemas import ChainOut, UnderlyingOut, chain_to_out
from orca.services.market_data import MarketDataService

log = get_logger(__name__)

router = APIRouter(prefix="/market", tags=["market"])


@router.get("/underlyings", response_model=list[UnderlyingOut])
def underlyings() -> list[UnderlyingOut]:
    return [
        UnderlyingOut(
            symbol=u.symbol,
            name=u.name,
            lot_size=u.lot_size,
            strike_step=u.strike_step,
            option_exchange=u.option_exchange,
            enabled=u.enabled,
        )
        for u in get_universe().underlyings
    ]


@router.get("/expiries", response_model=list[date])
def expiries(symbol: str = Query(..., description="e.g. NIFTY")) -> list[date]:
    try:
        underlying = get_universe().get(symbol)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    return MarketDataService().expiries(underlying)


@router.get("/chain", response_model=ChainOut)
def chain(
    symbol: str = Query(...),
    expiry: date | None = None,
    strikes: int = Query(12, ge=1, le=60, description="strikes to keep either side of ATM"),
    persist: bool = False,
    session: Session = Depends(db_session),
) -> ChainOut:
    try:
        underlying = get_universe().get(symbol)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc

    service = MarketDataService()
    expiry = expiry or service.nearest_expiry(underlying, max_dte=60)
    if expiry is None:
        raise HTTPException(404, f"no expiry available for {symbol}")
    try:
        snapshot = service.chain(underlying, expiry)
    except FeedError as exc:
        raise HTTPException(502, f"feed error: {exc}") from exc

    if persist:
        service.persist_chain(session, snapshot)
        session.commit()

    # Trim to a window around ATM so the UI stays light.
    atm = snapshot.atm_strike()
    window = strikes * underlying.strike_step
    snapshot.options = [o for o in snapshot.options if abs(o.strike - atm) <= window]
    return chain_to_out(snapshot)


@router.get("/context")
def context(
    symbol: str = Query(...),
    expiry: date | None = None,
    session: Session = Depends(db_session),
) -> dict:
    """Regime features (IV rank, realized vol, trend...) for the nearest expiry."""
    try:
        underlying = get_universe().get(symbol)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    service = MarketDataService()
    expiry = expiry or service.nearest_expiry(underlying, max_dte=60)
    if expiry is None:
        raise HTTPException(404, f"no expiry available for {symbol}")
    snapshot = service.chain(underlying, expiry)
    return {
        "underlying": symbol,
        "expiry": expiry.isoformat(),
        "spot": snapshot.spot,
        "context": service.context(session, underlying, snapshot),
    }


@router.post("/resync")
def resync(
    events: bool = Query(True, description="also pull event sources that are due"),
    scan: bool = Query(True, description="also re-rank candidates (real feed only)"),
    session: Session = Depends(db_session),
) -> dict:
    """Drop every cached market-side state and fetch it again.

    For when the app has sat idle: the saved broker token is re-read (the feed
    is rebuilt on it, which also clears its cached expiry list), each enabled
    underlying's spot is fetched fresh, due event sources are pulled and the
    scanner re-ranks. The scan is skipped while the mock stands in for a real
    feed, so made-up prices never become stored signals.
    """
    from orca.services import broker_tokens

    broker_tokens.reload()
    reset_feed()
    feed = get_feed()
    fallback = feed_is_fallback(feed)
    service = MarketDataService(feed)

    spots: list[dict] = []
    for underlying in get_universe().enabled:
        try:
            spot = feed.get_spot(underlying)
            spots.append({"symbol": underlying.symbol, "spot": spot, "error": None})
        except Exception as exc:  # noqa: BLE001 - report per symbol, keep going
            log.warning("resync: spot for %s failed: %s", underlying.symbol, exc)
            spots.append({"symbol": underlying.symbol, "spot": None, "error": str(exc)})

    events_out: dict = {"ran": False}
    if events and get_settings().events_enabled:
        from orca.services.events import refresh_events

        try:
            statuses = refresh_events()
            failed = [s.get("source") for s in statuses if s.get("ok") is False]
            events_out = {"ran": True, "sources": len(statuses), "failed": failed}
        except Exception as exc:  # noqa: BLE001
            log.warning("resync: events refresh failed: %s", exc)
            events_out = {"ran": True, "error": str(exc)}

    scan_out: dict = {"ran": False}
    if scan and not fallback:
        from orca.services.scanner import Scanner

        try:
            candidates = Scanner(market=service).scan(session, persist=True)
            session.commit()
            scan_out = {"ran": True, "candidates": len(candidates)}
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            log.warning("resync: scan failed: %s", exc)
            scan_out = {"ran": True, "error": str(exc)}
    elif scan:
        scan_out = {"ran": False, "reason": "mock feed standing in - no current Upstox token"}

    return {
        "ts": datetime.now(UTC).isoformat(),
        "feed": {**feed.health(), "fallback": fallback},
        "spots": spots,
        "events": events_out,
        "scan": scan_out,
    }
