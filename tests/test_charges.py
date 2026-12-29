"""Option charges against Zerodha's published sheet (see orca.analytics.charges)."""

from __future__ import annotations

import pytest

from orca.analytics.charges import leg_charges
from orca.config import get_universe
from orca.domain import Side


def test_sell_order_on_bse():
    c = leg_charges(200.0, 100, Side.SELL, "BFO")  # 20,000 of premium
    assert (c.brokerage, c.stamp) == (20.0, 0.0)
    assert c.stt == pytest.approx(30.0)
    assert c.exchange == pytest.approx(6.5)
    assert c.sebi == pytest.approx(0.02)
    assert c.gst == pytest.approx(0.18 * (20 + 6.5 + 0.02))
    assert c.total == pytest.approx(61.29)


def test_buy_order_on_nse():
    c = leg_charges(200.0, 100, Side.BUY, "NFO")
    assert (c.brokerage, c.stt) == (20.0, 0.0)
    assert c.exchange == pytest.approx(7.106)
    assert c.stamp == pytest.approx(0.6)


def test_brokerage_is_flat_on_a_small_order():
    assert leg_charges(1.0, 20, Side.BUY, "BFO").brokerage == 20.0


def test_every_configured_exchange_has_a_rate():
    for underlying in get_universe().enabled:
        assert leg_charges(100.0, 1, Side.SELL, underlying.option_exchange).exchange > 0
