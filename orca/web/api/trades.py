"""Trade book: create, enter, track, adjust, exit."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from orca.analytics.greeks import year_fraction
from orca.analytics.payoff import payoff_profile
from orca.config import get_universe
from orca.db import db_session
from orca.domain import LegStatus, OptionType, Side, TradeStatus
from orca.feeds import FeedError, feed_is_fallback
from orca.jobs.scheduler import is_market_open
from orca.models import ExitCondition, Signal, Trade, TradeSnapshot
from orca.schemas import (
    CustomAdjustOut,
    CustomAdjustRequest,
    CustomLegIn,
    CustomLegsRequest,
    CustomPreviewOut,
    CustomTradeRequest,
    ExitConditionIn,
    ExitLegsRequest,
    ManualTradeRequest,
    PayoffOut,
    PositionOut,
    TradeFromSignalRequest,
    TradeOut,
    TradeUpdateRequest,
    custom_to_out,
    position_to_out,
    structure_to_out,
    trade_to_out,
)
from orca.services import exit_conditions
from orca.services.accounts import trading_date
from orca.services.custom_trade import (
    CustomBuild,
    CustomLeg,
    CustomTradeError,
    adjust_custom,
    build_custom,
)
from orca.services.risk import check_candidate
from orca.services.settlement import settle_expired, settle_if_expired
from orca.services.tracker import Tracker, portfolio_summary
from orca.services.trade_service import (
    EntryBlocked,
    TradeService,
    candidate_from_signal,
    get_trade,
    list_trades,
)

router = APIRouter(tags=["trades"])
IST = ZoneInfo("Asia/Kolkata")


@router.get("/trades", response_model=list[TradeOut])
def get_trades(
    status: str | None = Query(None, description="open | CLOSED | DRAFT ..."),
    limit: int = Query(100, ge=1, le=500),
    session: Session = Depends(db_session),
) -> list[TradeOut]:
    return [trade_to_out(t) for t in list_trades(session, status=status, limit=limit)]


@router.get("/trades/{trade_id}", response_model=TradeOut)
def get_one(trade_id: int, session: Session = Depends(db_session)) -> TradeOut:
    trade = get_trade(session, trade_id)
    if trade is None:
        raise HTTPException(404, f"trade {trade_id} not found")
    return trade_to_out(trade)


@router.post("/trades/from-signal", response_model=TradeOut)
def from_signal(
    request: TradeFromSignalRequest, session: Session = Depends(db_session)
) -> TradeOut:
    signal = session.scalar(select(Signal).where(Signal.id == request.signal_id))
    if signal is None:
        raise HTTPException(404, f"signal {request.signal_id} not found")

    candidate = candidate_from_signal(signal)
    violations = check_candidate(session, candidate, request.lots)
    if violations:
        raise HTTPException(409, {"error": "risk checks failed", "violations": violations})

    service = TradeService()
    trade = service.create_from_candidate(
        session,
        candidate,
        lots=request.lots,
        auto_exit=request.auto_exit,
        signal_id=signal.id,
        notes=request.notes,
    )
    signal.taken = True
    if request.place:
        _enter(session, service, trade)
    session.commit()
    return trade_to_out(trade)


@router.post("/trades/manual", response_model=TradeOut)
def manual(request: ManualTradeRequest, session: Session = Depends(db_session)) -> TradeOut:
    service = TradeService()
    try:
        trade = service.create_manual(
            session,
            underlying_symbol=request.underlying,
            expiry=request.expiry,
            legs=[leg.model_dump() for leg in request.legs],
            lots=request.lots,
            strategy_id=request.strategy_id,
            auto_exit=request.auto_exit,
        )
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    if request.place:
        _enter(session, service, trade)
    session.commit()
    return trade_to_out(trade)


@router.post("/trades/custom/preview", response_model=CustomPreviewOut)
def custom_preview(
    request: CustomLegsRequest, session: Session = Depends(db_session)
) -> CustomPreviewOut:
    """Price a hand-built leg set off the live chain: payoff, greeks, margin,
    and the risk checks placing it would run. Nothing is stored."""
    build = _build_custom(request)
    return custom_to_out(build, _custom_violations(session, build))


@router.post("/trades/custom/adjust", response_model=CustomAdjustOut)
def custom_adjust(request: CustomAdjustRequest) -> CustomAdjustOut:
    """Shift the whole position, widen/narrow the sold body, move the
    hedges (each in strike steps), or scale every leg's lots together.
    Returns the new legs; price them with /trades/custom/preview."""
    underlying = _underlying(request.underlying)
    try:
        legs, structure = adjust_custom(
            underlying,
            request.expiry,
            _custom_legs(request),
            shift=request.shift,
            width=request.width,
            hedge=request.hedge,
            lots=request.lots,
        )
    except CustomTradeError as exc:
        raise HTTPException(422, str(exc)) from exc
    except FeedError as exc:
        raise HTTPException(502, f"feed error: {exc}") from exc
    return CustomAdjustOut(
        legs=[
            CustomLegIn(
                strike=leg.strike,
                option_type=leg.option_type.value,
                side=leg.side.value,
                lots=leg.lots,
            )
            for leg in legs
        ],
        structure=structure_to_out(structure),
    )


@router.post("/trades/custom", response_model=TradeOut)
def custom_trade(request: CustomTradeRequest, session: Session = Depends(db_session)) -> TradeOut:
    """Re-price the legs, run the risk checks, then create (and by default
    enter) the trade. Entry is a market basket, like every ORCA entry."""
    build = _build_custom(request)
    violations = _custom_violations(session, build)
    if violations:
        raise HTTPException(409, {"error": "risk checks failed", "violations": violations})
    service = TradeService()
    trade = service.create_custom(session, build, auto_exit=request.auto_exit, notes=request.notes)
    _apply_limits(trade, request)
    if request.place:
        _enter(session, service, trade)
        _apply_limits(trade, request)  # entry re-derives the defaults from the fills
    session.commit()
    return trade_to_out(trade)


def _underlying(symbol: str):  # noqa: ANN202 - config.Underlying
    try:
        return get_universe().get(symbol)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc


def _custom_legs(request: CustomLegsRequest) -> list[CustomLeg]:
    return [
        CustomLeg(
            strike=leg.strike,
            option_type=OptionType(leg.option_type),
            side=Side(leg.side),
            lots=leg.lots,
        )
        for leg in request.legs
    ]


def _build_custom(request: CustomLegsRequest) -> CustomBuild:
    underlying = _underlying(request.underlying)
    try:
        build = build_custom(underlying, request.expiry, _custom_legs(request))
    except CustomTradeError as exc:
        raise HTTPException(422, str(exc)) from exc
    except FeedError as exc:
        raise HTTPException(502, f"feed error: {exc}") from exc
    if not is_market_open():
        build.warnings.append(
            "market is closed: a live broker rejects market orders now; "
            "paper fills at the last traded price"
        )
    return build


def _custom_violations(session: Session, build: CustomBuild) -> list[str]:
    problems = check_candidate(session, build.candidate, build.size_lots)
    if feed_is_fallback():
        problems.append(
            "prices are simulated: no current Upstox token, so the mock feed is standing in"
        )
    return problems


def _apply_limits(trade: Trade, request: CustomTradeRequest) -> None:
    if request.stop_loss_amount is not None:
        trade.stop_loss_amount = request.stop_loss_amount
    if request.target_amount is not None:
        trade.target_amount = request.target_amount


@router.post("/trades/{trade_id}/enter", response_model=TradeOut)
def enter(trade_id: int, session: Session = Depends(db_session)) -> TradeOut:
    trade = get_trade(session, trade_id)
    if trade is None:
        raise HTTPException(404, f"trade {trade_id} not found")
    if trade.status != TradeStatus.DRAFT.value:
        raise HTTPException(409, f"trade {trade_id} is {trade.status}, not DRAFT")
    _enter(session, TradeService(), trade)
    session.commit()
    return trade_to_out(trade)


@router.patch("/trades/{trade_id}", response_model=TradeOut)
def update(
    trade_id: int, request: TradeUpdateRequest, session: Session = Depends(db_session)
) -> TradeOut:
    trade = get_trade(session, trade_id)
    if trade is None:
        raise HTTPException(404, f"trade {trade_id} not found")
    for field, value in request.model_dump(exclude_unset=True).items():
        setattr(trade, field, value)
    session.commit()
    return trade_to_out(trade)


@router.post("/trades/{trade_id}/exit", response_model=TradeOut)
def exit_trade(
    trade_id: int, reason: str = "manual", session: Session = Depends(db_session)
) -> TradeOut:
    trade = get_trade(session, trade_id)
    if trade is None:
        raise HTTPException(404, f"trade {trade_id} not found")
    if _settled_instead(session, trade):
        return trade_to_out(trade)
    TradeService().exit_trade(session, trade, reason=reason)
    session.commit()
    return trade_to_out(trade)


@router.post("/trades/{trade_id}/legs/{leg_id}/exit", response_model=TradeOut)
def exit_leg(
    trade_id: int, leg_id: int, reason: str = "manual-leg", session: Session = Depends(db_session)
) -> TradeOut:
    """Close one leg only - how a strangle gets converted into a naked short."""
    trade = get_trade(session, trade_id)
    if trade is None:
        raise HTTPException(404, f"trade {trade_id} not found")
    leg = next((lg for lg in trade.legs if lg.id == leg_id), None)
    if leg is None:
        raise HTTPException(404, f"leg {leg_id} not on trade {trade_id}")
    if _settled_instead(session, trade):
        return trade_to_out(trade)
    service = TradeService()
    service.exit_leg(session, leg, reason=reason)
    service.finish_if_flat(session, trade, reason=reason)
    session.commit()
    return trade_to_out(trade)


@router.post("/trades/{trade_id}/exit-legs", response_model=TradeOut)
def exit_legs(
    trade_id: int, request: ExitLegsRequest, session: Session = Depends(db_session)
) -> TradeOut:
    """Close a chosen set of legs in one go - sold legs first, hedges last."""
    trade = get_trade(session, trade_id)
    if trade is None:
        raise HTTPException(404, f"trade {trade_id} not found")
    if _settled_instead(session, trade):
        return trade_to_out(trade)
    open_ids = {leg.id for leg in trade.open_legs}
    unknown = sorted(set(request.leg_ids) - open_ids)
    if unknown:
        raise HTTPException(409, f"leg(s) {unknown} are not open legs of trade {trade_id}")
    TradeService().exit_legs(session, trade, request.leg_ids, reason=request.reason)
    session.commit()
    return trade_to_out(trade)


@router.post("/trades/{trade_id}/exit-conditions", response_model=TradeOut)
def add_exit_condition(
    trade_id: int, request: ExitConditionIn, session: Session = Depends(db_session)
) -> TradeOut:
    """Square off the trade, or chosen legs of it, once the underlying's LTP or
    the P&L reaches a level. Add as many as needed. The tracker acts on them in
    market hours, whether or not the trade has auto_exit."""
    return _save_condition(session, trade_id, request)


@router.put("/trades/{trade_id}/exit-conditions/{condition_id}", response_model=TradeOut)
def replace_exit_condition(
    trade_id: int,
    condition_id: int,
    request: ExitConditionIn,
    session: Session = Depends(db_session),
) -> TradeOut:
    return _save_condition(session, trade_id, request, condition_id)


@router.delete("/trades/{trade_id}/exit-conditions/{condition_id}", response_model=TradeOut)
def delete_exit_condition(
    trade_id: int, condition_id: int, session: Session = Depends(db_session)
) -> TradeOut:
    trade, condition = _condition(session, trade_id, condition_id)
    trade.exit_conditions.remove(condition)
    session.commit()
    return trade_to_out(trade)


@router.get("/trades/{trade_id}/position", response_model=PositionOut)
def position(trade_id: int, session: Session = Depends(db_session)) -> PositionOut:
    """The trade marked at live LTPs: booked / unbooked P&L, max profit / loss,
    breakevens, greeks and decay. Read-only - nothing is stored and no exit
    rule runs, so it is safe to poll."""
    from orca.services.position import live_position

    trade = get_trade(session, trade_id)
    if trade is None:
        raise HTTPException(404, f"trade {trade_id} not found")
    return position_to_out(live_position(session, trade))


@router.post("/trades/{trade_id}/track", response_model=TradeOut)
def track_now(trade_id: int, session: Session = Depends(db_session)) -> TradeOut:
    trade = get_trade(session, trade_id)
    if trade is None:
        raise HTTPException(404, f"trade {trade_id} not found")
    Tracker().track(session, trade)
    session.commit()
    return trade_to_out(trade)


@router.get("/trades/{trade_id}/payoff", response_model=PayoffOut)
def payoff(trade_id: int, session: Session = Depends(db_session)) -> PayoffOut:
    trade = get_trade(session, trade_id)
    if trade is None:
        raise HTTPException(404, f"trade {trade_id} not found")

    # Partly exited: the curve is what the open legs can still do, shifted
    # by what the exited ones booked. Fully open or fully closed: the whole
    # structure as entered.
    open_legs = [leg for leg in trade.legs if leg.status == LegStatus.OPEN.value]
    closed = [leg for leg in trade.legs if leg.status == LegStatus.CLOSED.value]
    partial = bool(open_legs) and bool(closed)
    held = open_legs if partial else open_legs + closed
    booked = sum(leg.realized_pnl for leg in closed) if partial else 0.0
    legs = [
        (
            leg.strike,
            OptionType(leg.option_type),
            Side(leg.side),
            leg.quantity,
            leg.entry_price or 0.0,
        )
        for leg in held
    ]
    spot = trade.entry_spot or (trade.legs[0].strike if trade.legs else 0.0)
    snapshot = session.scalars(
        select(TradeSnapshot)
        .where(TradeSnapshot.trade_id == trade_id)
        .order_by(TradeSnapshot.ts.desc())
        .limit(1)
    ).first()
    if snapshot and snapshot.spot:
        spot = snapshot.spot

    profile = payoff_profile(
        legs,
        spot,
        iv=0.13,
        t_years=year_fraction(trade.expiry, datetime.now(IST)),
        offset=booked,
    )
    return PayoffOut(
        spot=spot,
        net_credit=round(profile.net_credit, 2),
        max_profit=profile.max_profit,
        max_loss=profile.max_loss,
        breakevens=profile.breakevens,
        prob_of_profit=profile.prob_of_profit,
        curve=[[round(x, 2), round(y, 2)] for x, y in profile.curve],
        current_mtm=round(trade.total_pnl, 2),
    )


@router.get("/trades/{trade_id}/history")
def history(trade_id: int, session: Session = Depends(db_session)) -> list[dict]:
    """MTM time series for the trade's P&L chart."""
    rows = session.scalars(
        select(TradeSnapshot).where(TradeSnapshot.trade_id == trade_id).order_by(TradeSnapshot.ts)
    ).all()
    return [
        {
            "ts": r.ts.isoformat(),
            "mtm": r.mtm,
            "spot": r.spot,
            "net_delta": r.net_delta,
            "net_theta": r.net_theta,
        }
        for r in rows
    ]


@router.get("/portfolio")
def portfolio(session: Session = Depends(db_session)) -> dict:
    return portfolio_summary(session)


@router.post("/portfolio/track")
def track_all(session: Session = Depends(db_session)) -> dict:
    settlement = settle_expired(session)
    results = Tracker().track_all(session)
    session.commit()
    return {
        "settled": settlement.settled,
        "awaiting_settlement": settlement.waiting,
        "tracked": len(results),
        "actions": [
            {"trade_id": r.trade_id, "action": r.action, "mtm": r.mtm, "alerts": r.alerts}
            for r in results
            if r.action != "hold"
        ],
        "summary": portfolio_summary(session),
    }


def _condition(session: Session, trade_id: int, condition_id: int) -> tuple[Trade, ExitCondition]:
    trade = get_trade(session, trade_id)
    if trade is None:
        raise HTTPException(404, f"trade {trade_id} not found")
    condition = next((c for c in trade.exit_conditions if c.id == condition_id), None)
    if condition is None:
        raise HTTPException(404, f"exit condition {condition_id} not on trade {trade_id}")
    return trade, condition


def _save_condition(
    session: Session, trade_id: int, request: ExitConditionIn, condition_id: int | None = None
) -> TradeOut:
    if condition_id is None:
        trade, condition = get_trade(session, trade_id), None
        if trade is None:
            raise HTTPException(404, f"trade {trade_id} not found")
    else:
        trade, condition = _condition(session, trade_id, condition_id)
    try:
        exit_conditions.save(trade, request.model_dump(), condition)
    except exit_conditions.ConditionError as exc:
        raise HTTPException(409, str(exc)) from exc
    session.commit()
    return trade_to_out(trade)


def _settled_instead(session: Session, trade: Trade) -> bool:
    """An expired contract cannot be traded out of, only settled. True if it was
    settled now; 409 if no settlement price is available yet."""
    if not trade.is_open or trade.expiry >= trading_date():
        return False
    if not settle_if_expired(session, trade):
        raise HTTPException(
            409,
            f"trade {trade.id} expired on {trade.expiry:%d %b %Y} and no settlement price is "
            "available yet - add today's Upstox token and try again",
        )
    session.commit()
    return True


def _enter(session: Session, service: TradeService, trade) -> None:  # noqa: ANN001 - Trade
    """Place the entry; a kill switch / order block becomes a 409 (the draft and
    its 'entry refused' event are kept)."""
    try:
        service.enter(session, trade)
    except EntryBlocked as exc:
        session.commit()
        raise HTTPException(409, {"error": "entry blocked", "reason": str(exc)}) from exc
