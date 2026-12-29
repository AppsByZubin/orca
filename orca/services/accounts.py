"""Accounts, the per-day ledger, and runtime controls (kill switch / order block).

An account is picked by the order gateway: the paper gateway books to the
"paper" account, Kite to "kite". The ledger row for (account, IST date) is
updated as things happen - charges on entry, realized P&L as legs close, the
day's MTM range on every tracker pass - so the day-loss check is one row read.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import Session

from orca.config import get_universe
from orca.domain import ControlScope, TradeStatus
from orca.models import Account, DailyLedger, RuntimeControl, Trade
from orca.models.ops import GLOBAL_KEY

OPEN_STATUSES = (TradeStatus.OPEN.value, TradeStatus.PENDING.value, TradeStatus.CLOSING.value)


def trading_date(at: datetime | None = None) -> date:
    tz = get_universe().market.tz
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=UTC)  # SQLite hands UTC timestamps back naive
    return (at.astimezone(tz) if at else datetime.now(tz)).date()


# -- accounts ------------------------------------------------------------------
def account_for_gateway(session: Session, gateway) -> Account:  # noqa: ANN001 - OrderGateway
    """The account a gateway books to; created on first use."""
    broker = "kite" if gateway.name == "kite" else "paper"
    return ensure_account(session, broker, live=bool(getattr(gateway, "live", False)))


def ensure_account(session: Session, broker: str, live: bool = False) -> Account:
    name = broker
    account = session.scalar(select(Account).where(Account.name == name))
    if account is None:
        account = Account(name=name, broker=broker, mode="live" if live else "paper", capital=0.0)
        session.add(account)
        session.flush()
    return account


# -- ledger --------------------------------------------------------------------
def ledger_for(session: Session, account_id: int, day: date | None = None) -> DailyLedger:
    """Get or open the ledger row. Opening capital = account capital plus every
    earlier day's net realized P&L."""
    day = day or trading_date()
    row = session.get(DailyLedger, (account_id, day))
    if row is not None:
        return row
    account = session.get(Account, account_id)
    carried = session.scalar(
        select(func.coalesce(func.sum(DailyLedger.realized_pnl - DailyLedger.charges), 0.0)).where(
            DailyLedger.account_id == account_id, DailyLedger.trading_date < day
        )
    )
    row = DailyLedger(
        account_id=account_id,
        trading_date=day,
        opening_capital=round((account.capital if account else 0.0) + float(carried or 0.0), 2),
        realized_pnl=0.0,
        charges=0.0,
        peak_mtm=0.0,
        trough_mtm=0.0,
        trades_opened=0,
        trades_closed=0,
    )
    session.add(row)
    session.flush()
    return row


def record_entry(session: Session, trade: Trade, charges: float) -> None:
    if trade.account_id is None:
        return
    row = ledger_for(session, trade.account_id)
    row.charges = round(row.charges + charges, 2)
    if trade.status == TradeStatus.OPEN.value:
        row.trades_opened += 1


def record_leg_exit(
    session: Session, trade: Trade, realized: float, charges: float, day: date | None = None
) -> None:
    """Book a closed leg on `day` (default today). Booking a past day - an
    expiry settled late - also moves the opening capital of the days after it."""
    if trade.account_id is None:
        return
    row = ledger_for(session, trade.account_id, day)
    row.realized_pnl = round(row.realized_pnl + realized, 2)
    row.charges = round(row.charges + charges, 2)
    later = session.scalars(
        select(DailyLedger).where(
            DailyLedger.account_id == trade.account_id,
            DailyLedger.trading_date > row.trading_date,
        )
    )
    for after in later:
        after.opening_capital = round(after.opening_capital + realized - charges, 2)


def record_close(session: Session, trade: Trade, day: date | None = None) -> None:
    if trade.account_id is None:
        return
    ledger_for(session, trade.account_id, day).trades_closed += 1


def day_mtm(session: Session, account_id: int) -> float:
    """Today's P&L: realized today - charges today + open positions' unrealized."""
    row = ledger_for(session, account_id)
    unrealized = session.scalar(
        select(func.coalesce(func.sum(Trade.unrealized_pnl), 0.0)).where(
            Trade.account_id == account_id, Trade.status.in_(OPEN_STATUSES)
        )
    )
    return round(row.net_realized + float(unrealized or 0.0), 2)


def update_mtm_range(session: Session, account_id: int) -> float:
    """Called after a tracker pass: widen the day's peak/trough with the current MTM."""
    mtm = day_mtm(session, account_id)
    row = ledger_for(session, account_id)
    row.peak_mtm = max(row.peak_mtm, mtm)
    row.trough_mtm = min(row.trough_mtm, mtm)
    return mtm


# -- runtime controls ------------------------------------------------------------
def entry_block(
    session: Session,
    underlying: str | None = None,
    strategy_id: str | None = None,
    account_id: int | None = None,
) -> RuntimeControl | None:
    """The first control that forbids a new entry for this trade, if any."""
    keys = [(ControlScope.GLOBAL.value, GLOBAL_KEY)]
    if underlying:
        keys.append((ControlScope.UNDERLYING.value, underlying))
    if strategy_id:
        keys.append((ControlScope.STRATEGY.value, strategy_id))
    if account_id is not None:
        keys.append((ControlScope.ACCOUNT.value, str(account_id)))
    return session.scalar(
        select(RuntimeControl)
        .where(
            tuple_(RuntimeControl.scope, RuntimeControl.scope_key).in_(keys),
            RuntimeControl.kill_enabled.is_(True) | RuntimeControl.block_new_orders.is_(True),
        )
        .order_by(RuntimeControl.scope)
    )


def describe_block(control: RuntimeControl) -> str:
    what = "kill switch" if control.kill_enabled else "order block"
    where = (
        control.scope if control.scope_key == GLOBAL_KEY else f"{control.scope} {control.scope_key}"
    )
    return f"{what} on {where}" + (f": {control.reason}" if control.reason else "")
