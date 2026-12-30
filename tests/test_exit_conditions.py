"""Conditional exits: several per trade, on the underlying's LTP or on P&L,
for the whole trade or for chosen legs."""

from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from orca.domain import OptionType, OrderStatus, TradeStatus
from orca.execution.base import OrderGateway, OrderResult
from orca.execution.paper import PaperGateway
from orca.models import ExitCondition, Trade, utcnow
from orca.services import exit_conditions
from orca.services.exit_conditions import ConditionError
from orca.services.tracker import Tracker
from orca.services.trade_service import TradeService
from orca.strategies import get_template
from orca.web.app import create_app


@pytest.fixture
def service(feed):
    return TradeService(gateway=PaperGateway(feed=feed))


@pytest.fixture
def trade(session, service, chain, nifty):
    """An open iron condor with auto_exit off and its own stop / target cleared."""
    candidate = get_template("iron_condor")(
        chain, nifty, {"short_delta": [0.15], "wing_width_strikes": [4], "_defaults": {}}, 1
    )[0]
    trade = service.create_from_candidate(session, candidate, lots=1)
    service.enter(session, trade)
    trade.stop_loss_amount = trade.target_amount = None
    session.commit()
    return trade


def _add(session, trade, kind, leg_ids=(), **levels) -> ExitCondition:
    spec = dict.fromkeys(exit_conditions.FIELDS) | levels | {"kind": kind, "leg_ids": list(leg_ids)}
    condition = exit_conditions.save(trade, spec)
    session.commit()
    return condition


def _legs(trade, option_type) -> list[int]:
    return [leg.id for leg in trade.legs if leg.option_type == option_type]


def _open(trade) -> set[int]:
    return {leg.id for leg in trade.open_legs}


def _track(session, service, trade, chain, market_open=True):
    return Tracker(trades=service, market_open=lambda: market_open).track(session, trade, chain)


def _scaled(chain, factor):
    moved = copy.deepcopy(chain)
    for option in moved.options:
        option.ltp = round(option.ltp * factor, 2)
    return moved


# -- asset LTP --------------------------------------------------------------
@pytest.mark.parametrize("side,offset", [("above", -1), ("above", 0), ("below", 1), ("below", 0)])
def test_ltp_level_squares_off_without_auto_exit(
    session, service, trade, chain, side, offset
) -> None:
    assert trade.auto_exit is False
    condition = _add(session, trade, "ASSET_LTP", **{side: chain.spot + offset})

    result = _track(session, service, trade, chain)

    assert result.action == "exit" and result.status == TradeStatus.CLOSED.value
    assert trade.exit_reason == "SPOT"
    assert condition.status == "TRIGGERED"
    assert f"at or {side}" in condition.trigger_note
    # Closed through exit_legs: the last mark must not be counted on top.
    assert trade.unrealized_pnl == 0
    assert trade.total_pnl == pytest.approx(trade.realized_pnl - trade.charges)


def test_level_not_reached_holds(session, service, trade, chain) -> None:
    condition = _add(session, trade, "ASSET_LTP", above=chain.spot + 1, below=chain.spot - 1)
    result = _track(session, service, trade, chain)
    assert result.action != "exit"
    assert condition.status == "ACTIVE"
    assert len(trade.open_legs) == 4


def test_each_side_of_a_condor_has_its_own_condition(session, service, trade, chain) -> None:
    calls, puts = _legs(trade, "CE"), _legs(trade, "PE")
    up = _add(session, trade, "ASSET_LTP", calls, above=chain.spot + 50)
    down = _add(session, trade, "ASSET_LTP", puts, below=chain.spot - 50)

    rally = copy.deepcopy(chain)
    rally.spot = chain.spot + 60
    _track(session, service, trade, rally)
    assert (up.status, down.status) == ("TRIGGERED", "ACTIVE")
    assert _open(trade) == set(puts)
    assert trade.status == TradeStatus.OPEN.value
    assert trade.unrealized_pnl == pytest.approx(
        sum(leg.unrealized_pnl for leg in trade.open_legs), abs=0.01
    )

    fall = copy.deepcopy(chain)
    fall.spot = chain.spot - 60
    _track(session, service, trade, fall)
    assert down.status == "TRIGGERED"
    assert trade.status == TradeStatus.CLOSED.value


# -- P&L --------------------------------------------------------------------
def test_trade_target_and_stop(session, service, trade, chain) -> None:
    pnl = _track(session, service, trade, chain).mtm
    assert pnl < 0  # slippage and charges
    condition = _add(session, trade, "PNL", target_amount=1_000_000, stop_loss_amount=-pnl + 1000)
    assert _track(session, service, trade, chain).action != "exit"

    _track(session, service, trade, _scaled(chain, 10))
    assert trade.exit_reason == "STOP"
    assert "reached stop" in condition.trigger_note


def test_leg_target_reads_only_those_legs(session, service, trade, chain) -> None:
    """Every premium decays: the sold call gains while the bought ones lose."""
    decayed = _scaled(chain, 0.2)
    short_call = next(lg for lg in trade.legs if lg.option_type == "CE" and lg.side == "SELL")
    gain = (
        short_call.entry_price - decayed.get(short_call.strike, OptionType.CE).ltp
    ) * short_call.quantity
    condition = _add(session, trade, "PNL", [short_call.id], target_amount=round(gain - 1, 2))

    _track(session, service, trade, chain)
    assert condition.status == "ACTIVE"
    _track(session, service, trade, decayed)
    assert condition.status == "TRIGGERED"
    assert _open(trade) == {leg.id for leg in trade.legs} - {short_call.id}


def test_pnl_is_not_read_while_a_leg_has_no_price(session, service, trade, chain) -> None:
    condition = _add(session, trade, "PNL", target_amount=1, stop_loss_amount=1)
    gap = _scaled(chain, 10)
    leg = trade.legs[0]
    gap.get(leg.strike, OptionType(leg.option_type)).ltp = 0.0
    _track(session, service, trade, gap)
    assert condition.status == "ACTIVE"
    assert len(trade.open_legs) == 4


# -- when it may act ----------------------------------------------------------
def test_market_closed_defers(session, service, trade, chain) -> None:
    condition = _add(session, trade, "ASSET_LTP", above=chain.spot)
    result = _track(session, service, trade, chain, market_open=False)
    assert {f"condition_{condition.id}", "exit_deferred"} <= {a["code"] for a in result.alerts}
    assert condition.status == "ACTIVE"
    assert len(trade.open_legs) == 4

    _track(session, service, trade, chain)
    assert trade.status == TradeStatus.CLOSED.value


def test_failed_leg_is_retried_after_the_level_is_left(session, service, trade, chain) -> None:
    condition = _add(session, trade, "ASSET_LTP", above=chain.spot)
    paper, stuck = service.gateway, trade.legs[0]

    class OneLegRejected(OrderGateway):
        name = "paper"

        def place_order(self, request):
            if request.tradingsymbol == stuck.tradingsymbol:
                return OrderResult(ok=False, status=OrderStatus.REJECTED, message="no")
            return paper.place_order(request)

        def get_order(self, order_id):
            return paper.get_order(order_id)

    service.gateway = OneLegRejected()
    _track(session, service, trade, chain)
    assert condition.status == "TRIGGERED"
    assert _open(trade) == {stuck.id}
    assert trade.status == TradeStatus.OPEN.value

    service.gateway = paper
    back = copy.deepcopy(chain)
    back.spot = chain.spot - 100
    result = _track(session, service, trade, back)
    assert "exit_incomplete" in {a["code"] for a in result.alerts}
    assert trade.status == TradeStatus.CLOSED.value
    assert trade.exit_reason == "SPOT"


def test_unconfirmed_exit_order_is_not_sent_again(session, service, trade, chain) -> None:
    """Kite accepts an order before it fills; a second one would double the exit."""
    sent = []

    class Unconfirmed(OrderGateway):
        name = "kite"

        def place_order(self, request):
            sent.append(request.tradingsymbol)
            return OrderResult(ok=True, order_id=str(len(sent)), status=OrderStatus.PENDING)

        def get_order(self, order_id):
            raise NotImplementedError

    _add(session, trade, "ASSET_LTP", above=chain.spot)
    service.gateway = Unconfirmed()
    for _ in range(3):
        _track(session, service, trade, chain)
        session.commit()
        session.expire_all()  # the scheduler uses a fresh session every tick
    assert len(sent) == 4
    assert len(trade.open_legs) == 4


def test_condition_fired_by_another_process_is_not_fired_twice(
    session, service, trade, chain
) -> None:
    condition = _add(session, trade, "ASSET_LTP", above=chain.spot)
    orders = len(trade.orders)
    session.execute(  # behind this session's back: `condition` still reads as active
        update(ExitCondition)
        .values(triggered_at=utcnow(), trigger_reason="SPOT")
        .execution_options(synchronize_session=False)
    )
    assert condition.triggered_at is None
    _track(session, service, trade, chain)
    session.expire_all()
    assert len(trade.orders) == orders
    assert len(trade.open_legs) == 4


# -- editing ------------------------------------------------------------------
def test_condition_lapses_when_its_legs_close(session, service, trade, chain) -> None:
    calls = _legs(trade, "CE")
    condition = _add(session, trade, "ASSET_LTP", calls, above=chain.spot + 50)
    service.exit_legs(session, trade, calls)
    assert condition.status == "LAPSED"
    with pytest.raises(ConditionError, match="not open legs"):
        _add(session, trade, "ASSET_LTP", calls, above=chain.spot + 50)


@pytest.fixture(scope="module")
def client():
    with TestClient(create_app()) as c:
        resp = c.post(
            "/api/session/login", json={"username": "Admin", "password": "passwordpassword"}
        )
        c.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
        yield c


def test_api_add_change_remove(client) -> None:
    signal = client.post(
        "/api/signals/scan", json={"symbols": ["NIFTY"], "lots": 1, "limit": 1}
    ).json()[0]
    trade = client.post("/api/trades/from-signal", json={"signal_id": signal["signal_id"]}).json()
    assert trade["exit_conditions"] == []
    url = f"/api/trades/{trade['id']}/exit-conditions"
    leg = trade["legs"][0]["id"]

    assert client.post(url, json={"kind": "ASSET_LTP", "above": 99_000}).status_code == 200
    body = client.post(
        url, json={"kind": "PNL", "target_amount": 5000, "stop_loss_amount": 3000, "leg_ids": [leg]}
    ).json()
    first, second = body["exit_conditions"]
    assert (first["above"], first["leg_ids"], first["status"]) == (99_000, [], "ACTIVE")
    assert (second["target_amount"], second["leg_ids"]) == (5000, [leg])

    changed = client.put(
        f"{url}/{first['id']}", json={"kind": "ASSET_LTP", "above": 98_000, "below": 10}
    ).json()["exit_conditions"][0]
    assert (changed["id"], changed["above"], changed["below"]) == (first["id"], 98_000, 10)

    left = client.delete(f"{url}/{first['id']}").json()["exit_conditions"]
    assert [c["id"] for c in left] == [second["id"]]
    assert client.delete(f"{url}/{first['id']}").status_code == 404
    assert (
        client.post(url, json={"kind": "PNL", "target_amount": 1, "leg_ids": [0]}).status_code
        == 409
    )

    client.post(f"/api/trades/{trade['id']}/exit")
    assert client.post(url, json={"kind": "ASSET_LTP", "above": 99_000}).status_code == 409


@pytest.mark.parametrize(
    "body",
    [
        {"kind": "ASSET_LTP"},
        {"kind": "ASSET_LTP", "above": 100, "below": 200},
        {"kind": "ASSET_LTP", "above": 100, "target_amount": 5},
        {"kind": "PNL"},
        {"kind": "PNL", "above": 100},
        {"kind": "PNL", "stop_loss_amount": -500},
        {"kind": "VIX", "above": 20},
    ],
)
def test_api_rejects_malformed_conditions(client, body) -> None:
    assert client.post("/api/trades/1/exit-conditions", json=body).status_code == 422


# -- existing databases ---------------------------------------------------------
def test_upgrade_lets_an_older_database_store_the_spot_reason(tmp_path) -> None:
    """A CHECK without SPOT would fail the close after its orders were sent."""
    from orca.migrations import upgrade
    from orca.models.base import Base

    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    ddl = "CHECK (exit_reason IN ('TARGET', 'STOP', 'TRAIL', 'MANUAL', 'KILL', 'EXPIRY'))"
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        now = conn.execute(text("SELECT sql FROM sqlite_master WHERE name = 'trades'")).scalar_one()
        assert ddl.replace("'EXPIRY'", "'EXPIRY', 'SPOT'") in now
        conn.execute(text("DROP TABLE trades"))
        conn.execute(text(now.replace("'EXPIRY', 'SPOT'", "'EXPIRY'")))

    def close(reason: str) -> None:
        with Session(engine) as s:
            s.add(Trade(underlying="NIFTY", expiry=utcnow().date(), exit_reason=reason))
            s.commit()

    close("MANUAL")
    with pytest.raises(IntegrityError):
        close("SPOT")

    upgrade(engine)
    upgrade(engine)  # idempotent
    close("SPOT")
    with pytest.raises(IntegrityError):
        close("BORED")
    assert len(list(tmp_path.glob("old.db.pre-exit-reasons-*.bak"))) == 1
    assert inspect(engine).has_table("trades")
    with Session(engine) as s:
        assert [t.exit_reason for t in s.query(Trade).order_by(Trade.id)] == ["MANUAL", "SPOT"]
