"""Structure naming and the shift / width / hedge moves."""

from __future__ import annotations

import pytest

from orca.analytics.structure import StructLeg, StructureError, adjust, describe, name
from orca.domain import OptionType, Side

CE, PE, B, S = OptionType.CE, OptionType.PE, Side.BUY, Side.SELL


def leg(strike, t, side, lots=1) -> StructLeg:
    return StructLeg(strike, t, side, lots)


# The screenshot's short iron condor: 25350/25550 PE, 25950/26150 CE.
CONDOR = [leg(25350, PE, B), leg(25550, PE, S), leg(25950, CE, S), leg(26150, CE, B)]


def strikes(legs) -> list[float]:
    return [lg.strike for lg in legs]


@pytest.mark.parametrize(
    ("legs", "expected"),
    [
        (CONDOR, "Short Iron Condor"),
        (
            [leg(25500, PE, B), leg(25700, PE, S), leg(25700, CE, S), leg(25900, CE, B)],
            "Short Iron Butterfly",
        ),
        (
            [leg(25350, PE, S), leg(25550, PE, B), leg(25950, CE, B), leg(26150, CE, S)],
            "Long Iron Condor",
        ),
        ([leg(25500, PE, S), leg(26000, CE, S)], "Short Strangle"),
        ([leg(25700, PE, B), leg(25700, CE, B)], "Long Straddle"),
        ([leg(25700, CE, B), leg(25900, CE, S)], "Bull Call Spread"),
        ([leg(25700, CE, S), leg(25900, CE, B)], "Bear Call Spread"),
        ([leg(25500, PE, B), leg(25700, PE, S)], "Bull Put Spread"),
        ([leg(25500, PE, S), leg(25700, PE, B)], "Bear Put Spread"),
        ([leg(25700, CE, B), leg(25900, CE, S, 2)], "Call Ratio Spread"),
        ([leg(25600, CE, B), leg(25700, CE, S, 2), leg(25800, CE, B)], "Long Call Butterfly"),
        ([leg(25700, PE, S)], "Short Put"),
        ([leg(25700, PE, S), leg(25900, CE, B), leg(26000, CE, B)], "Custom"),
    ],
)
def test_names(legs, expected) -> None:
    assert name(legs) == expected


def test_describe_condor() -> None:
    s = describe(CONDOR)
    assert (s.width, s.hedge, s.can_width, s.can_hedge) == (400, 200, True, True)


def test_describe_partial() -> None:
    spread = describe([leg(25500, PE, B), leg(25700, PE, S)])
    assert spread.width is None and not spread.can_width
    assert spread.hedge == 200 and spread.can_hedge
    strangle = describe([leg(25500, PE, S), leg(26000, CE, S)])
    assert strangle.width == 500 and not strangle.can_hedge
    lopsided = describe(
        [leg(25300, PE, B), leg(25550, PE, S), leg(25950, CE, S), leg(26150, CE, B)]
    )
    assert lopsided.hedge is None and lopsided.can_hedge  # wings differ: no single value


def test_shift_moves_everything() -> None:
    assert strikes(adjust(CONDOR, 50, shift=2)) == [25450, 25650, 26050, 26250]
    assert strikes(adjust(CONDOR, 50, shift=-1)) == [25300, 25500, 25900, 26100]


def test_width_moves_body_and_carries_wings() -> None:
    wider = adjust(CONDOR, 50, width=1)
    assert strikes(wider) == [25300, 25500, 26000, 26200]
    assert describe(wider).width == 500 and describe(wider).hedge == 200
    narrower = adjust(CONDOR, 50, width=-4)
    assert describe(narrower).width == 0  # now an iron butterfly
    assert name(narrower) == "Short Iron Butterfly"
    with pytest.raises(StructureError, match="below zero"):
        adjust(CONDOR, 50, width=-5)


def test_hedge_moves_only_wings() -> None:
    assert strikes(adjust(CONDOR, 50, hedge=1)) == [25300, 25550, 25950, 26200]
    assert describe(adjust(CONDOR, 50, hedge=-3)).hedge == 50
    with pytest.raises(StructureError, match="one strike"):
        adjust(CONDOR, 50, hedge=-4)


def test_lots_and_sides_survive_moves() -> None:
    legs = [leg(25700, CE, B), leg(25900, CE, S, 2)]
    moved = adjust(legs, 50, shift=3, hedge=1)
    assert [(lg.side, lg.lots) for lg in moved] == [(B, 1), (S, 2)]
    assert strikes(moved) == [25800, 26050]  # hedge widened by one, then shifted


def test_lots_scale_the_whole_position() -> None:
    assert describe(CONDOR).multiplier == 1
    doubled = adjust(CONDOR, 50, lots=1)
    assert [lg.lots for lg in doubled] == [2, 2, 2, 2]
    assert strikes(doubled) == strikes(CONDOR)
    ratio = [leg(25700, CE, B, 2), leg(25900, CE, S, 4)]
    assert describe(ratio).multiplier == 2
    assert [lg.lots for lg in adjust(ratio, 50, lots=1)] == [3, 6]  # ratio kept
    assert [lg.lots for lg in adjust(ratio, 50, lots=-1)] == [1, 2]
    with pytest.raises(StructureError, match="at least one lot"):
        adjust(CONDOR, 50, lots=-1)
    with pytest.raises(StructureError, match="100 lots"):
        adjust(ratio, 50, lots=49)  # 51x102


def test_moves_that_do_not_apply() -> None:
    with pytest.raises(StructureError, match="width"):
        adjust([leg(25500, PE, B), leg(25700, PE, S)], 50, width=1)
    with pytest.raises(StructureError, match="hedge"):
        adjust([leg(25500, PE, S), leg(26000, CE, S)], 50, hedge=1)
    with pytest.raises(StructureError, match="zero"):
        adjust([leg(100, PE, B)], 50, shift=-2)
