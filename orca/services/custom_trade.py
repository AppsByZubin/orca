"""Custom trades: a multi-leg position picked by hand off the option chain.

The browser only says which contracts, which side and how many lots. Prices,
the feed's instrument keys (which the paper gateway prices fills with) and the
Kite tradingsymbols (which live orders go out on) all come from a fresh chain
here, never from the client.

The leg set becomes the same Candidate the scanner produces, so a custom trade
gets the same risk checks, margin estimate and draft -> entry path as a
scanned one.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

from orca.analytics.greeks import black_scholes, year_fraction
from orca.analytics.payoff import (
    LegTuple,
    intrinsic,
    legs_to_tuples,
    payoff_extremes,
    pnl_at,
    prob_of_profit,
)
from orca.analytics.structure import StructLeg, Structure, StructureError, adjust, describe
from orca.config import Underlying, get_settings
from orca.domain import Candidate, ChainSnapshot, OptionQuote, OptionType
from orca.services.market_data import MarketDataService
from orca.strategies.base import build_candidate, make_leg

IST = ZoneInfo("Asia/Kolkata")

STRATEGY_ID = "custom"
MAX_LEGS = 8
WIDE_SPREAD = 0.10  # bid-ask over mid; above this the fill will likely be poor
CHART_POINTS = 161


class CustomTradeError(ValueError):
    """The leg set cannot be built: unknown contract, duplicate leg, no price..."""


# A requested leg: strike, option_type, side, lots. Shared with the structure
# maths, so shift/width/hedge work on exactly what the API receives.
CustomLeg = StructLeg


@dataclass
class CustomBuild:
    candidate: Candidate
    chain: ChainSnapshot
    quotes: list[OptionQuote]  # one per candidate leg, same order
    max_profit: float | None  # P&L value; None = unlimited
    max_loss: float | None  # P&L value (negative); None = unlimited
    curve: list[tuple[float, float]]  # P&L at expiry
    curve_today: list[tuple[float, float]]  # theoretical P&L now (Black-Scholes)
    greeks: dict[str, float]
    structure: Structure | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def size_lots(self) -> int:
        """The trade's size for the max-lots guard: its largest leg."""
        return max(leg.lots for leg in self.candidate.legs)


def _label(leg: CustomLeg) -> str:
    return f"{int(leg.strike)}{leg.option_type.value}"


def _validate(legs: Sequence[CustomLeg]) -> None:
    if not legs:
        raise CustomTradeError("add at least one leg")
    if len(legs) > MAX_LEGS:
        raise CustomTradeError(f"at most {MAX_LEGS} legs per trade")
    seen: set[tuple[float, OptionType]] = set()
    for leg in legs:
        if leg.lots < 1:
            raise CustomTradeError(f"{_label(leg)}: lots must be at least 1")
        key = (float(leg.strike), leg.option_type)
        if key in seen:
            # Orders and fills are matched back to legs by tradingsymbol.
            raise CustomTradeError(
                f"{_label(leg)} is in the order twice - use one leg per contract"
            )
        seen.add(key)


def build_custom(
    underlying: Underlying,
    expiry: date,
    legs: Sequence[CustomLeg],
    market: MarketDataService | None = None,
    chain: ChainSnapshot | None = None,
) -> CustomBuild:
    """Price `legs` off the live chain and work out payoff, greeks and margin."""
    _validate(legs)
    market = market or MarketDataService()
    chain = chain or market.chain(underlying, expiry)
    by_contract = {(o.strike, o.option_type): o for o in chain.options}

    specs, quotes, warnings = [], [], []
    for leg in legs:
        quote = by_contract.get((float(leg.strike), leg.option_type))
        if quote is None:
            raise CustomTradeError(
                f"{_label(leg)} is not in the {underlying.symbol} {expiry:%d-%b-%Y} chain"
            )
        if not quote.instrument_key:
            raise CustomTradeError(
                f"{_label(leg)} has no feed instrument key, so it cannot be priced"
            )
        spec = make_leg(quote, leg.side, underlying, leg.lots)
        if spec.ref_price <= 0:
            raise CustomTradeError(f"{_label(leg)} has no price")
        if not quote.bid or not quote.ask:
            warnings.append(f"{_label(leg)}: no bid/ask, priced at LTP")
        elif quote.spread_pct > WIDE_SPREAD:
            warnings.append(f"{_label(leg)}: wide bid-ask spread ({quote.spread_pct:.0%})")
        specs.append(spec)
        quotes.append(quote)

    candidate = build_candidate(STRATEGY_ID, "custom", chain, underlying, specs)
    tuples = legs_to_tuples(specs)
    max_profit, max_loss, breakevens = payoff_extremes(tuples)
    t = year_fraction(expiry, datetime.now(IST))
    atm_iv = chain.atm_iv()

    # The window-based numbers build_candidate attached are replaced by exact ones.
    candidate.breakevens = breakevens
    candidate.max_loss = None if max_loss is None else round(abs(min(max_loss, 0.0)), 2)
    candidate.prob_of_profit = (
        prob_of_profit(breakevens, chain.spot, atm_iv, t, tuples) if atm_iv and t > 0 else None
    )

    curve, curve_today = _curves(chain.spot, tuples, quotes, breakevens, t, atm_iv)
    if chain.dte() == 0:
        warnings.append("expires today")
    return CustomBuild(
        candidate=candidate,
        chain=chain,
        quotes=quotes,
        max_profit=None if max_profit is None else round(max_profit, 2),
        max_loss=None if max_loss is None else round(max_loss, 2),
        curve=curve,
        curve_today=curve_today,
        greeks=_net_greeks(tuples, quotes),
        structure=describe(legs),
        warnings=warnings,
    )


def _curves(
    spot: float,
    legs: Sequence[LegTuple],
    quotes: Sequence[OptionQuote],
    breakevens: Sequence[float],
    t: float,
    atm_iv: float | None,
) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """Expiry and today's P&L over a window that shows every strike and breakeven."""
    marks = [lg[0] for lg in legs] + list(breakevens)
    reach = max(abs(m - spot) / spot for m in marks) if marks else 0.0
    span = min(max(reach * 1.5 + 0.015, 0.03), 0.30)
    lo, hi = spot * (1 - span), spot * (1 + span)
    step = (hi - lo) / (CHART_POINTS - 1)
    r = get_settings().risk_free_rate
    xs = [lo + i * step for i in range(CHART_POINTS)]

    def today(x: float) -> float:
        total = 0.0
        for (strike, option_type, side, qty, entry), quote in zip(legs, quotes, strict=True):
            iv = quote.iv or atm_iv
            value = (
                black_scholes(x, strike, t, iv, option_type, r)
                if t > 0 and iv
                else intrinsic(x, strike, option_type)
            )
            total += (value - entry) * side.sign * qty
        return total

    expiry_curve = [(round(x, 2), round(pnl_at(x, legs), 2)) for x in xs]
    today_curve = [(round(x, 2), round(today(x), 2)) for x in xs]
    return expiry_curve, today_curve


def _net_greeks(legs: Sequence[LegTuple], quotes: Sequence[OptionQuote]) -> dict[str, float]:
    """Position greeks: delta in underlying units, theta in rupees/day, vega
    in rupees per IV point. A leg the feed sends no greeks for counts as 0."""
    out = {"delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0}
    for (_strike, _type, side, qty, _entry), quote in zip(legs, quotes, strict=True):
        for name in out:
            value = getattr(quote, name)
            if value:
                out[name] += value * side.sign * qty
    return {k: round(v, 4 if k == "gamma" else 2) for k, v in out.items()}


def adjust_custom(
    underlying: Underlying,
    expiry: date,
    legs: Sequence[CustomLeg],
    shift: int = 0,
    width: int = 0,
    hedge: int = 0,
    lots: int = 0,
    market: MarketDataService | None = None,
    chain: ChainSnapshot | None = None,
) -> tuple[list[CustomLeg], Structure]:
    """Apply shift / width / hedge (in strike steps) and lots, and check every new
    contract is listed. Raises CustomTradeError when the move does not apply."""
    _validate(legs)
    try:
        moved = adjust(
            legs, underlying.strike_step, shift=shift, width=width, hedge=hedge, lots=lots
        )
    except StructureError as exc:
        raise CustomTradeError(str(exc)) from exc
    market = market or MarketDataService()
    chain = chain or market.chain(underlying, expiry)
    listed = {(o.strike, o.option_type) for o in chain.options}
    missing = [leg for leg in moved if (float(leg.strike), leg.option_type) not in listed]
    if missing:
        raise CustomTradeError(
            f"{_label(missing[0])} is not listed for {underlying.symbol} "
            f"{expiry:%d-%b-%Y} - the move goes past the chain"
        )
    return moved, describe(moved)
