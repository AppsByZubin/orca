"""instruments table: chain capture upserts, round-trip, daily refresh, and the
in-place upgrade of an option_quotes table in the pre-instruments layout."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.exc import IntegrityError

from orca.ml.dataset import load_snapshots
from orca.models import ChainSnapshot as ChainSnapshotRow
from orca.models import Instrument, OptionQuoteRow
from orca.services.instruments import refresh_instruments
from orca.services.market_data import MarketDataService


def test_capture_creates_one_instrument_per_contract(session, feed, chain, nifty):
    svc = MarketDataService(feed)
    first = svc.persist_chain(session, chain)
    n = session.scalar(select(func.count()).select_from(Instrument))
    assert n == len(chain.options) == len(first.quotes)

    # A second capture of the same contracts reuses the rows.
    later = feed.get_option_chain(nifty, chain.expiry)
    later.ts = chain.ts + timedelta(minutes=4)
    svc.persist_chain(session, later)
    assert session.scalar(select(func.count()).select_from(Instrument)) == n
    assert session.scalar(select(func.count()).select_from(OptionQuoteRow)) == 2 * n

    inst = session.scalars(select(Instrument)).first()
    assert inst.underlying == "NIFTY"
    assert inst.expiry == chain.expiry
    assert inst.exchange == nifty.option_exchange
    assert inst.lot_size == nifty.lot_size
    assert inst.is_active


def test_round_trip_through_load_snapshots(session, feed, chain):
    MarketDataService(feed).persist_chain(session, chain)
    session.commit()
    (loaded,) = load_snapshots(session)
    want = {
        (o.instrument_key, o.strike, o.option_type, o.tradingsymbol, o.ltp) for o in chain.options
    }
    got = {
        (o.instrument_key, o.strike, o.option_type, o.tradingsymbol, o.ltp) for o in loaded.options
    }
    assert got == want


def test_snapshot_is_unique_per_underlying_expiry_ts(session, feed, chain):
    svc = MarketDataService(feed)
    svc.persist_chain(session, chain)
    session.commit()
    dup = ChainSnapshotRow(
        underlying=chain.underlying, expiry=chain.expiry, ts=chain.ts, spot=chain.spot
    )
    session.add(dup)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_option_type_is_checked(session):
    session.add(
        Instrument(instrument_key="X|1", underlying="NIFTY", option_type="XX", expiry=date.today())
    )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_refresh_retires_expired_contracts(session):
    today = date(2026, 12, 16)
    session.add_all(
        [
            Instrument(
                instrument_key="A",
                underlying="NIFTY",
                option_type="CE",
                expiry=today - timedelta(days=1),
                strike=25000,
            ),
            Instrument(
                instrument_key="B", underlying="NIFTY", option_type="PE", expiry=today, strike=25000
            ),
        ]
    )
    session.flush()
    result = refresh_instruments(session, today=today)  # kite dump is offline in tests
    assert result["retired"] == 1
    active = {i.instrument_key: i.is_active for i in session.scalars(select(Instrument))}
    assert active == {"A": False, "B": True}


LEGACY_DDL = """
CREATE TABLE chain_snapshots (
    id INTEGER PRIMARY KEY, underlying VARCHAR(32), expiry DATE, ts DATETIME,
    spot FLOAT, futures_price FLOAT, atm_iv FLOAT, dte INTEGER, source VARCHAR(16),
    created_at DATETIME, updated_at DATETIME
);
CREATE TABLE option_quotes (
    id INTEGER PRIMARY KEY,
    snapshot_id INTEGER REFERENCES chain_snapshots(id) ON DELETE CASCADE,
    instrument_key VARCHAR(64), tradingsymbol VARCHAR(64), strike FLOAT,
    option_type VARCHAR(2), ltp FLOAT, bid FLOAT, ask FLOAT, volume INTEGER,
    oi INTEGER, oi_change INTEGER, iv FLOAT, delta FLOAT, gamma FLOAT,
    theta FLOAT, vega FLOAT
);
CREATE INDEX ix_option_quotes_snapshot_id ON option_quotes (snapshot_id);
CREATE INDEX ix_option_quotes_strike ON option_quotes (strike);
"""


def test_upgrade_moves_legacy_quotes_onto_instruments(tmp_path):
    from orca import models  # noqa: F401
    from orca.migrations import upgrade
    from orca.models.base import Base

    db = tmp_path / "legacy.db"
    engine = create_engine(f"sqlite:///{db}")
    with engine.begin() as conn:
        for stmt in LEGACY_DDL.strip().split(";"):
            if stmt.strip():
                conn.execute(text(stmt))
        conn.execute(
            text(
                "INSERT INTO chain_snapshots (id, underlying, expiry, ts, spot, dte, source) "
                "VALUES "
                "(1, 'NIFTY', '2026-12-22', '2026-12-15 04:00:00', 25900, 7, 'upstox'),"
                "(2, 'NIFTY', '2026-12-22', '2026-12-15 04:04:00', 25910, 7, 'upstox')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO option_quotes (snapshot_id, instrument_key, tradingsymbol, strike, "
                "option_type, ltp, oi) VALUES "
                "(1, 'NSE_FO|1', 'NIFTY26D2225900CE', 25900, 'CE', 100, 10),"
                "(1, 'NSE_FO|2', 'NIFTY26D2225900PE', 25900, 'PE', 90, 20),"
                "(1, '', '', 26000, 'CE', 50, 5),"  # no key: cannot be kept
                "(2, 'NSE_FO|1', 'NIFTY26D2225900CE', 25900, 'CE', 101, 11)"
            )
        )

    Base.metadata.create_all(engine)  # what init_db does first: adds instruments
    upgrade(engine)
    upgrade(engine)  # second run is a no-op

    insp = inspect(engine)
    cols = {c["name"] for c in insp.get_columns("option_quotes")}
    assert "instrument_id" in cols and "instrument_key" not in cols
    assert not insp.has_table("option_quotes_legacy")
    assert "uq_chain_underlying_expiry_ts" in {
        i["name"] for i in insp.get_indexes("chain_snapshots")
    }
    assert list(tmp_path.glob("legacy.db.pre-instruments-*.bak"))

    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT q.snapshot_id, i.instrument_key, i.tradingsymbol, i.strike, i.option_type, "
                "i.exchange, i.lot_size, q.ltp FROM option_quotes q JOIN instruments i "
                "ON i.id = q.instrument_id ORDER BY q.snapshot_id, i.instrument_key"
            )
        ).all()
    assert [tuple(r) for r in rows] == [
        (1, "NSE_FO|1", "NIFTY26D2225900CE", 25900, "CE", "NFO", 75, 100.0),
        (1, "NSE_FO|2", "NIFTY26D2225900PE", 25900, "PE", "NFO", 75, 90.0),
        (2, "NSE_FO|1", "NIFTY26D2225900CE", 25900, "CE", "NFO", 75, 101.0),
    ]
