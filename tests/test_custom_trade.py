"""Custom trades: exact payoff maths, building off the chain, and the API."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from orca.analytics.payoff import payoff_extremes
from orca.config import get_universe
from orca.domain import OptionType, Side
from orca.feeds import MockProvider
from orca.services.custom_trade import CustomLeg, CustomTradeError, build_custom
from orca.services.market_data import MarketDataService
from orca.web.app import create_app

CE, PE, BUY, SELL = OptionType.CE, OptionType.PE, Side.BUY, Side.SELL


# -- exact payoff ---------------------------------------------------------------
def test_long_call_profit_unlimited() -> None:
    max_profit, max_loss, bes = payoff_extremes([(25000, CE, BUY, 75, 100.0)])
    assert max_profit is None
    assert max_loss == pytest.approx(-7500)
    assert bes == [25100]


def test_short_put_loss_is_bounded_at_zero_spot() -> None:
    max_profit, max_loss, bes = payoff_extremes([(25000, PE, SELL, 75, 100.0)])
    assert max_profit == pytest.approx(7500)
    assert max_loss == pytest.approx(-(25000 - 100) * 75)
    assert bes == [24900]


def test_short_call_loss_unlimited() -> None:
    max_profit, max_loss, _ = payoff_extremes([(25000, CE, SELL, 75, 100.0)])
    assert max_profit == pytest.approx(7500)
    assert max_loss is None


def test_iron_condor_both_sides_defined() -> None:
    legs = [
        (24500, PE, BUY, 75, 20.0),
        (24800, PE, SELL, 75, 60.0),
        (25200, CE, SELL, 75, 55.0),
        (25500, CE, BUY, 75, 15.0),
    ]
    max_profit, max_loss, bes = payoff_extremes(legs)
    credit = (60 - 20 + 55 - 15) * 75
    assert max_profit == pytest.approx(credit)
    assert max_loss == pytest.approx(-(300 * 75 - credit))
    assert bes == [pytest.approx(24800 - 80), pytest.approx(25200 + 80)]


def test_call_ratio_spread_loss_unlimited_above() -> None:
    legs = [(25000, CE, BUY, 75, 150.0), (25300, CE, SELL, 150, 60.0)]
    max_profit, max_loss, bes = payoff_extremes(legs)
    assert max_loss is None
    assert max_profit == pytest.approx((300 - 150 + 120) * 75)
    # Net debit of 30: lose it below 25000, and lose without limit past 25570.
    assert bes == [pytest.approx(25030), pytest.approx(25570)]


# -- building off the chain -----------------------------------------------------
@pytest.fixture
def nifty_chain():
    feed = MockProvider()
    nifty = get_universe().get("NIFTY")
    expiry = feed.get_expiries(nifty)[1]  # not 0-DTE, whatever day the suite runs
    return nifty, expiry, MarketDataService(feed).chain(nifty, expiry)


def test_build_prices_legs_off_the_chain(nifty_chain) -> None:
    nifty, expiry, chain = nifty_chain
    atm, step = chain.atm_strike(), nifty.strike_step
    legs = [
        CustomLeg(atm - 4 * step, PE, BUY),
        CustomLeg(atm - 2 * step, PE, SELL),
        CustomLeg(atm + 2 * step, CE, SELL),
        CustomLeg(atm + 4 * step, CE, BUY),
    ]
    build = build_custom(nifty, expiry, legs, chain=chain)
    c = build.candidate
    assert c.strategy_id == "custom" and c.template == "custom"
    assert all(leg.instrument_key and leg.ref_price > 0 for leg in c.legs)
    assert c.net_credit > 0  # shorts nearer the money than the wings
    assert build.max_loss is not None and build.max_loss < 0
    assert len(c.breakevens) == 2
    assert c.margin_estimate and c.margin_estimate > 0
    assert len(build.curve) == len(build.curve_today) > 100
    # The chart window shows every strike.
    xs = [x for x, _ in build.curve]
    assert xs[0] < atm - 4 * step and xs[-1] > atm + 4 * step


def test_build_keeps_per_leg_lots(nifty_chain) -> None:
    nifty, expiry, chain = nifty_chain
    atm, step = chain.atm_strike(), nifty.strike_step
    legs = [CustomLeg(atm, CE, BUY, 1), CustomLeg(atm + 3 * step, CE, SELL, 2)]
    build = build_custom(nifty, expiry, legs, chain=chain)
    assert [leg.lots for leg in build.candidate.legs] == [1, 2]
    assert build.size_lots == 2
    assert build.max_loss is None  # net short a call above the top strike


def test_build_rejects_duplicates_and_unknown_strikes(nifty_chain) -> None:
    nifty, expiry, chain = nifty_chain
    atm = chain.atm_strike()
    with pytest.raises(CustomTradeError, match="twice"):
        build_custom(
            nifty, expiry, [CustomLeg(atm, CE, BUY), CustomLeg(atm, CE, SELL)], chain=chain
        )
    with pytest.raises(CustomTradeError, match="not in the"):
        build_custom(nifty, expiry, [CustomLeg(atm + 0.5, CE, BUY)], chain=chain)
    with pytest.raises(CustomTradeError, match="at least one"):
        build_custom(nifty, expiry, [], chain=chain)


# -- API ------------------------------------------------------------------------
@pytest.fixture(scope="module")
def client():
    with TestClient(create_app()) as c:
        resp = c.post(
            "/api/session/login", json={"username": "Admin", "password": "passwordpassword"}
        )
        c.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
        yield c


def _order(client, legs_at) -> dict:
    """A request for NIFTY's second expiry, legs given as (steps from ATM, type, side, lots)."""
    nifty = get_universe().get("NIFTY")
    expiry = client.get("/api/market/expiries?symbol=NIFTY").json()[1]
    atm = client.get(f"/api/market/chain?symbol=NIFTY&expiry={expiry}&strikes=1").json()[
        "atm_strike"
    ]
    legs = [
        {"strike": atm + k * nifty.strike_step, "option_type": t, "side": s, "lots": n}
        for k, t, s, n in legs_at
    ]
    return {"underlying": "NIFTY", "expiry": expiry, "legs": legs}


STRANGLE_HEDGED = [
    (-4, "PE", "BUY", 1),
    (-2, "PE", "SELL", 1),
    (2, "CE", "SELL", 1),
    (4, "CE", "BUY", 1),
]


def test_preview(client) -> None:
    body = client.post("/api/trades/custom/preview", json=_order(client, STRANGLE_HEDGED)).json()
    assert body["can_place"] is True, body["violations"]
    assert len(body["legs"]) == 4
    assert body["net_credit"] > 0
    assert body["max_loss"] < 0 < body["max_profit"]
    assert len(body["breakevens"]) == 2
    assert body["curve"] and len(body["curve"]) == len(body["curve_today"])
    assert body["source"] == "mock"


def test_preview_validation_errors(client) -> None:
    order = _order(client, [(0, "CE", "BUY", 1), (0, "CE", "SELL", 1)])
    resp = client.post("/api/trades/custom/preview", json=order)
    assert resp.status_code == 422
    assert "twice" in resp.json()["detail"]
    order = _order(client, [(0, "XX", "BUY", 1)])
    assert client.post("/api/trades/custom/preview", json=order).status_code == 422
    order = {**_order(client, STRANGLE_HEDGED), "underlying": "NOPE"}
    assert client.post("/api/trades/custom/preview", json=order).status_code == 404


def test_place_custom_trade_keeps_leg_lots(client) -> None:
    order = _order(client, [(0, "CE", "BUY", 1), (3, "CE", "SELL", 2)])
    resp = client.post("/api/trades/custom", json={**order, "stop_loss_amount": 4321})
    assert resp.status_code == 200, resp.text
    trade = resp.json()
    assert trade["template"] == "custom" and trade["strategy_id"] == "custom"
    assert trade["status"] == "OPEN"
    assert sorted(leg["lots"] for leg in trade["legs"]) == [1, 2]
    assert all(leg["entry_price"] and leg["entry_price"] > 0.05 for leg in trade["legs"])
    assert trade["stop_loss_amount"] == 4321  # kept through entry
    assert client.post(f"/api/trades/{trade['id']}/exit").status_code == 200


def test_draft_is_not_entered(client) -> None:
    resp = client.post(
        "/api/trades/custom", json={**_order(client, STRANGLE_HEDGED), "place": False}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "DRAFT"


def test_risk_checks_block_oversized_order(client) -> None:
    order = _order(client, [(0, "CE", "BUY", 50)])
    preview = client.post("/api/trades/custom/preview", json=order).json()
    assert preview["can_place"] is False
    assert any("ORCA_MAX_LOTS_PER_TRADE" in v for v in preview["violations"])
    resp = client.post("/api/trades/custom", json=order)
    assert resp.status_code == 409
    assert resp.json()["detail"]["violations"] == preview["violations"]


def test_simulated_prices_cannot_be_placed(client, monkeypatch) -> None:
    from orca.config import get_settings
    from orca.feeds import reset_feed

    monkeypatch.setattr(get_settings(), "feed_provider", "upstox")
    monkeypatch.setattr("orca.services.broker_tokens.current_token", lambda _broker: "")
    reset_feed()
    try:
        order = _order(client, STRANGLE_HEDGED)
        preview = client.post("/api/trades/custom/preview", json=order).json()
        assert preview["can_place"] is False
        assert any("simulated" in v for v in preview["violations"])
        assert client.post("/api/trades/custom", json=order).status_code == 409
    finally:
        reset_feed()


def test_preview_names_the_structure(client) -> None:
    body = client.post("/api/trades/custom/preview", json=_order(client, STRANGLE_HEDGED)).json()
    step = get_universe().get("NIFTY").strike_step
    assert body["structure"] == {
        "name": "Short Iron Condor",
        "width": 4 * step,
        "hedge": 2 * step,
        "can_width": True,
        "can_hedge": True,
        "multiplier": 1,
    }


def test_adjust_endpoint(client) -> None:
    order = _order(client, STRANGLE_HEDGED)
    step = get_universe().get("NIFTY").strike_step
    resp = client.post("/api/trades/custom/adjust", json={**order, "width": 1, "shift": -1})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    old = [leg["strike"] for leg in order["legs"]]
    new = [leg["strike"] for leg in body["legs"]]
    # width +1: puts down a strike, calls up a strike; then everything down one.
    assert new == [old[0] - 2 * step, old[1] - 2 * step, old[2], old[3]]
    assert body["structure"]["width"] == 6 * step
    # The adjusted legs price straight away.
    assert (
        client.post("/api/trades/custom/preview", json={**order, "legs": body["legs"]}).status_code
        == 200
    )


def test_adjust_refuses_impossible_moves(client) -> None:
    order = _order(client, STRANGLE_HEDGED)
    resp = client.post("/api/trades/custom/adjust", json={**order, "hedge": -2})
    assert resp.status_code == 422 and "one strike" in resp.json()["detail"]
    resp = client.post("/api/trades/custom/adjust", json={**order, "shift": 40})
    assert resp.status_code == 422 and "not listed" in resp.json()["detail"]


def test_adjust_lots(client) -> None:
    order = _order(client, STRANGLE_HEDGED)
    body = client.post("/api/trades/custom/adjust", json={**order, "lots": 2}).json()
    assert [leg["lots"] for leg in body["legs"]] == [3, 3, 3, 3]
    assert body["structure"]["multiplier"] == 3
    resp = client.post("/api/trades/custom/adjust", json={**order, "lots": -1})
    assert resp.status_code == 422 and "at least one lot" in resp.json()["detail"]
