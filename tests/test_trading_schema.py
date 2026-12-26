"""Trade-book tables: accounts + daily ledger, trade events, order ids/fills,
runtime controls, job runs, and the in-place upgrade of a pre-accounts DB."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from orca.domain import ExitReason, TradeStatus
from orca.execution.paper import PaperGateway
from orca.models import (
    Account,
    BrokerOrder,
    DailyLedger,
    Instrument,
    JobRun,
    RuntimeControl,
    Trade,
    TradeEvent,
)
from orca.services import accounts
from orca.services.market_data import MarketDataService
from orca.services.risk import check_candidate, day_loss_breached
from orca.services.tracker import Tracker
from orca.services.trade_service import EntryBlocked, TradeService
from orca.strategies import get_template


def _candidate(chain, nifty):
    return get_template("iron_condor")(
        chain, nifty, {"short_delta": [0.15], "wing_width_strikes": [4], "_defaults": {}}, 1
    )[0]


@pytest.fixture
def service(feed):
    return TradeService(gateway=PaperGateway(feed=feed))


@pytest.fixture
def entered(session, service, chain, nifty, feed):
    MarketDataService(feed).persist_chain(session, chain)  # instruments rows
    trade = service.create_from_candidate(session, _candidate(chain, nifty), lots=1)
    service.enter(session, trade)
    return trade


# -- accounts / ledger -----------------------------------------------------------
def test_trade_books_to_gateway_account_and_links_instruments(session, entered):
    account = session.get(Account, entered.account_id)
    assert (account.name, account.broker, account.mode) == ("paper", "paper", "paper")
    assert all(leg.instrument_id for leg in entered.legs)
    keys = {session.get(Instrument, leg.instrument_id).instrument_key for leg in entered.legs}
    assert keys == {leg.instrument_key for leg in entered.legs}


def test_ledger_follows_entry_and_exit(session, service, entered):
    row = accounts.ledger_for(session, entered.account_id)
    assert row.trades_opened == 1
    assert row.charges == pytest.approx(entered.charges)

    service.exit_trade(session, entered, reason="manual")
    assert entered.status == TradeStatus.CLOSED.value
    assert entered.exit_reason == ExitReason.MANUAL.value
    assert row.trades_closed == 1
    assert row.realized_pnl == pytest.approx(entered.realized_pnl)
    assert row.charges == pytest.approx(entered.charges)  # entry + exit charges
    assert accounts.day_mtm(session, entered.account_id) == pytest.approx(entered.total_pnl)


def test_day_loss_reads_the_ledger(session, entered, monkeypatch):
    from orca.config import get_settings

    row = accounts.ledger_for(session, entered.account_id)
    row.realized_pnl = -20_000.0
    monkeypatch.setattr(get_settings(), "max_day_loss", 15_000.0)
    breached, pnl = day_loss_breached(session, entered.account_id)
    assert breached and pnl <= -20_000.0


def test_tracker_widens_the_days_mtm_range(session, service, entered, chain):
    Tracker(trades=service).track_all(session)
    row = session.get(DailyLedger, (entered.account_id, accounts.trading_date()))
    mtm = accounts.day_mtm(session, entered.account_id)
    assert row.trough_mtm <= mtm <= row.peak_mtm


# -- events ---------------------------------------------------------------------
def test_events_replace_the_alerts_list(session, service, entered):
    service.exit_trade(session, entered, reason="demo")
    kinds = [e.kind for e in entered.events]
    assert kinds[0] == "ENTERED"
    assert kinds.count("LEG_EXITED") == 4
    assert kinds[-1] == "EXITED"
    assert entered.alerts[-1]["code"] == "closed"
    assert set(entered.alerts[-1]) == {"level", "code", "message", "ts"}


def test_persisting_alert_is_not_relogged_every_tick(session, service, entered, chain):
    tracker = Tracker(trades=service)
    entered.target_amount = -1e9  # "target hit" on every tick; auto_exit is off
    tracker.track(session, entered, chain)
    tracker.track(session, entered, chain)
    hits = [e for e in entered.events if e.kind == "TARGET_HIT"]
    assert len(hits) == 1


def test_auto_exit_records_the_exit_reason(session, service, entered, chain):
    entered.auto_exit = True
    entered.stop_loss_amount = 0.0001  # any loss at all - the entry slippage is one
    entered.target_amount = None
    Tracker(trades=service, market_open=lambda: True).track(session, entered, chain)
    assert entered.status == TradeStatus.CLOSED.value
    assert entered.exit_reason == ExitReason.STOP.value
    assert any(e.kind == "SL_HIT" for e in entered.events)


# -- orders -----------------------------------------------------------------------
def test_orders_carry_client_id_tag_and_fills(entered):
    for order in entered.orders:
        assert order.client_order_id and order.tag == f"orca-{entered.id}"
        assert len(order.fills) == 1
        fill = order.fills[0]
        assert (fill.qty, fill.price) == (order.filled_quantity, order.average_price)
    assert len({o.client_order_id for o in entered.orders}) == len(entered.orders)


def test_broker_order_id_is_unique_per_gateway(session, entered):
    first = entered.orders[0]
    session.add(
        BrokerOrder(trade_id=entered.id, gateway="paper", broker_order_id=first.broker_order_id)
    )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_paper_ids_differ_across_gateway_instances(feed):
    from orca.execution import OrderRequest

    req = OrderRequest(
        tradingsymbol="X", exchange="NFO", transaction_type="SELL", quantity=1, price=10
    )
    a = PaperGateway(feed=feed).place_order(req).order_id
    b = PaperGateway(feed=feed).place_order(req).order_id
    assert a != b


@pytest.mark.parametrize(
    ("model", "field", "value"),
    [(Trade, "exit_reason", "BORED"), (BrokerOrder, "purpose", "HOPE")],
)
def test_vocabularies_are_checked(session, entered, model, field, value):
    row = entered if model is Trade else entered.orders[0]
    setattr(row, field, value)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


# -- runtime controls ---------------------------------------------------------------
def test_kill_switch_blocks_entry(session, service, chain, nifty):
    session.add(
        RuntimeControl(scope="underlying", scope_key="NIFTY", kill_enabled=True, reason="news")
    )
    session.flush()
    candidate = _candidate(chain, nifty)
    assert any(
        "kill switch on underlying NIFTY" in p for p in check_candidate(session, candidate, 1)
    )

    trade = service.create_from_candidate(session, candidate, lots=1)
    with pytest.raises(EntryBlocked, match="news"):
        service.enter(session, trade)
    assert trade.status == TradeStatus.DRAFT.value
    assert not trade.orders
    assert trade.alerts[-1]["code"] == "blocked"


def test_unrelated_or_cleared_control_does_not_block(session, service, chain, nifty):
    session.add_all(
        [
            RuntimeControl(scope="underlying", scope_key="SENSEX", block_new_orders=True),
            RuntimeControl(scope="global", scope_key="*", kill_enabled=False),
        ]
    )
    session.flush()
    trade = service.create_from_candidate(session, _candidate(chain, nifty), lots=1)
    service.enter(session, trade)
    assert trade.status == TradeStatus.OPEN.value


def test_control_scope_is_checked(session):
    session.add(RuntimeControl(scope="planet", scope_key="earth"))
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


# -- job runs -----------------------------------------------------------------------
def test_job_runs_keep_work_and_failures_not_idle_ticks(monkeypatch, session):
    from orca.jobs import scheduler

    engine = session.get_bind()

    from contextlib import contextmanager

    @contextmanager
    def scope():
        s = Session(bind=engine)
        try:
            yield s
            s.commit()
        finally:
            s.close()

    monkeypatch.setattr(scheduler, "session_scope", scope)

    def boom():
        raise RuntimeError("feed down")

    scheduler.recorded("idle", lambda: scheduler.SKIPPED)()
    scheduler.recorded("work", lambda: "3 snapshot(s)")()
    scheduler.recorded("fail", boom)()

    runs = {r.job_id: r for r in session.scalars(select(JobRun))}
    assert set(runs) == {"work", "fail"}
    assert runs["work"].ok and runs["work"].message == "3 snapshot(s)"
    assert not runs["fail"].ok and "feed down" in runs["fail"].message


# -- upgrade of an existing database --------------------------------------------------
LEGACY_DDL = """
CREATE TABLE trades (
    id INTEGER NOT NULL PRIMARY KEY, underlying VARCHAR(32) NOT NULL, expiry DATE NOT NULL,
    strategy_id VARCHAR(48) NOT NULL, template VARCHAR(48) NOT NULL, status VARCHAR(16) NOT NULL,
    signal_id INTEGER, lots INTEGER NOT NULL, lot_size INTEGER NOT NULL, entry_ts DATETIME,
    exit_ts DATETIME, entry_spot FLOAT, exit_spot FLOAT, entry_credit FLOAT NOT NULL,
    realized_pnl FLOAT NOT NULL, unrealized_pnl FLOAT NOT NULL, charges FLOAT NOT NULL,
    margin_blocked FLOAT, stop_loss_amount FLOAT, target_amount FLOAT,
    trail_to_breakeven BOOLEAN NOT NULL, auto_exit BOOLEAN NOT NULL,
    max_profit_seen FLOAT NOT NULL, max_loss_seen FLOAT NOT NULL, net_delta FLOAT,
    net_gamma FLOAT, net_theta FLOAT, net_vega FLOAT, last_tracked_at DATETIME,
    alerts JSON NOT NULL, notes TEXT, meta JSON NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
);
CREATE INDEX ix_trades_status ON trades (status);
CREATE TABLE trade_legs (
    id INTEGER NOT NULL PRIMARY KEY,
    trade_id INTEGER NOT NULL REFERENCES trades (id) ON DELETE CASCADE,
    instrument_key VARCHAR(64) NOT NULL, tradingsymbol VARCHAR(64) NOT NULL,
    exchange VARCHAR(8) NOT NULL, strike FLOAT NOT NULL, option_type VARCHAR(2) NOT NULL,
    side VARCHAR(4) NOT NULL, lots INTEGER NOT NULL, lot_size INTEGER NOT NULL,
    quantity INTEGER NOT NULL, status VARCHAR(12) NOT NULL, entry_price FLOAT,
    exit_price FLOAT, ltp FLOAT, realized_pnl FLOAT NOT NULL, unrealized_pnl FLOAT NOT NULL,
    iv FLOAT, delta FLOAT, gamma FLOAT, theta FLOAT, vega FLOAT, entry_ts DATETIME,
    exit_ts DATETIME, created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
);
CREATE TABLE broker_orders (
    id INTEGER NOT NULL PRIMARY KEY,
    trade_id INTEGER REFERENCES trades (id) ON DELETE CASCADE,
    leg_id INTEGER REFERENCES trade_legs (id) ON DELETE CASCADE,
    gateway VARCHAR(16) NOT NULL, broker_order_id VARCHAR(64),
    tradingsymbol VARCHAR(64) NOT NULL, exchange VARCHAR(8) NOT NULL,
    transaction_type VARCHAR(4) NOT NULL, product VARCHAR(8) NOT NULL,
    order_type VARCHAR(8) NOT NULL, quantity INTEGER NOT NULL, price FLOAT,
    filled_quantity INTEGER NOT NULL, average_price FLOAT, status VARCHAR(16) NOT NULL,
    message TEXT, placed_at DATETIME NOT NULL, purpose VARCHAR(12) NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
);
CREATE INDEX ix_broker_orders_broker_order_id ON broker_orders (broker_order_id);
"""


def test_upgrade_moves_legacy_trade_book_onto_accounts_and_events(tmp_path):
    from orca import models  # noqa: F401
    from orca.migrations import upgrade
    from orca.models.base import Base

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    alerts = [
        {
            "level": "warn",
            "code": "delta_breach",
            "message": "net delta",
            "ts": "2026-11-08T05:00:00+00:00",
        },
        {
            "level": "info",
            "code": "closed",
            "message": "closed (demo) P&L -18",
            "ts": "2026-11-08T06:00:00+00:00",
        },
    ]
    with engine.begin() as conn:
        for stmt in LEGACY_DDL.strip().split(";"):
            if stmt.strip():
                conn.execute(text(stmt))
        conn.execute(
            text(
                "INSERT INTO trades (id, underlying, expiry, strategy_id, template, status, lots, "
                "lot_size, entry_credit, realized_pnl, unrealized_pnl, charges, "
                "trail_to_breakeven, auto_exit, max_profit_seen, max_loss_seen, alerts, meta) "
                "VALUES (1, 'NIFTY', '2026-11-11', 'x', 'iron_condor', 'CLOSED', 1, 75, 100, -10, "
                "0, 8, 0, 0, 0, -20, :alerts, '{}')"
            ),
            {"alerts": json.dumps(alerts)},
        )
        conn.execute(
            text(
                "INSERT INTO trade_legs (id, trade_id, instrument_key, tradingsymbol, exchange, "
                "strike, option_type, side, lots, lot_size, quantity, status, realized_pnl, "
                "unrealized_pnl) VALUES (1, 1, 'NSE_FO|1', 'S', 'NFO', 25000, 'CE', 'SELL', 1, "
                "75, 75, 'CLOSED', -10, 0)"
            )
        )
        for oid in (1, 2):  # same paper id twice: the old counter restarted
            conn.execute(
                text(
                    "INSERT INTO broker_orders (id, trade_id, leg_id, gateway, broker_order_id, "
                    "tradingsymbol, exchange, transaction_type, product, order_type, quantity, "
                    "filled_quantity, status, placed_at, purpose) VALUES (:id, 1, 1, 'paper', "
                    "'PAPER-20261108-00001', 'S', 'NFO', 'SELL', 'NRML', 'MARKET', 75, 75, "
                    "'COMPLETE', '2026-11-08 05:00:00', 'ENTRY')"
                ),
                {"id": oid},
            )

    Base.metadata.create_all(engine)
    with engine.begin() as conn:  # an instrument the leg can be linked to
        conn.execute(
            text(
                "INSERT INTO instruments (instrument_key, tradingsymbol, exchange, underlying, "
                "option_type, lot_size, tick_size, is_active) "
                "VALUES ('NSE_FO|1', 'S', 'NFO', 'NIFTY', 'CE', 75, 0.05, 0)"
            )
        )
    upgrade(engine)
    upgrade(engine)  # idempotent

    insp = inspect(engine)
    assert "alerts" not in {c["name"] for c in insp.get_columns("trades")}
    indexes = {i["name"] for i in insp.get_indexes("broker_orders")}
    assert {"uq_broker_orders_gateway_order", "uq_broker_orders_client_order_id"} <= indexes
    assert list(tmp_path.glob("legacy.db.pre-trading-*.bak"))

    with Session(engine) as s:
        trade = s.get(Trade, 1)
        assert s.get(Account, trade.account_id).name == "paper"
        assert trade.exit_reason == "MANUAL"
        assert [e.kind for e in trade.events] == ["ALERT", "EXITED"]
        assert [a["code"] for a in trade.alerts] == ["delta_breach", "closed"]
        assert trade.legs[0].instrument_id is not None
        ids = [o.broker_order_id for o in s.scalars(select(BrokerOrder).order_by(BrokerOrder.id))]
        assert ids == ["PAPER-20261108-00001", "PAPER-20261108-00001#2"]
        assert s.scalar(select(func.count()).select_from(TradeEvent)) == 2
