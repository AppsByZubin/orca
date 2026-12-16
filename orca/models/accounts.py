"""Trading accounts and their per-day ledger.

Every trade belongs to an account (one per broker/mode: the paper book and the
live Kite book never mix). `daily_ledger` is the account's running day sheet -
what the day-loss guardrail reads instead of re-summing trades.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from orca.models.base import Base, Money, TimestampMixin, check_in, utcnow


class Account(Base, TimestampMixin):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(48), unique=True)
    broker: Mapped[str] = mapped_column(String(8))  # kite | paper
    mode: Mapped[str] = mapped_column(String(8))  # paper | live
    capital: Mapped[float] = mapped_column(Money, default=0.0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    __table_args__ = (
        check_in("broker", ("kite", "paper"), "ck_accounts_broker"),
        check_in("mode", ("paper", "live"), "ck_accounts_mode"),
    )


class DailyLedger(Base):
    """One row per account per IST trading date."""

    __tablename__ = "daily_ledger"

    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    trading_date: Mapped[date] = mapped_column(Date, primary_key=True)  # IST calendar date
    opening_capital: Mapped[float] = mapped_column(Money, default=0.0)
    realized_pnl: Mapped[float] = mapped_column(Money, default=0.0)  # legs closed today
    charges: Mapped[float] = mapped_column(Money, default=0.0)  # charges incurred today
    peak_mtm: Mapped[float] = mapped_column(Money, default=0.0)  # best day P&L seen
    trough_mtm: Mapped[float] = mapped_column(Money, default=0.0)  # worst day P&L seen
    trades_opened: Mapped[int] = mapped_column(Integer, default=0)
    trades_closed: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    @property
    def net_realized(self) -> float:
        return self.realized_pnl - self.charges
