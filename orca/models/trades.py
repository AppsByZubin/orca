"""Multi-leg trade book: Trade -> TradeLeg -> BrokerOrder -> OrderFill, plus
MTM history (trade_snapshots) and the audit log (trade_events).

A Trade is the *strategy* (e.g. one NIFTY short strangle). Everything about
P&L, greeks and exits is aggregated at this level, which is what makes
multi-leg tracking work: legs can be exited independently, but risk is always
read as one position.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from orca.domain import (
    ExitConditionKind,
    ExitReason,
    LegStatus,
    OrderPurpose,
    OrderStatus,
    Side,
    TradeEventKind,
    TradeStatus,
)
from orca.models.base import Base, Money, Price, TimestampMixin, check_in, utcnow

ALERT_HISTORY = 25  # how many recent events Trade.alerts exposes


class Trade(Base, TimestampMixin):
    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(primary_key=True)
    underlying: Mapped[str] = mapped_column(String(32), index=True)
    expiry: Mapped[date] = mapped_column(Date, index=True)
    strategy_id: Mapped[str] = mapped_column(String(48), default="manual")
    template: Mapped[str] = mapped_column(String(48), default="custom")
    status: Mapped[str] = mapped_column(String(16), default=TradeStatus.DRAFT.value, index=True)

    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("accounts.id"), nullable=True, index=True
    )
    signal_id: Mapped[int | None] = mapped_column(ForeignKey("signals.id"), nullable=True)
    lots: Mapped[int] = mapped_column(Integer, default=1)
    lot_size: Mapped[int] = mapped_column(Integer, default=1)

    entry_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    entry_spot: Mapped[float | None] = mapped_column(Price, nullable=True)
    exit_spot: Mapped[float | None] = mapped_column(Price, nullable=True)
    exit_reason: Mapped[str | None] = mapped_column(String(8), nullable=True)

    # Cash: credit is positive when premium was received.
    entry_credit: Mapped[float] = mapped_column(Money, default=0.0)  # total, all lots
    realized_pnl: Mapped[float] = mapped_column(Money, default=0.0)
    unrealized_pnl: Mapped[float] = mapped_column(Money, default=0.0)
    charges: Mapped[float] = mapped_column(Money, default=0.0)
    margin_blocked: Mapped[float | None] = mapped_column(Money, nullable=True)

    # Risk management
    stop_loss_amount: Mapped[float | None] = mapped_column(Money, nullable=True)  # abs INR loss
    target_amount: Mapped[float | None] = mapped_column(Money, nullable=True)  # abs INR profit
    trail_to_breakeven: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_exit: Mapped[bool] = mapped_column(Boolean, default=False)
    max_profit_seen: Mapped[float] = mapped_column(Money, default=0.0)
    max_loss_seen: Mapped[float] = mapped_column(Money, default=0.0)

    # Live aggregates, refreshed by the tracker
    net_delta: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_gamma: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_theta: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_vega: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_tracked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)

    legs: Mapped[list[TradeLeg]] = relationship(
        back_populates="trade", cascade="all, delete-orphan", lazy="selectin"
    )
    orders: Mapped[list[BrokerOrder]] = relationship(
        back_populates="trade", cascade="all, delete-orphan", lazy="selectin"
    )
    events: Mapped[list[TradeEvent]] = relationship(
        back_populates="trade",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="TradeEvent.id",
    )
    exit_conditions: Mapped[list[ExitCondition]] = relationship(
        back_populates="trade",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="ExitCondition.id",
    )

    __table_args__ = (
        Index("ix_trade_status_underlying", "status", "underlying"),
        check_in("exit_reason", [r.value for r in ExitReason], "ck_trades_exit_reason"),
    )

    # -- derived ---------------------------------------------------------
    @property
    def total_pnl(self) -> float:
        return self.realized_pnl + self.unrealized_pnl - self.charges

    @property
    def is_open(self) -> bool:
        return self.status in {
            TradeStatus.OPEN.value,
            TradeStatus.PENDING.value,
            TradeStatus.CLOSING.value,
        }

    @property
    def open_legs(self) -> list[TradeLeg]:
        return [leg for leg in self.legs if leg.status == LegStatus.OPEN.value]

    @property
    def alerts(self) -> list[dict]:
        """Recent events in the {level, code, message, ts} shape the API serves."""
        return [e.as_alert() for e in self.events][-ALERT_HISTORY:]

    def log_event(
        self,
        kind: TradeEventKind,
        message: str,
        *,
        level: str = "info",
        code: str | None = None,
        leg: TradeLeg | None = None,
        **extra,  # noqa: ANN003
    ) -> TradeEvent:
        event = TradeEvent(
            kind=kind.value,
            leg_id=leg.id if leg is not None else None,
            ts=utcnow(),
            payload={"level": level, "code": code or kind.value.lower(), "message": message}
            | extra,
        )
        self.events.append(event)
        return event


class TradeLeg(Base, TimestampMixin):
    __tablename__ = "trade_legs"

    id: Mapped[int] = mapped_column(primary_key=True)
    trade_id: Mapped[int] = mapped_column(ForeignKey("trades.id", ondelete="CASCADE"), index=True)

    instrument_id: Mapped[int | None] = mapped_column(
        ForeignKey("instruments.id"), nullable=True, index=True
    )
    # Denormalised from instruments for display and for legs with no instrument row.
    instrument_key: Mapped[str] = mapped_column(String(64), default="")  # feed id (Upstox)
    tradingsymbol: Mapped[str] = mapped_column(String(64), default="")  # order id (Kite)
    exchange: Mapped[str] = mapped_column(String(8), default="NFO")
    strike: Mapped[float] = mapped_column(Float)
    option_type: Mapped[str] = mapped_column(String(2))
    side: Mapped[str] = mapped_column(String(4))
    lots: Mapped[int] = mapped_column(Integer, default=1)
    lot_size: Mapped[int] = mapped_column(Integer, default=1)
    quantity: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(12), default=LegStatus.PENDING.value)

    entry_price: Mapped[float | None] = mapped_column(Price, nullable=True)
    exit_price: Mapped[float | None] = mapped_column(Price, nullable=True)
    ltp: Mapped[float | None] = mapped_column(Price, nullable=True)
    realized_pnl: Mapped[float] = mapped_column(Money, default=0.0)
    unrealized_pnl: Mapped[float] = mapped_column(Money, default=0.0)

    iv: Mapped[float | None] = mapped_column(Float, nullable=True)
    delta: Mapped[float | None] = mapped_column(Float, nullable=True)
    gamma: Mapped[float | None] = mapped_column(Float, nullable=True)
    theta: Mapped[float | None] = mapped_column(Float, nullable=True)
    vega: Mapped[float | None] = mapped_column(Float, nullable=True)

    entry_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    trade: Mapped[Trade] = relationship(back_populates="legs")
    orders: Mapped[list[BrokerOrder]] = relationship(back_populates="leg", lazy="selectin")

    @property
    def sign(self) -> int:
        return Side(self.side).sign

    def mark(self, price: float) -> float:
        """Set LTP and return this leg's unrealized P&L in rupees."""
        self.ltp = price
        if self.entry_price is None or self.status != LegStatus.OPEN.value:
            self.unrealized_pnl = 0.0
        else:
            self.unrealized_pnl = (price - self.entry_price) * self.sign * self.quantity
        return self.unrealized_pnl

    @property
    def exit_pending(self) -> bool:
        """An exit order is with the broker but not confirmed filled: sending
        another could close the leg twice."""
        return any(
            o.purpose == OrderPurpose.EXIT.value and o.status == OrderStatus.PENDING.value
            for o in self.orders
        )

    def label(self) -> str:
        return f"{self.side} {int(self.strike)}{self.option_type}"


class ExitCondition(Base, TimestampMixin):
    """A standing instruction to square off a trade, or some of its legs, once
    the underlying or the P&L reaches a level. A trade can hold several; each
    fires once, on its own (see orca.services.exit_conditions)."""

    __tablename__ = "exit_conditions"

    id: Mapped[int] = mapped_column(primary_key=True)
    trade_id: Mapped[int] = mapped_column(ForeignKey("trades.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(12))

    # ASSET_LTP: either level, or both for "leaves this range"
    above: Mapped[float | None] = mapped_column(Price, nullable=True)
    below: Mapped[float | None] = mapped_column(Price, nullable=True)
    # PNL: rupees, both positive (as on Trade)
    target_amount: Mapped[float | None] = mapped_column(Money, nullable=True)
    stop_loss_amount: Mapped[float | None] = mapped_column(Money, nullable=True)

    leg_ids: Mapped[list[int]] = mapped_column(JSON, default=list)  # empty = every leg

    triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    trigger_reason: Mapped[str | None] = mapped_column(String(8), nullable=True)  # ExitReason
    trigger_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    trade: Mapped[Trade] = relationship(back_populates="exit_conditions")

    __table_args__ = (
        check_in("kind", [k.value for k in ExitConditionKind], "ck_exit_conditions_kind"),
    )

    @property
    def legs(self) -> list[TradeLeg]:
        """The legs this condition squares off, whatever their status."""
        return [leg for leg in self.trade.legs if not self.leg_ids or leg.id in self.leg_ids]

    @property
    def open_legs(self) -> list[TradeLeg]:
        return [leg for leg in self.legs if leg.status == LegStatus.OPEN.value]

    @property
    def status(self) -> str:
        """ACTIVE (watching), TRIGGERED, or LAPSED (its legs closed some other way)."""
        if self.triggered_at is not None:
            return "TRIGGERED"
        live = {LegStatus.PENDING.value, LegStatus.OPEN.value}
        return "ACTIVE" if any(leg.status in live for leg in self.legs) else "LAPSED"


class BrokerOrder(Base, TimestampMixin):
    """Audit trail of every order ORCA sent (paper or live)."""

    __tablename__ = "broker_orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    trade_id: Mapped[int | None] = mapped_column(
        ForeignKey("trades.id", ondelete="CASCADE"), nullable=True, index=True
    )
    leg_id: Mapped[int | None] = mapped_column(
        ForeignKey("trade_legs.id", ondelete="CASCADE"), nullable=True, index=True
    )
    # The order this one modifies / cancels / replaces, if any.
    parent_order_id: Mapped[int | None] = mapped_column(
        ForeignKey("broker_orders.id", ondelete="SET NULL"), nullable=True
    )
    gateway: Mapped[str] = mapped_column(String(16), default="paper")
    # Ours, generated before sending: a retry with the same id is the same order.
    client_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    broker_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    exchange_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tag: Mapped[str | None] = mapped_column(String(32), nullable=True)  # Kite order tag
    tradingsymbol: Mapped[str] = mapped_column(String(64), default="")
    exchange: Mapped[str] = mapped_column(String(8), default="NFO")
    transaction_type: Mapped[str] = mapped_column(String(4), default="SELL")
    product: Mapped[str] = mapped_column(String(8), default="NRML")
    order_type: Mapped[str] = mapped_column(String(8), default="MARKET")
    quantity: Mapped[int] = mapped_column(Integer, default=0)
    price: Mapped[float | None] = mapped_column(Price, nullable=True)
    trigger_price: Mapped[float | None] = mapped_column(Price, nullable=True)
    filled_quantity: Mapped[int] = mapped_column(Integer, default=0)
    average_price: Mapped[float | None] = mapped_column(Price, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    purpose: Mapped[str] = mapped_column(String(12), default=OrderPurpose.ENTRY.value)

    trade: Mapped[Trade | None] = relationship(back_populates="orders")
    leg: Mapped[TradeLeg | None] = relationship(back_populates="orders")
    fills: Mapped[list[OrderFill]] = relationship(
        back_populates="order", cascade="all, delete-orphan", lazy="selectin"
    )

    # Unique indexes (not constraints) so they can be added to existing tables.
    __table_args__ = (
        check_in("purpose", [p.value for p in OrderPurpose], "ck_broker_orders_purpose"),
        Index("uq_broker_orders_client_order_id", "client_order_id", unique=True),
        Index("uq_broker_orders_gateway_order", "gateway", "broker_order_id", unique=True),
    )


class OrderFill(Base):
    """One execution against a BrokerOrder - an order can fill in pieces."""

    __tablename__ = "order_fills"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("broker_orders.id", ondelete="CASCADE"), index=True
    )
    fill_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # Kite trade_id
    qty: Mapped[int] = mapped_column(Integer)
    price: Mapped[float] = mapped_column(Price)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    order: Mapped[BrokerOrder] = relationship(back_populates="fills")

    __table_args__ = (Index("uq_order_fills_order_fill", "order_id", "fill_id", unique=True),)


class TradeSnapshot(Base):
    """Time series of a trade's MTM - drives the P&L chart and ML outcome labels."""

    __tablename__ = "trade_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    trade_id: Mapped[int] = mapped_column(ForeignKey("trades.id", ondelete="CASCADE"), index=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    spot: Mapped[float | None] = mapped_column(Float, nullable=True)
    mtm: Mapped[float] = mapped_column(Float, default=0.0)
    net_delta: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_theta: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_vega: Mapped[float | None] = mapped_column(Float, nullable=True)
    leg_marks: Mapped[dict] = mapped_column(JSON, default=dict)  # {leg_id: ltp}

    __table_args__ = (Index("ix_trade_snapshot_trade_ts", "trade_id", "ts"),)


class TradeEvent(Base):
    """Append-only audit log of a trade: entries, exits, rule hits, alerts, notes."""

    __tablename__ = "trade_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    trade_id: Mapped[int] = mapped_column(ForeignKey("trades.id", ondelete="CASCADE"))
    leg_id: Mapped[int | None] = mapped_column(
        ForeignKey("trade_legs.id", ondelete="SET NULL"), nullable=True
    )
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    kind: Mapped[str] = mapped_column(String(12))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)  # level, code, message, ...

    trade: Mapped[Trade] = relationship(back_populates="events")

    __table_args__ = (
        check_in("kind", [k.value for k in TradeEventKind], "ck_trade_events_kind"),
        Index("ix_trade_events_trade_ts", "trade_id", "ts"),
    )

    def as_alert(self) -> dict:
        p = self.payload or {}
        return {
            "level": p.get("level", "info"),
            "code": p.get("code", self.kind.lower()),
            "message": p.get("message", self.kind),
            "ts": self.ts.isoformat() if self.ts else None,
        }
