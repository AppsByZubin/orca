"""Cash settlement of trades whose contracts have expired.

Index options are European and cash settled: at expiry each leg still open is
worth its intrinsic value against the index close, and the position is gone. No
order is sent - the exchange does this - so ORCA only has to book it. Without
this a trade held to expiry stays OPEN forever.

Settling at a wrong price is worse than settling late, so a trade is left open
(and retried by the scheduler) until a trustworthy close is available: the live
feed, never the fallback mock, else our own snapshot from the end of that session.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from orca.analytics.charges import expiry_charges
from orca.analytics.payoff import intrinsic
from orca.config import get_settings, get_universe
from orca.domain import LegStatus, OptionType, Side, TradeEventKind
from orca.feeds import feed_is_fallback
from orca.logging_setup import get_logger
from orca.models import ChainSnapshot, Trade, TradeSnapshot
from orca.services import accounts
from orca.services.market_data import MarketDataService
from orca.services.trade_service import TradeService

log = get_logger(__name__)

# The index close is an average published a little after the last trade.
SETTLE_DELAY = timedelta(minutes=15)
# How close to the bell a stored snapshot must be to stand in for the close.
SNAPSHOT_WINDOW = timedelta(minutes=15)


@dataclass
class SettlementResult:
    settled: list[int] = field(default_factory=list)
    waiting: list[int] = field(default_factory=list)  # expired, no settlement price yet


def _close_at(expiry: date) -> datetime:
    market = get_universe().market
    return datetime.combine(expiry, market.close, tzinfo=market.tz)


def is_due(trade: Trade, now: datetime | None = None) -> bool:
    now = now or datetime.now(UTC)
    return trade.is_open and now >= _close_at(trade.expiry) + SETTLE_DELAY


def settle_expired(
    session: Session, market: MarketDataService | None = None, now: datetime | None = None
) -> SettlementResult:
    """Settle every open trade past its expiry."""
    now = now or datetime.now(UTC)
    result = SettlementResult()
    open_trades = session.scalars(select(Trade).where(Trade.status.in_(accounts.OPEN_STATUSES)))
    due = [t for t in open_trades.all() if is_due(t, now)]
    if not due:
        return result

    market = market or MarketDataService()
    prices: dict[tuple[str, date], tuple[float, str] | None] = {}
    for trade in due:
        key = (trade.underlying, trade.expiry)
        if key not in prices:
            prices[key] = settlement_price(session, market, *key, now=now)
        price = prices[key]
        if price is None:
            log.warning("trade %s expired %s: no settlement price yet", trade.id, trade.expiry)
            result.waiting.append(trade.id)
            continue
        settle_trade(session, trade, *price)
        result.settled.append(trade.id)
    return result


def settle_if_expired(
    session: Session,
    trade: Trade,
    market: MarketDataService | None = None,
    now: datetime | None = None,
) -> bool:
    """Settle one trade if it is due. True if it was settled."""
    now = now or datetime.now(UTC)
    if not is_due(trade, now):
        return False
    price = settlement_price(
        session, market or MarketDataService(), trade.underlying, trade.expiry, now=now
    )
    if price is None:
        return False
    settle_trade(session, trade, *price)
    return True


def settlement_price(
    session: Session, market: MarketDataService, symbol: str, expiry: date, now: datetime
) -> tuple[float, str] | None:
    """(index close on expiry day, where it came from), or None if unknown."""
    try:
        underlying = get_universe().get(symbol)
    except KeyError:
        underlying = None  # dropped from the config; stored snapshots may still know
    if underlying is not None and not feed_is_fallback(market.feed):
        try:
            if expiry == accounts.trading_date(now):
                # Today's daily candle is not published yet; after the close
                # the last traded price is the close.
                return market.feed.get_spot(underlying), f"{market.feed.name} close"
            days = (accounts.trading_date(now) - expiry).days + 5
            closes = dict(market.feed.get_daily_closes(underlying, max(days, 60)))
            if closes.get(expiry):
                return closes[expiry], f"{market.feed.name} daily close"
        except Exception as exc:  # noqa: BLE001 - fall back to what we stored
            log.warning("close of %s on %s unavailable: %s", symbol, expiry, exc)

    close = _close_at(expiry).astimezone(UTC)
    spot = session.scalar(
        select(ChainSnapshot.spot)
        .where(
            ChainSnapshot.underlying == symbol,
            ChainSnapshot.ts >= close - SNAPSHOT_WINDOW,
            ChainSnapshot.ts <= close + SETTLE_DELAY,
            ChainSnapshot.source == get_settings().feed_provider.lower(),
        )
        .order_by(ChainSnapshot.ts.desc())
        .limit(1)
    )
    return (spot, "last stored snapshot") if spot else None


def settle_trade(session: Session, trade: Trade, spot: float, source: str) -> None:
    """Close every open leg at its intrinsic value, dated to the expiry's close."""
    at = _close_at(trade.expiry).astimezone(UTC)
    for leg in trade.open_legs:
        value = round(intrinsic(spot, leg.strike, OptionType(leg.option_type)), 2)
        charges = expiry_charges(value, leg.quantity, Side(leg.side)).total
        leg.ltp = leg.exit_price = value
        leg.exit_ts = at
        leg.status = LegStatus.CLOSED.value
        leg.realized_pnl = round((value - (leg.entry_price or 0.0)) * leg.sign * leg.quantity, 2)
        leg.unrealized_pnl = 0.0
        trade.charges = round(trade.charges + charges, 2)
        accounts.record_leg_exit(session, trade, leg.realized_pnl, charges, day=trade.expiry)
        trade.log_event(
            TradeEventKind.LEG_EXITED,
            f"{leg.label()} settled at expiry @ {value:,.2f}, P&L {leg.realized_pnl:,.0f}",
            code="leg_settled",
            leg=leg,
            reason="expiry",
            settlement_spot=spot,
            settlement_source=source,
        )
    trade.exit_spot = spot
    trade.unrealized_pnl = 0.0
    TradeService.finish_if_flat(session, trade, reason="expiry", at=at)
    session.add(TradeSnapshot(trade_id=trade.id, ts=at, spot=spot, mtm=round(trade.total_pnl, 2)))
    session.flush()
    log.info(
        "trade %s settled at expiry: spot %.2f (%s), P&L %.2f",
        trade.id,
        spot,
        source,
        trade.total_pnl,
    )
