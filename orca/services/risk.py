"""Pre-trade guardrails. Everything here is a hard block, not a suggestion."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from orca.config import get_settings
from orca.domain import Candidate, TradeStatus
from orca.execution import get_gateway
from orca.models import Trade
from orca.services import accounts


def open_trade_count(session: Session) -> int:
    return len(
        session.scalars(
            select(Trade).where(
                Trade.status.in_(
                    [TradeStatus.OPEN.value, TradeStatus.PENDING.value, TradeStatus.CLOSING.value]
                )
            )
        ).all()
    )


def day_pnl(session: Session, account_id: int | None = None) -> float:
    """Today's P&L for the account (default: the current gateway's), read from
    daily_ledger: realized today - charges today + open unrealized."""
    if account_id is None:
        account_id = accounts.account_for_gateway(session, get_gateway()).id
    return accounts.day_mtm(session, account_id)


def day_loss_breached(session: Session, account_id: int | None = None) -> tuple[bool, float]:
    settings = get_settings()
    pnl = day_pnl(session, account_id)
    return (pnl <= -abs(settings.max_day_loss), pnl)


def check_candidate(session: Session, candidate: Candidate, lots: int) -> list[str]:
    """Return a list of violations; empty means the trade may proceed."""
    settings = get_settings()
    problems: list[str] = []

    if lots > settings.max_lots_per_trade:
        problems.append(
            f"{lots} lots exceeds ORCA_MAX_LOTS_PER_TRADE={settings.max_lots_per_trade}"
        )
    if open_trade_count(session) >= settings.max_open_trades:
        problems.append(f"already at ORCA_MAX_OPEN_TRADES={settings.max_open_trades}")

    account = accounts.account_for_gateway(session, get_gateway())
    breached, pnl = day_loss_breached(session, account.id)
    if breached:
        problems.append(f"day loss limit hit (P&L {pnl:,.0f})")

    control = accounts.entry_block(session, candidate.underlying, candidate.strategy_id, account.id)
    if control is not None:
        problems.append(accounts.describe_block(control))

    if candidate.max_loss is None and candidate.margin_estimate is None:
        problems.append("undefined risk and no margin estimate")

    return problems


def recent_entry_exists(session: Session, underlying: str, minutes: int = 5) -> bool:
    """Crude duplicate-entry guard."""
    cutoff = datetime.now(UTC) - timedelta(minutes=minutes)
    return bool(
        session.scalars(
            select(Trade).where(Trade.underlying == underlying, Trade.created_at >= cutoff)
        ).first()
    )
