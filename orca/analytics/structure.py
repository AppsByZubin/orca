"""Name a multi-leg option position and move it by shift / width / hedge.

The legs split into a *body* and its *wings*:

    body   the sold legs (the premium being collected), or every leg when
           nothing is sold (a long straddle/strangle is all body)
    wings  the remaining legs - the hedges bought against the body

    width  distance from the highest put in the body to the lowest call in
           the body; only defined when the body holds both a put and a call
           (0 for a straddle or an iron butterfly)
    hedge  distance from each wing to the nearest body leg of its own type;
           reported only when every wing agrees

Each adjustment is counted in strike steps:

    shift +1   every leg one strike up
    width +1   body puts one strike down, body calls one strike up (width
               grows by two strikes); the wings move with them, so the
               hedge distance is kept
    hedge +1   every wing one strike further from its body leg
    lots  +1   one more unit of the whole position: lots are a multiple of
               the smallest ratio, so a 1x2 goes to 2x4, never 2x3
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import reduce
from math import gcd

from orca.domain import OptionType, Side

CE, PE = OptionType.CE, OptionType.PE
MAX_LEG_LOTS = 100  # matches the API's per-leg cap


class StructureError(ValueError):
    """The adjustment does not apply to these legs, or would break them."""


@dataclass(frozen=True)
class StructLeg:
    strike: float
    option_type: OptionType
    side: Side
    lots: int = 1


@dataclass(frozen=True)
class Structure:
    name: str
    width: float | None  # None: the body is not a put + call pair
    hedge: float | None  # None: no wings, or wings at different distances
    can_width: bool
    can_hedge: bool
    multiplier: int = 1  # units of the smallest lot ratio; 2 for a 2x4 ratio spread


def multiplier(legs: Sequence[StructLeg]) -> int:
    """How many copies of the smallest whole-lot ratio the legs hold."""
    return reduce(gcd, (leg.lots for leg in legs), 0) or 1


def _split(legs: Sequence[StructLeg]) -> tuple[list[int], list[int]]:
    """Indexes of (body, wings)."""
    sells = [i for i, leg in enumerate(legs) if leg.side is Side.SELL]
    if sells and len(sells) < len(legs):
        return sells, [i for i in range(len(legs)) if i not in sells]
    return list(range(len(legs))), []


def _width(legs: Sequence[StructLeg], body: Sequence[int]) -> float | None:
    puts = [legs[i].strike for i in body if legs[i].option_type is PE]
    calls = [legs[i].strike for i in body if legs[i].option_type is CE]
    if not puts or not calls:
        return None
    return min(calls) - max(puts)


def _anchor(legs: Sequence[StructLeg], wing: int, body: Sequence[int]) -> int | None:
    """The body leg a wing hedges: nearest strike of the same option type."""
    same = [i for i in body if legs[i].option_type is legs[wing].option_type]
    if not same:
        return None
    return min(same, key=lambda i: abs(legs[i].strike - legs[wing].strike))


def _hedge(legs: Sequence[StructLeg], body: Sequence[int], wings: Sequence[int]) -> float | None:
    distances = set()
    for w in wings:
        a = _anchor(legs, w, body)
        if a is None:
            return None
        distances.add(abs(legs[w].strike - legs[a].strike))
    return distances.pop() if len(distances) == 1 else None


def describe(legs: Sequence[StructLeg]) -> Structure:
    body, wings = _split(legs)
    width = _width(legs, body)
    hedge = _hedge(legs, body, wings) if wings else None
    hedgeable = bool(wings) and all(_anchor(legs, w, body) is not None for w in wings)
    return Structure(
        name=name(legs),
        width=width,
        hedge=hedge,
        can_width=width is not None,
        can_hedge=hedgeable,
        multiplier=multiplier(legs),
    )


def adjust(
    legs: Sequence[StructLeg],
    step: float,
    shift: int = 0,
    width: int = 0,
    hedge: int = 0,
    lots: int = 0,
) -> list[StructLeg]:
    """New legs after the moves, applied in the order lots, width, hedge, shift."""
    if step <= 0:
        raise StructureError("strike step must be positive")
    out = list(legs)

    if lots:
        unit = multiplier(out)
        target = unit + lots
        if target < 1:
            raise StructureError("the position needs at least one lot")
        out = [replace(leg, lots=leg.lots // unit * target) for leg in out]
        if any(leg.lots > MAX_LEG_LOTS for leg in out):
            raise StructureError(f"a leg would exceed {MAX_LEG_LOTS} lots")
    body, wings = _split(out)

    if width:
        if _width(out, body) is None:
            raise StructureError("width needs a sold put and a sold call (or a long put and call)")
        # Wings ride along with the body leg they hedge.
        anchors = {w: _anchor(out, w, body) for w in wings}
        moved = list(out)
        for i in body:
            direction = -1 if out[i].option_type is PE else 1
            moved[i] = replace(out[i], strike=out[i].strike + direction * width * step)
        for w, a in anchors.items():
            if a is not None:
                moved[w] = replace(out[w], strike=out[w].strike + (moved[a].strike - out[a].strike))
        new_width = _width(moved, body)
        if new_width is not None and new_width < 0:
            raise StructureError("width cannot go below zero - the puts would cross the calls")
        out = moved

    if hedge:
        if not wings:
            raise StructureError("hedge needs bought wings against sold legs")
        moved = list(out)
        for w in wings:
            a = _anchor(out, w, body)
            if a is None:
                raise StructureError("every wing needs a sold leg of the same type to hedge")
            gap = out[w].strike - out[a].strike
            direction = 1 if gap > 0 else -1
            new_gap = gap + direction * hedge * step
            if new_gap * direction < step:  # wing would reach or cross its body leg
                raise StructureError(f"hedge cannot go below one strike ({step:g})")
            moved[w] = replace(out[w], strike=out[a].strike + new_gap)
        out = moved

    if shift:
        out = [replace(leg, strike=leg.strike + shift * step) for leg in out]

    if any(leg.strike <= 0 for leg in out):
        raise StructureError("a strike would go to zero or below")
    contracts = [(leg.strike, leg.option_type) for leg in out]
    if len(set(contracts)) != len(contracts):
        raise StructureError("two legs would land on the same contract")
    return out


# -- naming ---------------------------------------------------------------------
def _single(leg: StructLeg) -> str:
    kind = "Call" if leg.option_type is CE else "Put"
    return f"{'Long' if leg.side is Side.BUY else 'Short'} {kind}"


def _vertical(lo: StructLeg, hi: StructLeg) -> str:
    """Two legs, same type, opposite sides; lo has the lower strike."""
    kind = "Call" if lo.option_type is CE else "Put"
    if lo.lots != hi.lots:
        return f"{kind} Ratio Spread"
    # Bullish when you own the lower strike of a call pair or sell the higher put.
    bullish = lo.side is Side.BUY if lo.option_type is CE else hi.side is Side.SELL
    return f"{'Bull' if bullish else 'Bear'} {kind} Spread"


def name(legs: Sequence[StructLeg]) -> str:
    legs = sorted(legs, key=lambda leg: (leg.strike, leg.option_type.value))
    n = len(legs)
    types = {leg.option_type for leg in legs}
    sides = {leg.side for leg in legs}
    if n == 0:
        return ""
    if n == 1:
        return _single(legs[0])
    if n == 2:
        a, b = legs
        if len(types) == 1 and a.side is not b.side:
            return _vertical(a, b)
        if len(types) == 2 and len(sides) == 1:
            prefix = "Long" if a.side is Side.BUY else "Short"
            return f"{prefix} {'Straddle' if a.strike == b.strike else 'Strangle'}"
    if n == 3 and len(types) == 1:
        lo, mid, hi = legs
        if lo.side is hi.side is not mid.side and mid.lots == lo.lots + hi.lots:
            kind = "Call" if lo.option_type is CE else "Put"
            return f"{'Long' if lo.side is Side.BUY else 'Short'} {kind} Butterfly"
    if n == 4 and len(types) == 2:
        puts = [leg for leg in legs if leg.option_type is PE]
        calls = [leg for leg in legs if leg.option_type is CE]
        if len(puts) == 2 and len(calls) == 2:
            outer_p, inner_p = puts
            inner_c, outer_c = calls
            short_body = inner_p.side is inner_c.side is Side.SELL
            long_body = inner_p.side is inner_c.side is Side.BUY
            wings_opposite = outer_p.side is outer_c.side is not inner_p.side
            if (short_body or long_body) and wings_opposite:
                prefix = "Short" if short_body else "Long"
                shape = "Iron Butterfly" if inner_p.strike == inner_c.strike else "Iron Condor"
                return f"{prefix} {shape}"
    return "Custom"
