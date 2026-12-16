"""The `instruments` table: one row per contract, keyed by Upstox instrument_key.

Rows are created by chain capture (`upsert_from_chain`) - the chain is the only
place both identifiers meet: Upstox's key from the feed, Kite's tradingsymbol
from Kite's dump. `refresh_instruments` runs once a day to pull lot size, tick
size and tradingsymbol from that dump and to retire expired contracts.
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from orca.config import Underlying, get_universe
from orca.domain import ChainSnapshot, OptionType
from orca.logging_setup import get_logger
from orca.models import Instrument

log = get_logger(__name__)

DEFAULT_TICK = 0.05


def _underlying(symbol: str) -> Underlying | None:
    try:
        return get_universe().get(symbol)
    except KeyError:
        return None


def upsert_from_chain(session: Session, chain: ChainSnapshot) -> dict[str, int]:
    """Make sure every contract in `chain` has an instruments row.

    Returns {instrument_key: instruments.id}. Options without an instrument_key
    cannot be stored and are left out of the map.
    """
    keys = {o.instrument_key for o in chain.options if o.instrument_key}
    if not keys:
        return {}
    existing = {
        row.instrument_key: row
        for row in session.scalars(select(Instrument).where(Instrument.instrument_key.in_(keys)))
    }

    u = _underlying(chain.underlying)
    for o in chain.options:
        if not o.instrument_key:
            continue
        row = existing.get(o.instrument_key)
        if row is None:
            row = Instrument(
                instrument_key=o.instrument_key,
                tradingsymbol=o.tradingsymbol,
                exchange=u.option_exchange if u else "NFO",
                underlying=chain.underlying,
                expiry=chain.expiry,
                strike=o.strike,
                option_type=o.option_type.value,
                lot_size=u.lot_size if u else 1,
                tick_size=DEFAULT_TICK,
                is_active=True,
            )
            session.add(row)
            existing[o.instrument_key] = row
        elif o.tradingsymbol and row.tradingsymbol != o.tradingsymbol:
            row.tradingsymbol = o.tradingsymbol

    session.flush()
    return {key: row.id for key, row in existing.items()}


def refresh_instruments(session: Session, today: date | None = None) -> dict[str, int]:
    """Daily: retire expired contracts, sync live options with Kite's dump."""
    from orca.symbols import instruments as kite

    today = today or date.today()
    retired = session.execute(
        update(Instrument)
        .where(Instrument.is_active.is_(True), Instrument.expiry < today)
        .values(is_active=False)
    ).rowcount

    synced = 0
    live = session.scalars(
        select(Instrument).where(
            Instrument.is_active.is_(True), Instrument.option_type.in_(("CE", "PE"))
        )
    ).all()
    for row in live:
        u = _underlying(row.underlying)
        if u is None or row.expiry is None or row.strike is None:
            continue
        contract = kite.lookup(u, row.expiry, row.strike, OptionType(row.option_type))
        if contract is None:
            continue
        changed = False
        for field, value in (
            ("tradingsymbol", contract.tradingsymbol),
            ("exchange", contract.exchange),
            ("lot_size", contract.lot_size),
            ("tick_size", contract.tick_size),
        ):
            if value and getattr(row, field) != value:
                setattr(row, field, value)
                changed = True
        synced += changed

    session.flush()
    log.info("instruments: %d retired, %d updated from kite dump", retired, synced)
    return {"retired": retired, "updated": synced}


def instrument_ids(session: Session, keys: list[str]) -> dict[str, int]:
    """{instrument_key: instruments.id} for the keys that have a row."""
    wanted = {k for k in keys if k}
    if not wanted:
        return {}
    rows = session.execute(
        select(Instrument.instrument_key, Instrument.id).where(
            Instrument.instrument_key.in_(wanted)
        )
    )
    return dict(rows.tuples().all())
