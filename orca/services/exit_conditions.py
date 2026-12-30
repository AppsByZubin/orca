"""Conditional exits: square off a trade, or chosen legs of it, at a level.

A trade can hold any number of conditions, of two kinds:

  ASSET_LTP  the underlying trades at/above `above`, or at/below `below`
  PNL        P&L reaches `target_amount`, or a loss of `stop_loss_amount`

Each covers every leg, or only `leg_ids`. A PNL condition on every leg reads the
trade's P&L after charges, like the trade's own stop and target; one on chosen
legs reads the P&L of those legs, before charges (charges are kept per trade).

The tracker checks them on each tick, whether or not the trade has auto_exit. A
condition fires once and stays fired: if a leg fails to close, later ticks try
that leg again even if the level is no longer met.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import update
from sqlalchemy.orm import Session

from orca.domain import ExitConditionKind, ExitReason, LegStatus, TradeStatus
from orca.logging_setup import get_logger
from orca.models import ExitCondition, Trade, utcnow
from orca.services.trade_service import TradeService

log = get_logger(__name__)

FIELDS = ("kind", "above", "below", "target_amount", "stop_loss_amount", "leg_ids")
LEVELS = {ExitReason.TARGET: "good", ExitReason.STOP: "bad", ExitReason.SPOT: "warn"}


class ConditionError(ValueError):
    """The condition cannot be set on this trade as it stands."""


@dataclass
class Hit:
    """A condition the tracker has to act on this tick."""

    condition: ExitCondition
    reason: ExitReason
    level: str
    code: str
    message: str


# -- editing ----------------------------------------------------------------
def save(trade: Trade, spec: dict, condition: ExitCondition | None = None) -> ExitCondition:
    """Add a condition to a trade, or replace the terms of an existing one."""
    if trade.status in {TradeStatus.CLOSED.value, TradeStatus.REJECTED.value}:
        raise ConditionError(f"trade {trade.id} is {trade.status}")
    if condition is not None and condition.triggered_at is not None:
        raise ConditionError(f"exit condition {condition.id} has already triggered")
    live = {
        leg.id
        for leg in trade.legs
        if leg.status in {LegStatus.PENDING.value, LegStatus.OPEN.value}
    }
    unknown = sorted(set(spec["leg_ids"]) - live)
    if unknown:
        raise ConditionError(f"leg(s) {unknown} are not open legs of trade {trade.id}")

    if condition is None:
        condition = ExitCondition()
        trade.exit_conditions.append(condition)
    for name in FIELDS:
        setattr(condition, name, spec[name])
    condition.leg_ids = sorted(set(spec["leg_ids"]))
    return condition


# -- checking ---------------------------------------------------------------
def due(trade: Trade, spot: float | None, total: float, marked: set[int]) -> list[Hit]:
    """The conditions to act on: levels reached at these prices, plus any that
    fired earlier and still have a leg open. `marked` holds the ids of the legs
    that got a price this tick."""
    hits = []
    for condition in trade.exit_conditions:
        if not condition.open_legs:
            continue
        hit = (
            _reached(trade, condition, spot, total, marked)
            if condition.triggered_at is None
            else _unfinished(condition)
        )
        if hit is not None:
            hits.append(hit)
    return hits


def _reached(
    trade: Trade, c: ExitCondition, spot: float | None, total: float, marked: set[int]
) -> Hit | None:
    def hit(reason: ExitReason, what: str) -> Hit:
        message = f"conditional exit: {what}"
        return Hit(c, reason, LEVELS[reason], f"condition_{c.id}", message)

    if c.kind == ExitConditionKind.ASSET_LTP.value:
        if not spot:
            return None
        if c.above is not None and spot >= c.above:
            return hit(
                ExitReason.SPOT, f"{trade.underlying} LTP {spot:,.2f} at or above {c.above:,.2f}"
            )
        if c.below is not None and spot <= c.below:
            return hit(
                ExitReason.SPOT, f"{trade.underlying} LTP {spot:,.2f} at or below {c.below:,.2f}"
            )
        return None

    # A leg with no price is missing from the total, which could then look like
    # a profit or a loss that is not there.
    if any(leg.id not in marked for leg in c.open_legs):
        return None
    pnl, whose = total, "P&L"
    if c.leg_ids:
        pnl = sum(leg.realized_pnl + leg.unrealized_pnl for leg in c.legs)
        whose = f"P&L of {', '.join(leg.label() for leg in c.legs)}"
    if c.target_amount is not None and pnl >= c.target_amount:
        return hit(ExitReason.TARGET, f"{whose} {pnl:,.0f} reached target {c.target_amount:,.0f}")
    if c.stop_loss_amount is not None and pnl <= -c.stop_loss_amount:
        return hit(ExitReason.STOP, f"{whose} {pnl:,.0f} reached stop {-c.stop_loss_amount:,.0f}")
    return None


def _unfinished(c: ExitCondition) -> Hit:
    waiting = sum(leg.exit_pending for leg in c.open_legs)
    message = f"conditional exit left {len(c.open_legs)} leg(s) open"
    if waiting:
        message += f", {waiting} exit order(s) not confirmed by the broker"
    return Hit(c, ExitReason(c.trigger_reason), "bad", "exit_incomplete", message)


# -- acting -----------------------------------------------------------------
def fire(session: Session, trades: TradeService, trade: Trade, hit: Hit) -> None:
    """Square off the condition's open legs, sold ones first."""
    condition = hit.condition
    if not condition.open_legs:
        return  # an earlier condition closed them this tick
    if condition.triggered_at is None and not _claim(session, hit):
        log.info("exit condition %s: already fired or removed elsewhere", condition.id)
        return
    leg_ids = [leg.id for leg in condition.open_legs if not leg.exit_pending]
    if not leg_ids:
        return
    log.info("trade %s: %s - closing leg(s) %s", trade.id, hit.message, leg_ids)
    trades.exit_legs(session, trade, leg_ids, reason=hit.reason.value.lower())


def _claim(session: Session, hit: Hit) -> bool:
    """Mark the condition as fired, before any order goes out. False if another
    process got there first (the worker's tick and a manual "mark now" can
    overlap) or it was deleted: then the exit is not ours to send."""
    result = session.execute(
        update(ExitCondition)
        .where(ExitCondition.id == hit.condition.id, ExitCondition.triggered_at.is_(None))
        .values(triggered_at=utcnow(), trigger_reason=hit.reason.value, trigger_note=hit.message)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        return False
    session.refresh(hit.condition, ["triggered_at", "trigger_reason", "trigger_note"])
    return True
