"""Live position view (read-only) and exiting a chosen set of legs."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from orca.analytics.payoff import payoff_extremes
from orca.config import get_universe
from orca.domain import OptionType, Side
from orca.web.app import create_app


def test_payoff_offset_lifts_curve_and_moves_breakevens() -> None:
    legs = [(25000, OptionType.CE, Side.BUY, 75, 100.0)]
    _, max_loss, bes = payoff_extremes(legs, offset=1500)  # 1500 already booked
    assert max_loss == pytest.approx(-7500 + 1500)
    assert bes == [pytest.approx(25080)]
    assert payoff_extremes([], offset=-200) == (-200, -200, [])


@pytest.fixture(scope="module")
def client():
    with TestClient(create_app()) as c:
        resp = c.post(
            "/api/session/login", json={"username": "Admin", "password": "passwordpassword"}
        )
        c.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
        yield c


@pytest.fixture
def condor(client) -> dict:
    """A short iron condor placed through the custom-order API (paper fills)."""
    step = get_universe().get("NIFTY").strike_step
    expiry = client.get("/api/market/expiries?symbol=NIFTY").json()[1]
    atm = client.get(f"/api/market/chain?symbol=NIFTY&expiry={expiry}&strikes=1").json()[
        "atm_strike"
    ]
    legs = [
        {"strike": atm + k * step, "option_type": t, "side": s, "lots": 1}
        for k, t, s in [(-4, "PE", "BUY"), (-2, "PE", "SELL"), (2, "CE", "SELL"), (4, "CE", "BUY")]
    ]
    resp = client.post(
        "/api/trades/custom", json={"underlying": "NIFTY", "expiry": expiry, "legs": legs}
    )
    assert resp.status_code == 200, resp.text
    trade = resp.json()
    yield trade
    client.post(f"/api/trades/{trade['id']}/exit")


def test_position_marks_legs_live(client, condor) -> None:
    from orca.db import session_scope
    from orca.models import TradeSnapshot

    with session_scope() as db:
        before = db.query(TradeSnapshot).filter_by(trade_id=condor["id"]).count()

    p = client.get(f"/api/trades/{condor['id']}/position").json()

    assert p["status"] == "OPEN" and len(p["legs"]) == 4
    assert all(leg["live"] and leg["ltp"] > 0 for leg in p["legs"])
    assert sorted(leg["quantity"] for leg in p["legs"]) == [-75, -75, 75, 75]
    assert p["booked"] == 0
    assert p["unbooked"] == pytest.approx(sum(leg["unbooked"] for leg in p["legs"]), abs=0.05)
    assert p["total_pnl"] == pytest.approx(p["booked"] + p["unbooked"] - p["charges"], abs=0.02)
    assert p["charges"] > 0  # entry brokerage and taxes
    for leg in p["legs"]:  # unbooked = (ltp - avg) x signed qty
        assert leg["unbooked"] == pytest.approx(
            (leg["ltp"] - leg["avg"]) * leg["quantity"], abs=0.05
        )
    assert p["max_loss"] < 0 < p["max_profit"]
    assert len(p["breakevens"]) == 2
    assert p["decay"] > 0  # short condor: the time value is ours to earn
    assert p["delta_fut"] == pytest.approx(p["delta"] / p["lot_size"], abs=0.01)
    assert p["spot"] and p["prev_close"]
    assert p["change"] == pytest.approx(p["spot"] - p["prev_close"], abs=0.01)

    with session_scope() as db:  # read-only: no snapshot written
        assert db.query(TradeSnapshot).filter_by(trade_id=condor["id"]).count() == before


def test_exit_selected_legs(client, condor) -> None:
    shorts = [leg["id"] for leg in condor["legs"] if leg["side"] == "SELL"]
    resp = client.post(f"/api/trades/{condor['id']}/exit-legs", json={"leg_ids": shorts})
    assert resp.status_code == 200, resp.text
    trade = resp.json()
    assert trade["status"] == "OPEN"
    assert {leg["id"] for leg in trade["legs"] if leg["status"] == "CLOSED"} == set(shorts)

    p = client.get(f"/api/trades/{condor['id']}/position").json()
    assert p["booked"] != 0
    closed = [leg for leg in p["legs"] if leg["status"] == "CLOSED"]
    assert all(leg["unbooked"] == 0 and leg["ltp"] == leg["exit_price"] for leg in closed)
    # Only the long wings are left: the most it can lose is what is booked
    # minus the premium still in them.
    assert p["max_loss"] is not None and p["max_loss"] <= p["booked"]
    # The trade payoff agrees: open legs shifted by what is booked, not the
    # condor as entered.
    payoff = client.get(f"/api/trades/{condor['id']}/payoff").json()
    assert payoff["max_loss"] == pytest.approx(p["max_loss"], abs=1)

    # A closed leg cannot be exited again.
    resp = client.post(f"/api/trades/{condor['id']}/exit-legs", json={"leg_ids": shorts[:1]})
    assert resp.status_code == 409

    rest = [leg["id"] for leg in trade["legs"] if leg["status"] == "OPEN"]
    trade = client.post(f"/api/trades/{condor['id']}/exit-legs", json={"leg_ids": rest}).json()
    assert trade["status"] == "CLOSED"
    p = client.get(f"/api/trades/{condor['id']}/position").json()
    assert p["max_profit"] == p["max_loss"] == p["booked"]  # nothing open: the result is booked
    # Fully closed: the trade payoff shows the structure as entered again.
    assert len(client.get(f"/api/trades/{condor['id']}/payoff").json()["breakevens"]) == 2


def test_position_404(client) -> None:
    assert client.get("/api/trades/999999/position").status_code == 404
