"""Orders: every order ORCA sent (paper or live), newest first, with fills."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from orca.config import get_universe
from orca.db import db_session
from orca.models import Account, BrokerOrder, Trade
from orca.schemas.api import OrderOut

router = APIRouter(prefix="/orders", tags=["orders"])


def _ist_bound(d: date, end: bool = False) -> datetime:
    """Start of an IST date (or of the day after, for an inclusive end)."""
    day = d + timedelta(days=1) if end else d
    return datetime.combine(day, time.min, tzinfo=get_universe().market.tz)


def order_out(order: BrokerOrder, accounts: dict[int, str]) -> OrderOut:
    trade: Trade | None = order.trade
    leg = order.leg
    return OrderOut(
        id=order.id,
        placed_at=order.placed_at,
        gateway=order.gateway,
        account=accounts.get(trade.account_id) if trade and trade.account_id else None,
        trade_id=order.trade_id,
        leg_id=order.leg_id,
        parent_order_id=order.parent_order_id,
        underlying=trade.underlying if trade else None,
        expiry=trade.expiry if trade else None,
        strategy_id=trade.strategy_id if trade else None,
        leg=leg.label() if leg else None,
        client_order_id=order.client_order_id,
        broker_order_id=order.broker_order_id,
        exchange_order_id=order.exchange_order_id,
        tag=order.tag,
        tradingsymbol=order.tradingsymbol,
        exchange=order.exchange,
        transaction_type=order.transaction_type,
        product=order.product,
        order_type=order.order_type,
        purpose=order.purpose,
        quantity=order.quantity,
        price=order.price,
        trigger_price=order.trigger_price,
        filled_quantity=order.filled_quantity,
        average_price=order.average_price,
        status=order.status,
        message=order.message,
        fills=[
            {"id": f.id, "fill_id": f.fill_id, "qty": f.qty, "price": f.price, "ts": f.ts}
            for f in order.fills
        ],
    )


@router.get("", response_model=list[OrderOut])
def list_orders(
    start: date | None = Query(None, description="first IST date placed (default: no bound)"),
    end: date | None = Query(None, description="last IST date placed, inclusive"),
    status: list[str] | None = Query(None, description="PENDING | COMPLETE | CANCELLED | REJECTED"),
    purpose: list[str] | None = Query(None, description="ENTRY | EXIT | SL | ADJUST"),
    gateway: str | None = Query(None, description="paper | kite"),
    trade_id: int | None = Query(None),
    limit: int = Query(500, ge=1, le=5000),
    session: Session = Depends(db_session),
) -> list[OrderOut]:
    if start and end and end < start:
        raise HTTPException(400, "end is before start")
    stmt = (
        select(BrokerOrder)
        .options(selectinload(BrokerOrder.trade), selectinload(BrokerOrder.leg))
        .order_by(BrokerOrder.placed_at.desc(), BrokerOrder.id.desc())
        .limit(limit)
    )
    if start:
        stmt = stmt.where(BrokerOrder.placed_at >= _ist_bound(start))
    if end:
        stmt = stmt.where(BrokerOrder.placed_at < _ist_bound(end, end=True))
    if status:
        stmt = stmt.where(BrokerOrder.status.in_([s.upper() for s in status]))
    if purpose:
        stmt = stmt.where(BrokerOrder.purpose.in_([p.upper() for p in purpose]))
    if gateway:
        stmt = stmt.where(BrokerOrder.gateway == gateway.lower())
    if trade_id is not None:
        stmt = stmt.where(BrokerOrder.trade_id == trade_id)

    accounts = dict(session.execute(select(Account.id, Account.name)).tuples().all())
    return [order_out(o, accounts) for o in session.scalars(stmt).all()]


@router.get("/{order_id}", response_model=OrderOut)
def get_order(order_id: int, session: Session = Depends(db_session)) -> OrderOut:
    order = session.get(BrokerOrder, order_id)
    if order is None:
        raise HTTPException(404, f"order {order_id} not found")
    accounts = dict(session.execute(select(Account.id, Account.name)).tuples().all())
    return order_out(order, accounts)
