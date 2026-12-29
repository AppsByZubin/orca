"""Trades held to expiry are settled at the index close, and the P&L report
adds up over them. Regression: an expired SENSEX trade stayed in Positions."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import pytest

from orca.analytics.charges import expiry_charges
from orca.config import get_settings, get_universe
from orca.domain import Side, TradeStatus
from orca.feeds.mock import MockProvider
from orca.models import ChainSnapshot, DailyLedger, Trade, TradeLeg
from orca.services import accounts
from orca.services.market_data import MarketDataService
from orca.services.reports import pnl_report
from orca.services.settlement import is_due, settle_expired
from orca.services.tracker import Tracker

EXPIRY = date(2026, 12, 24)
IST = get_universe().market.tz


def ist(d: date, hh: int, mm: int) -> datetime:
    return datetime.combine(d, time(hh, mm), tzinfo=IST).astimezone(UTC)


NOW = ist(EXPIRY + timedelta(days=5), 11, 0)


class Feed(MockProvider):
    """Index closes we control."""

    def __init__(self, closes=None, spot=0.0):
        super().__init__()
        self.closes, self.spot = closes or [], spot

    def get_daily_closes(self, underlying, days=60):
        return self.closes

    def get_spot(self, underlying):
        return self.spot


def _trade(session, expiry=EXPIRY) -> Trade:
    """Short 85000 CE @ 200, long 85500 CE @ 80, 20 lots-units each."""
    trade = Trade(
        underlying="SENSEX",
        expiry=expiry,
        status=TradeStatus.OPEN.value,
        lot_size=20,
        account_id=accounts.ensure_account(session, "paper").id,
        entry_ts=ist(expiry, 10, 0),
        entry_credit=2400.0,
        charges=50.0,
        realized_pnl=0.0,
        unrealized_pnl=999.0,
    )
    for side, strike, price in [("SELL", 85000, 200.0), ("BUY", 85500, 80.0)]:
        trade.legs.append(
            TradeLeg(
                strike=strike,
                option_type="CE",
                side=side,
                quantity=20,
                lot_size=20,
                status="OPEN",
                entry_price=price,
                realized_pnl=0.0,
                unrealized_pnl=0.0,
            )
        )
    session.add(trade)
    session.flush()
    return trade


def _settle(session, feed, now=NOW):
    return settle_expired(session, MarketDataService(feed), now=now)


def test_settles_at_intrinsic_value(session):
    trade = _trade(session)
    result = _settle(session, Feed([(EXPIRY, 85600.0)]))

    assert result.settled == [trade.id]
    assert (trade.status, trade.exit_reason) == ("CLOSED", "EXPIRY")
    assert trade.exit_ts == ist(EXPIRY, 15, 30)
    assert trade.exit_spot == 85600.0
    assert [leg.exit_price for leg in trade.legs] == [600.0, 100.0]
    assert trade.realized_pnl == pytest.approx((200 - 600) * 20 + (100 - 80) * 20)
    # Brokerage + GST per leg; STT only on the exercised long.
    assert trade.charges == pytest.approx(50 + 2 * 23.6 + 100 * 20 * 0.0015)
    assert trade.unrealized_pnl == 0
    assert _settle(session, Feed([(EXPIRY, 85600.0)])).settled == []


def test_worthless_expiry_keeps_the_premium(session):
    trade = _trade(session)
    _settle(session, Feed([(EXPIRY, 84000.0)]))
    assert [leg.exit_price for leg in trade.legs] == [0.0, 0.0]
    assert trade.realized_pnl == pytest.approx(2400.0)
    assert expiry_charges(0.0, 20, Side.BUY).stt == 0


def test_late_settlement_books_to_the_expiry_date(session):
    trade = _trade(session)
    later = accounts.ledger_for(session, trade.account_id, EXPIRY + timedelta(days=1))
    _settle(session, Feed([(EXPIRY, 84000.0)]))

    row = session.get(DailyLedger, (trade.account_id, EXPIRY))
    assert (row.realized_pnl, row.trades_closed) == (2400.0, 1)
    assert later.realized_pnl == 0
    assert later.opening_capital == pytest.approx(2400.0 - 47.2)


def test_due_only_after_the_close(session):
    trade = _trade(session)
    assert not is_due(trade, ist(EXPIRY, 15, 29))
    assert not is_due(trade, ist(EXPIRY, 15, 44))
    assert is_due(trade, ist(EXPIRY, 15, 45))


def test_expiry_day_uses_the_closing_spot(session):
    trade = _trade(session)
    _settle(session, Feed(spot=85100.0), now=ist(EXPIRY, 15, 50))
    assert trade.exit_spot == 85100.0


def test_never_settles_on_simulated_or_midday_prices(session, monkeypatch):
    trade = _trade(session)
    monkeypatch.setattr(get_settings(), "feed_provider", "upstox")  # the mock is a stand-in

    def snapshot(hh, mm, spot, source="upstox"):
        session.add(
            ChainSnapshot(
                underlying="SENSEX", expiry=EXPIRY, ts=ist(EXPIRY, hh, mm), spot=spot, source=source
            )
        )
        session.flush()

    snapshot(12, 0, 83000.0)
    snapshot(15, 28, 70000.0, source="mock")
    result = _settle(session, Feed([(EXPIRY, 85600.0)]))
    assert (result.settled, result.waiting) == ([], [trade.id])
    assert trade.status == "OPEN"

    snapshot(15, 27, 84900.0)
    assert _settle(session, Feed()).settled == [trade.id]
    assert trade.exit_spot == 84900.0


def test_tracker_leaves_expired_trades_alone(session, feed):
    trade = _trade(session, expiry=accounts.trading_date() - timedelta(days=1))
    tracker = Tracker(market=MarketDataService(feed))
    assert tracker.track_all(session) == []
    assert [a["code"] for a in tracker.track(session, trade).alerts] == ["not_marked"]
    assert trade.unrealized_pnl == 999.0


# -- report -------------------------------------------------------------------
def _closed(session, day, gross, charges=10.0, underlying="NIFTY", account="paper", at=(15, 0)):
    session.add(
        Trade(
            underlying=underlying,
            expiry=day,
            strategy_id="condor",
            status="CLOSED",
            exit_reason="TARGET",
            account_id=accounts.ensure_account(session, account).id,
            exit_ts=ist(day, *at),
            realized_pnl=gross,
            unrealized_pnl=0.0,
            charges=charges,
        )
    )
    session.flush()


def test_report_totals_reconcile(session):
    d = date(2026, 12, 1)
    _closed(session, d, 1000)
    _closed(session, d + timedelta(days=1), -510, underlying="SENSEX")
    _closed(session, d + timedelta(days=1), 5)  # a gross win that charges turn into a loss
    _closed(session, d + timedelta(days=2), 300, account="kite")
    _trade(session)

    r = pnl_report(session)
    s = r["summary"]
    assert (s["trades"], s["wins"], s["losses"]) == (4, 2, 2)
    assert (s["gross"], s["charges"], s["net"]) == (795, 40, 755)
    assert s["max_drawdown"] == 525
    assert s["profit_factor"] == round((990 + 290) / 525, 2)
    for view in ("daily", "by_underlying", "by_strategy", "by_exit_reason", "trades"):
        assert sum(row["net"] for row in r[view]) == pytest.approx(s["net"]), view
    assert [day["cumulative"] for day in r["daily"]] == [990, 465, 755]
    assert (r["open"]["trades"], r["open"]["unrealized"]) == (1, 999.0)
    assert pnl_report(session, account="kite")["summary"]["net"] == 290
    assert pnl_report(session, underlying="sensex")["summary"]["net"] == -520


def test_report_period_is_ist_and_inclusive(session):
    d = date(2026, 12, 2)
    _closed(session, d, 100, at=(0, 30))  # still 1 Dec in UTC
    _closed(session, d, 200, at=(23, 30))
    _closed(session, d + timedelta(days=1), 400, at=(0, 30))
    session.expire_all()  # read back as stored
    r = pnl_report(session, start=d, end=d)
    assert r["summary"]["gross"] == 300
    assert [day["date"] for day in r["daily"]] == ["2026-12-02"]


def test_empty_report(session):
    s = pnl_report(session)["summary"]
    assert (s["trades"], s["net"], s["win_rate"], s["max_drawdown"]) == (0, 0, None, 0)
