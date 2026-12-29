"""P&L report over closed trades.

A trade counts on the IST date it closed, with all of its P&L and charges, so
every view here (totals, daily, breakdowns, trades) adds up to the same number.
P&L already booked on trades that are still open is not in it; those are
reported separately as `open`.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, lazyload, selectinload

from orca.config import get_universe
from orca.domain import LegStatus, TradeStatus
from orca.models import Account, Trade, TradeLeg
from orca.services.accounts import OPEN_STATUSES, trading_date


def _utc(d: date) -> datetime:
    """Midnight IST at the start of `d`, in UTC as timestamps are stored."""
    return datetime.combine(d, time.min, tzinfo=get_universe().market.tz).astimezone(UTC)


def _net(trade: Trade) -> float:
    return trade.realized_pnl - trade.charges


def _group(trades: list[Trade], key: Callable[[Trade], str]) -> list[dict]:
    groups: dict[str, list[Trade]] = {}
    for trade in trades:
        groups.setdefault(key(trade), []).append(trade)
    rows = [
        {
            "key": name,
            "trades": len(group),
            "wins": sum(1 for t in group if _net(t) > 0),
            "gross": round(sum(t.realized_pnl for t in group), 2),
            "charges": round(sum(t.charges for t in group), 2),
            "net": round(sum(_net(t) for t in group), 2),
        }
        for name, group in groups.items()
    ]
    return sorted(rows, key=lambda r: r["net"], reverse=True)


def _daily(trades: list[Trade]) -> list[dict]:
    rows = sorted(_group(trades, lambda t: trading_date(t.exit_ts).isoformat()), key=_key)
    running = 0.0
    for row in rows:
        running = round(running + row["net"], 2)
        row["date"] = row.pop("key")
        row["cumulative"] = running
    return rows


def _key(row: dict) -> str:
    return row["key"]


def _summary(trades: list[Trade]) -> dict:
    """`trades` in closing order (drawdown depends on it)."""
    nets = [_net(t) for t in trades]
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n < 0]
    running = peak = drawdown = 0.0
    for n in nets:
        running += n
        peak = max(peak, running)
        drawdown = max(drawdown, peak - running)

    def mean(values: list[float]) -> float | None:
        return round(sum(values) / len(values), 2) if values else None

    return {
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "gross": round(sum(t.realized_pnl for t in trades), 2),
        "charges": round(sum(t.charges for t in trades), 2),
        "net": round(sum(nets), 2),
        "win_rate": len(wins) / len(trades) if trades else None,
        "avg_win": mean(wins),
        "avg_loss": mean(losses),
        "expectancy": mean(nets),
        "profit_factor": round(sum(wins) / -sum(losses), 2) if losses else None,
        "best": round(max(nets), 2) if nets else None,
        "worst": round(min(nets), 2) if nets else None,
        "max_drawdown": round(drawdown, 2),
    }


def _trade_row(trade: Trade, accounts: dict[int, str]) -> dict:
    legs = [leg for leg in trade.legs if leg.status == LegStatus.CLOSED.value]
    return {
        "id": trade.id,
        "account": accounts.get(trade.account_id),
        "underlying": trade.underlying,
        "expiry": trade.expiry,
        "strategy_id": trade.strategy_id,
        "template": trade.template,
        "lots": trade.lots,
        "entry_ts": trade.entry_ts,
        "exit_ts": trade.exit_ts,
        "entry_spot": trade.entry_spot,
        "exit_spot": trade.exit_spot,
        "exit_reason": trade.exit_reason,
        "entry_credit": trade.entry_credit,
        "gross": round(trade.realized_pnl, 2),
        "charges": round(trade.charges, 2),
        "net": round(_net(trade), 2),
        "legs": [
            {
                "id": leg.id,
                "label": leg.label(),
                "tradingsymbol": leg.tradingsymbol,
                "side": leg.side,
                "quantity": leg.quantity,
                "entry_price": leg.entry_price,
                "exit_price": leg.exit_price,
                "exit_ts": leg.exit_ts,
                "pnl": leg.realized_pnl,
            }
            for leg in sorted(legs, key=lambda lg: (lg.option_type, lg.strike))
        ],
    }


def pnl_report(
    session: Session,
    start: date | None = None,
    end: date | None = None,
    account: str | None = None,
    underlying: str | None = None,
) -> dict:
    accounts = dict(session.execute(select(Account.id, Account.name)).tuples().all())
    base = select(Trade).options(
        lazyload(Trade.orders),
        lazyload(Trade.events),
        selectinload(Trade.legs).lazyload(TradeLeg.orders),
    )
    if account:
        ids = [i for i, name in accounts.items() if name == account.lower()]
        base = base.where(Trade.account_id.in_(ids))
    if underlying:
        base = base.where(Trade.underlying == underlying.upper())

    stmt = base.where(Trade.status == TradeStatus.CLOSED.value, Trade.exit_ts.is_not(None))
    if start:
        stmt = stmt.where(Trade.exit_ts >= _utc(start))
    if end:
        stmt = stmt.where(Trade.exit_ts < _utc(end + timedelta(days=1)))
    closed = list(session.scalars(stmt.order_by(Trade.exit_ts, Trade.id)).all())
    still_open = session.scalars(base.where(Trade.status.in_(OPEN_STATUSES))).all()

    return {
        "start": start,
        "end": end,
        "accounts": sorted(accounts.values()),
        "summary": _summary(closed),
        "daily": _daily(closed),
        "by_underlying": _group(closed, lambda t: t.underlying),
        "by_strategy": _group(closed, lambda t: t.strategy_id),
        "by_exit_reason": _group(closed, lambda t: t.exit_reason or "UNKNOWN"),
        "open": {
            "trades": len(still_open),
            "booked": round(sum(t.realized_pnl for t in still_open), 2),
            "unrealized": round(sum(t.unrealized_pnl for t in still_open), 2),
            "charges": round(sum(t.charges for t in still_open), 2),
        },
        "trades": [_trade_row(t, accounts) for t in reversed(closed)],
    }
