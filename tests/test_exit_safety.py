"""Exit rules must only fire on prices that can be trusted.

Regression for a stop-loss that fired at 03:30 IST: the Upstox token expired,
the mock feed stood in, its made-up spot marked an iron condor at -18k, the
tracker (running overnight) auto-exited, and the paper gateway "filled" every
leg at the 0.05 floor because the mock could not price the real instruments.
"""

from __future__ import annotations

import copy

import pytest
from sqlalchemy import func, select

from orca.domain import LegStatus, OrderStatus, TradeStatus
from orca.execution.base import OrderRequest
from orca.execution.paper import PaperGateway
from orca.feeds.mock import MockProvider
from orca.models import TradeSnapshot
from orca.services.market_data import MarketDataService
from orca.services.tracker import Tracker
from orca.services.trade_service import TradeService
from orca.strategies import get_template


def _open_condor(session, chain, nifty, feed):
    service = TradeService(gateway=PaperGateway(feed=feed))
    candidate = get_template("iron_condor")(
        chain, nifty, {"short_delta": [0.15], "wing_width_strikes": [4], "_defaults": {}}, 1
    )[0]
    trade = service.create_from_candidate(session, candidate, lots=1, auto_exit=True)
    service.enter(session, trade)
    assert trade.status == TradeStatus.OPEN.value
    return service, trade


def _blown_out(chain, spot_factor: float = 1.0):
    """The same chain with every premium x10 - far through any stop-loss."""
    moved = copy.deepcopy(chain)
    moved.spot = round(chain.spot * spot_factor, 2)
    for option in moved.options:
        option.ltp = round(option.ltp * 10, 2)
    return moved


def _snapshots(session, trade) -> int:
    return session.scalar(
        select(func.count()).select_from(TradeSnapshot).where(TradeSnapshot.trade_id == trade.id)
    )


@pytest.fixture
def upstox_without_token(monkeypatch):
    """Upstox configured, no usable token: the mock is a fallback."""
    from orca.config import get_settings
    from orca.feeds import reset_feed

    monkeypatch.setattr(get_settings(), "feed_provider", "upstox")
    monkeypatch.setattr("orca.services.broker_tokens.current_token", lambda _broker: "")
    reset_feed()
    yield
    reset_feed()


# -- scheduler --------------------------------------------------------------
def test_tracker_job_skips_when_market_closed(monkeypatch) -> None:
    from orca.jobs import scheduler

    monkeypatch.setattr(scheduler, "is_market_open", lambda: False)

    def boom(*_a, **_k):
        raise AssertionError("track_all must not run while the market is closed")

    monkeypatch.setattr(scheduler.Tracker, "track_all", boom)
    assert scheduler.tracker_job() is scheduler.SKIPPED


def test_tracker_job_skips_on_fallback_mock(upstox_without_token, monkeypatch) -> None:
    from orca.jobs import scheduler

    monkeypatch.setattr(scheduler, "is_market_open", lambda: True)

    def boom(*_a, **_k):
        raise AssertionError("track_all must not run on the fallback mock")

    monkeypatch.setattr(scheduler.Tracker, "track_all", boom)
    assert scheduler.tracker_job() is scheduler.SKIPPED


# -- tracker ----------------------------------------------------------------
def test_tracker_refuses_simulated_prices(session, chain, nifty, feed, monkeypatch) -> None:
    service, trade = _open_condor(session, chain, nifty, feed)
    from orca.config import get_settings

    monkeypatch.setattr(get_settings(), "feed_provider", "upstox")  # mock is now a stand-in
    tracker = Tracker(
        market=MarketDataService(feed=MockProvider()), trades=service, market_open=lambda: True
    )

    result = tracker.track(session, trade, _blown_out(chain))

    assert [a["code"] for a in result.alerts] == ["not_marked"]
    assert trade.status == TradeStatus.OPEN.value
    assert all(leg.status == LegStatus.OPEN.value for leg in trade.legs)
    assert _snapshots(session, trade) == 0
    assert trade.max_loss_seen == 0


def test_tracker_refuses_implausible_spot_jump(session, chain, nifty, feed) -> None:
    service, trade = _open_condor(session, chain, nifty, feed)
    tracker = Tracker(trades=service, market_open=lambda: True)

    tracker.track(session, trade, chain)  # a good mark to compare against
    assert _snapshots(session, trade) == 1
    worst = trade.max_loss_seen

    result = tracker.track(session, trade, _blown_out(chain, spot_factor=0.97))

    assert [a["code"] for a in result.alerts] == ["not_marked"]
    assert "bad print" in result.alerts[0]["message"]
    assert trade.status == TradeStatus.OPEN.value
    assert _snapshots(session, trade) == 1
    assert trade.max_loss_seen == worst


def test_small_spot_move_is_still_marked(session, chain, nifty, feed) -> None:
    service, trade = _open_condor(session, chain, nifty, feed)
    tracker = Tracker(trades=service, market_open=lambda: True)

    tracker.track(session, trade, chain)
    moved = copy.deepcopy(chain)
    moved.spot = round(chain.spot * 1.005, 2)
    result = tracker.track(session, trade, moved)

    assert not any(a["code"] == "not_marked" for a in result.alerts)
    assert _snapshots(session, trade) == 2


def test_stop_outside_market_hours_alerts_but_does_not_exit(session, chain, nifty, feed) -> None:
    service, trade = _open_condor(session, chain, nifty, feed)
    tracker = Tracker(trades=service, market_open=lambda: False)

    result = tracker.track(session, trade, _blown_out(chain))

    codes = {a["code"] for a in result.alerts}
    assert {"stop", "exit_deferred"} <= codes
    assert trade.status == TradeStatus.OPEN.value
    assert all(leg.status == LegStatus.OPEN.value for leg in trade.legs)


def test_stop_in_market_hours_still_exits(session, chain, nifty, feed) -> None:
    service, trade = _open_condor(session, chain, nifty, feed)
    tracker = Tracker(trades=service, market_open=lambda: True)

    result = tracker.track(session, trade, _blown_out(chain))

    assert any(a["code"] == "stop" for a in result.alerts)
    assert trade.status == TradeStatus.CLOSED.value


# -- paper gateway / mock feed ------------------------------------------------
def test_mock_gives_no_quote_for_real_instrument_keys() -> None:
    quotes = MockProvider().get_quotes(["NSE_FO|58557"])
    assert quotes == {}


def test_paper_rejects_order_with_no_price() -> None:
    gateway = PaperGateway(feed=MockProvider())
    result = gateway.place_order(
        OrderRequest(
            tradingsymbol="NIFTY26D2225350PE",
            exchange="NFO",
            transaction_type="BUY",
            quantity=75,
            order_type="MARKET",
            product="NRML",
            instrument_key="NSE_FO|58557",
        )
    )
    assert not result.ok
    assert result.status == OrderStatus.REJECTED
    assert result.average_price is None


def test_exit_without_prices_leaves_trade_open(session, chain, nifty, feed) -> None:
    service, trade = _open_condor(session, chain, nifty, feed)

    class NoQuotes:
        def get_quotes(self, keys):
            return {}

    service.gateway = PaperGateway(feed=NoQuotes())
    service.exit_trade(session, trade, reason="stop")

    assert trade.status == TradeStatus.OPEN.value
    assert all(leg.status == LegStatus.OPEN.value for leg in trade.legs)
    assert all(leg.exit_price is None for leg in trade.legs)
    assert any((e.payload or {}).get("code") == "exit_incomplete" for e in trade.events)
