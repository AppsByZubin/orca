"""Captured market data - this is the raw material the ML layer trains on.

A contract's identity (keys, strike, expiry, lot size) lives once in
`instruments`; each `option_quotes` row is just one capture's numbers for one
instrument, so the table that grows by ~100k rows a day carries no strings.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from orca.models.base import Base, TimestampMixin

INSTRUMENT_TYPES = ("CE", "PE", "FUT", "IDX")

# BIGINT on Postgres; SQLite only autoincrements an INTEGER PRIMARY KEY.
BigId = BigInteger().with_variant(Integer, "sqlite")


class Instrument(Base, TimestampMixin):
    """One tradable contract. Inserted the first time a chain capture sees it;
    lot/tick size and the Kite tradingsymbol are refreshed daily from Kite's
    instrument dump, and contracts past expiry are marked inactive."""

    __tablename__ = "instruments"

    id: Mapped[int] = mapped_column(primary_key=True)
    instrument_key: Mapped[str] = mapped_column(String(64), unique=True)  # Upstox, "NSE_FO|47357"
    tradingsymbol: Mapped[str] = mapped_column(String(64), default="", index=True)  # Kite
    exchange: Mapped[str] = mapped_column(String(8), default="NFO")  # NFO | BFO | NSE | BSE
    underlying: Mapped[str] = mapped_column(String(32))
    expiry: Mapped[date | None] = mapped_column(Date, nullable=True)  # None for IDX
    strike: Mapped[float | None] = mapped_column(
        Numeric(12, 2, asdecimal=False), nullable=True
    )  # None for FUT / IDX
    option_type: Mapped[str] = mapped_column(String(3))
    lot_size: Mapped[int] = mapped_column(Integer, default=1)
    tick_size: Mapped[float] = mapped_column(Numeric(8, 2, asdecimal=False), default=0.05)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    __table_args__ = (
        CheckConstraint(
            "option_type IN ('CE', 'PE', 'FUT', 'IDX')", name="ck_instruments_option_type"
        ),
        Index("ix_instrument_contract", "underlying", "expiry", "strike", "option_type"),
    )


class ChainSnapshot(Base, TimestampMixin):
    """One capture of one underlying/expiry chain. Rows accumulate all day."""

    __tablename__ = "chain_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    underlying: Mapped[str] = mapped_column(String(32), index=True)
    expiry: Mapped[date] = mapped_column(Date, index=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    spot: Mapped[float] = mapped_column(Float)
    futures_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    atm_iv: Mapped[float | None] = mapped_column(Float, nullable=True)
    dte: Mapped[int] = mapped_column(Integer, default=0)
    source: Mapped[str] = mapped_column(String(16), default="mock")

    quotes: Mapped[list[OptionQuoteRow]] = relationship(
        back_populates="snapshot", cascade="all, delete-orphan", lazy="selectin"
    )

    __table_args__ = (
        Index("ix_chain_underlying_ts", "underlying", "ts"),
        # A unique index rather than a constraint so it can be added to an
        # existing SQLite table (see orca.migrations).
        Index("uq_chain_underlying_expiry_ts", "underlying", "expiry", "ts", unique=True),
    )


class OptionQuoteRow(Base):
    """One instrument's numbers inside a ChainSnapshot."""

    __tablename__ = "option_quotes"

    id: Mapped[int] = mapped_column(BigId, primary_key=True)
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("chain_snapshots.id", ondelete="CASCADE"))
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"), index=True)
    ltp: Mapped[float] = mapped_column(Float, default=0.0)
    bid: Mapped[float | None] = mapped_column(Float, nullable=True)
    ask: Mapped[float | None] = mapped_column(Float, nullable=True)
    volume: Mapped[int] = mapped_column(BigInteger, default=0)
    oi: Mapped[int] = mapped_column(BigInteger, default=0)
    oi_change: Mapped[int] = mapped_column(BigInteger, default=0)
    iv: Mapped[float | None] = mapped_column(Float, nullable=True)
    delta: Mapped[float | None] = mapped_column(Float, nullable=True)
    gamma: Mapped[float | None] = mapped_column(Float, nullable=True)
    theta: Mapped[float | None] = mapped_column(Float, nullable=True)
    vega: Mapped[float | None] = mapped_column(Float, nullable=True)

    snapshot: Mapped[ChainSnapshot] = relationship(back_populates="quotes")
    instrument: Mapped[Instrument] = relationship(lazy="joined", innerjoin=True)

    # Leading column of this also serves "all quotes of a snapshot".
    __table_args__ = (
        UniqueConstraint("snapshot_id", "instrument_id", name="uq_quote_snapshot_instrument"),
    )

    # -- contract fields, read through the instrument ----------------------
    @property
    def instrument_key(self) -> str:
        return self.instrument.instrument_key

    @property
    def tradingsymbol(self) -> str:
        return self.instrument.tradingsymbol

    @property
    def strike(self) -> float:
        return float(self.instrument.strike or 0.0)

    @property
    def option_type(self) -> str:
        return self.instrument.option_type


class UnderlyingDaily(Base, TimestampMixin):
    """Daily bar + vol stats per underlying; feeds IV-rank and realized-vol features."""

    __tablename__ = "underlying_daily"

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    d: Mapped[date] = mapped_column(Date, index=True)
    open: Mapped[float | None] = mapped_column(Float, nullable=True)
    high: Mapped[float | None] = mapped_column(Float, nullable=True)
    low: Mapped[float | None] = mapped_column(Float, nullable=True)
    close: Mapped[float | None] = mapped_column(Float, nullable=True)
    atm_iv_close: Mapped[float | None] = mapped_column(Float, nullable=True)
    realized_vol_20d: Mapped[float | None] = mapped_column(Float, nullable=True)

    __table_args__ = (Index("ix_daily_symbol_d", "symbol", "d", unique=True),)
