"""Live, read-only view of one trade as a position: legs marked at the latest
LTP, booked / unbooked P&L, exact max profit / loss and breakevens of what is
left open, net greeks and the time value still to decay.

Unlike Tracker.track this changes nothing: no snapshot row, no exit rules, no
leg updates. It is what the UI polls while a position is on screen; the
scheduler's tracker remains the thing that records and acts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from orca.analytics.greeks import year_fraction
from orca.analytics.payoff import LegTuple, intrinsic, payoff_extremes
from orca.config import get_universe
from orca.domain import ChainSnapshot, LegStatus, OptionType, Side
from orca.feeds import feed_is_fallback
from orca.logging_setup import get_logger
from orca.models import Trade, UnderlyingDaily
from orca.services.market_data import MarketDataService
from orca.services.tracker import Tracker

log = get_logger(__name__)


@dataclass
class PositionLeg:
    id: int
    strike: float
    option_type: str
    side: str
    status: str
    lots: int
    quantity: int  # signed: + bought, - sold
    avg: float | None  # entry price
    ltp: float | None  # live; the exit price once the leg is closed
    exit_price: float | None
    booked: float
    unbooked: float
    live: bool  # False: no live price, ltp is the last stored mark
    tradingsymbol: str
    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    vega: float | None = None

    @property
    def pnl(self) -> float:
        return self.booked + self.unbooked


@dataclass
class PositionView:
    trade_id: int
    underlying: str
    expiry: date
    status: str
    ts: datetime
    source: str
    lot_size: int
    spot: float | None
    prev_close: float | None
    booked: float
    unbooked: float
    charges: float
    max_profit: float | None  # P&L at expiry incl. booked; None = unlimited
    max_loss: float | None
    breakevens: list[float]
    delta: float
    gamma: float
    theta: float
    vega: float
    decay: float  # time value the open legs still hold, signed for this position
    margin_blocked: float | None
    legs: list[PositionLeg]
    warnings: list[str] = field(default_factory=list)

    @property
    def total(self) -> float:
        """Net of charges, like Trade.total_pnl - what stop / target act on."""
        return self.booked + self.unbooked - self.charges


def live_position(
    session: Session, trade: Trade, market: MarketDataService | None = None
) -> PositionView:
    market = market or MarketDataService()
    tracker = Tracker(market=market)
    underlying = get_universe().get(trade.underlying)
    open_legs = [leg for leg in trade.legs if leg.status == LegStatus.OPEN.value]
    warnings: list[str] = []

    chain: ChainSnapshot | None = (
        tracker._load_chain(trade.underlying, trade.expiry) if open_legs else None
    )
    spot, prev_close = _spot(market, underlying, chain)
    if prev_close is None and spot is not None:
        prev_close = _stored_prev_close(session, trade.underlying)

    quotes: dict[str, float] = {}
    if open_legs and chain is None:
        keys = [leg.instrument_key for leg in open_legs if leg.instrument_key]
        try:
            quotes = {k: q.ltp for k, q in market.feed.get_quotes(keys).items() if q.ltp}
        except Exception as exc:  # noqa: BLE001 - fall back to the stored marks
            log.warning("quotes unavailable for trade %s: %s", trade.id, exc)

    t_years = year_fraction(trade.expiry, datetime.now(UTC))
    legs: list[PositionLeg] = []
    tuples: list[LegTuple] = []
    net = {"delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0}
    decay = 0.0
    stale: list[str] = []

    for leg in trade.legs:
        is_open = leg.status == LegStatus.OPEN.value
        signed_qty = leg.sign * leg.quantity
        price, greeks, live = None, None, False
        if is_open:
            price, greeks = tracker.mark_leg(leg, chain, quotes, spot, t_years)
            live = price is not None
            if price is None:
                price = leg.ltp  # last mark the tracker stored
                stale.append(leg.label())
            if greeks is None and leg.delta is not None:
                greeks = {
                    "delta": leg.delta,
                    "gamma": leg.gamma,
                    "theta": leg.theta,
                    "vega": leg.vega,
                }

        unbooked = 0.0
        if is_open and price is not None and leg.entry_price is not None:
            unbooked = (price - leg.entry_price) * signed_qty
            tuples.append(
                (
                    leg.strike,
                    OptionType(leg.option_type),
                    Side(leg.side),
                    leg.quantity,
                    leg.entry_price,
                )
            )
            if spot:
                extrinsic = max(
                    price - intrinsic(spot, leg.strike, OptionType(leg.option_type)), 0.0
                )
                decay += -extrinsic * signed_qty  # a short leg earns its time value
        if is_open and greeks:
            for name in net:
                net[name] += (greeks.get(name) or 0.0) * signed_qty

        legs.append(
            PositionLeg(
                id=leg.id,
                strike=leg.strike,
                option_type=leg.option_type,
                side=leg.side,
                status=leg.status,
                lots=leg.lots,
                quantity=signed_qty,
                avg=leg.entry_price,
                ltp=price if is_open else leg.exit_price,
                exit_price=leg.exit_price,
                booked=round(leg.realized_pnl, 2),
                unbooked=round(unbooked, 2),
                live=live,
                tradingsymbol=leg.tradingsymbol,
                delta=(greeks or {}).get("delta") if is_open else None,
                gamma=(greeks or {}).get("gamma") if is_open else None,
                theta=(greeks or {}).get("theta") if is_open else None,
                vega=(greeks or {}).get("vega") if is_open else None,
            )
        )

    booked = round(sum(leg.realized_pnl for leg in trade.legs), 2)
    if tuples:
        max_profit, max_loss, breakevens = payoff_extremes(tuples, offset=booked)
    else:  # nothing open: the result is what was booked
        max_profit, max_loss, breakevens = booked, booked, []

    if stale:
        warnings.append(f"no live price for {', '.join(stale)} - showing the last stored mark")
    if open_legs and feed_is_fallback(market.feed):
        warnings.append("prices are simulated: no current Upstox token")

    return PositionView(
        trade_id=trade.id,
        underlying=trade.underlying,
        expiry=trade.expiry,
        status=trade.status,
        ts=datetime.now(UTC),
        source=chain.source if chain else market.feed.name,
        lot_size=trade.lot_size or underlying.lot_size,
        spot=spot,
        prev_close=prev_close,
        booked=booked,
        unbooked=round(sum(leg.unbooked for leg in legs), 2),
        charges=round(trade.charges, 2),
        max_profit=None if max_profit is None else round(max_profit, 2),
        max_loss=None if max_loss is None else round(max_loss, 2),
        breakevens=breakevens,
        delta=round(net["delta"], 2),
        gamma=round(net["gamma"], 4),
        theta=round(net["theta"], 2),
        vega=round(net["vega"], 2),
        decay=round(decay, 2),
        margin_blocked=trade.margin_blocked,
        legs=legs,
        warnings=warnings,
    )


def _spot(market: MarketDataService, underlying, chain: ChainSnapshot | None):  # noqa: ANN001, ANN202
    """(spot, previous close). The chain's spot is preferred so legs and spot agree."""
    try:
        quote = market.feed.get_spot_quote(underlying)
    except Exception as exc:  # noqa: BLE001
        log.debug("spot quote unavailable for %s: %s", underlying.symbol, exc)
        return (chain.spot if chain else None), None
    return (chain.spot if chain else quote.ltp), quote.prev_close


def _stored_prev_close(session: Session, symbol: str) -> float | None:
    """The newest stored daily close before today (the snapshot job keeps these)."""
    row = session.scalars(
        select(UnderlyingDaily)
        .where(UnderlyingDaily.symbol == symbol, UnderlyingDaily.d < date.today())
        .order_by(UnderlyingDaily.d.desc())
        .limit(1)
    ).first()
    return row.close if row and row.close else None
