"""Pydantic DTOs for the web API, plus the domain -> DTO converters."""

from __future__ import annotations

from typing import TYPE_CHECKING

from orca.domain import Candidate, ChainSnapshot
from orca.models import Signal, Trade
from orca.schemas.api import (
    CandidateOut,
    ChainOut,
    CustomAdjustOut,
    CustomAdjustRequest,
    CustomLegIn,
    CustomLegOut,
    CustomLegsRequest,
    CustomPreviewOut,
    CustomStructureOut,
    CustomTradeRequest,
    ExitConditionIn,
    ExitConditionOut,
    ExitLegsRequest,
    HealthOut,
    LegOut,
    ManualLegIn,
    ManualTradeRequest,
    ModelInfoOut,
    OptionQuoteOut,
    PayoffOut,
    PositionLegOut,
    PositionOut,
    ScanRequest,
    TradeFromSignalRequest,
    TradeLegOut,
    TradeOut,
    TradeUpdateRequest,
    TrainRequest,
    UnderlyingOut,
)

if TYPE_CHECKING:
    from orca.analytics.structure import Structure
    from orca.services.custom_trade import CustomBuild
    from orca.services.position import PositionView

__all__ = [
    "CandidateOut",
    "ChainOut",
    "CustomAdjustOut",
    "CustomAdjustRequest",
    "CustomLegIn",
    "CustomLegOut",
    "CustomLegsRequest",
    "CustomPreviewOut",
    "CustomStructureOut",
    "CustomTradeRequest",
    "ExitConditionIn",
    "ExitConditionOut",
    "ExitLegsRequest",
    "HealthOut",
    "LegOut",
    "ManualLegIn",
    "ManualTradeRequest",
    "ModelInfoOut",
    "OptionQuoteOut",
    "PayoffOut",
    "PositionLegOut",
    "PositionOut",
    "ScanRequest",
    "TradeFromSignalRequest",
    "TradeLegOut",
    "TradeOut",
    "TradeUpdateRequest",
    "TrainRequest",
    "UnderlyingOut",
    "candidate_to_out",
    "chain_to_out",
    "custom_to_out",
    "position_to_out",
    "structure_to_out",
    "signal_to_out",
    "trade_to_out",
]


def chain_to_out(chain: ChainSnapshot) -> ChainOut:
    return ChainOut(
        underlying=chain.underlying,
        expiry=chain.expiry,
        spot=chain.spot,
        ts=chain.ts,
        atm_strike=chain.atm_strike(),
        atm_iv=chain.atm_iv(),
        dte=chain.dte(),
        source=chain.source,
        options=[
            OptionQuoteOut(
                strike=o.strike,
                option_type=o.option_type.value,
                ltp=o.ltp,
                bid=o.bid,
                ask=o.ask,
                oi=o.oi,
                oi_change=o.oi_change,
                volume=o.volume,
                iv=o.iv,
                delta=o.delta,
                theta=o.theta,
                vega=o.vega,
                instrument_key=o.instrument_key,
                tradingsymbol=o.tradingsymbol,
                kite_instrument_token=o.kite_instrument_token,
            )
            for o in sorted(chain.options, key=lambda q: (q.strike, q.option_type.value))
        ],
    )


def candidate_to_out(candidate: Candidate, signal_id: int | None = None) -> CandidateOut:
    return CandidateOut(
        signal_id=signal_id,
        strategy_id=candidate.strategy_id,
        template=candidate.template,
        underlying=candidate.underlying,
        expiry=candidate.expiry,
        spot=candidate.spot,
        score=candidate.score,
        expected_return=candidate.expected_return,
        score_source=candidate.score_source,
        net_credit=candidate.net_credit,
        max_loss=candidate.max_loss,
        margin_estimate=candidate.margin_estimate,
        prob_of_profit=candidate.prob_of_profit,
        breakevens=candidate.breakevens,
        reasons=candidate.reasons,
        features=candidate.features,
        ts=candidate.ts,
        legs=[
            LegOut(
                strike=leg.strike,
                option_type=leg.option_type.value,
                side=leg.side.value,
                lots=leg.lots,
                lot_size=leg.lot_size,
                quantity=leg.quantity,
                ref_price=leg.ref_price,
                instrument_key=leg.instrument_key,
                tradingsymbol=leg.tradingsymbol,
            )
            for leg in candidate.legs
        ],
    )


def signal_to_out(signal: Signal) -> CandidateOut:
    return CandidateOut(
        signal_id=signal.id,
        strategy_id=signal.strategy_id,
        template=signal.template,
        underlying=signal.underlying,
        expiry=signal.expiry,
        spot=signal.spot,
        score=signal.score,
        expected_return=signal.expected_return,
        score_source=signal.score_source,
        net_credit=signal.net_credit,
        max_loss=signal.max_loss,
        margin_estimate=signal.margin_estimate,
        prob_of_profit=signal.prob_of_profit,
        breakevens=list(signal.breakevens or []),
        reasons=list(signal.reasons or []),
        features=dict(signal.features or {}),
        ts=signal.ts,
        legs=[
            LegOut(
                strike=float(leg["strike"]),
                option_type=leg["option_type"],
                side=leg["side"],
                lots=int(leg.get("lots", 1)),
                lot_size=int(leg.get("lot_size", 1)),
                quantity=int(leg.get("quantity", 0)),
                ref_price=float(leg.get("ref_price", 0.0)),
                instrument_key=leg.get("instrument_key", ""),
                tradingsymbol=leg.get("tradingsymbol", ""),
            )
            for leg in (signal.legs or [])
        ],
    )


def trade_to_out(trade: Trade) -> TradeOut:
    return TradeOut(
        id=trade.id,
        underlying=trade.underlying,
        expiry=trade.expiry,
        strategy_id=trade.strategy_id,
        template=trade.template,
        status=trade.status,
        lots=trade.lots,
        lot_size=trade.lot_size,
        entry_credit=trade.entry_credit,
        realized_pnl=trade.realized_pnl,
        unrealized_pnl=trade.unrealized_pnl,
        charges=trade.charges,
        total_pnl=round(trade.total_pnl, 2),
        margin_blocked=trade.margin_blocked,
        stop_loss_amount=trade.stop_loss_amount,
        target_amount=trade.target_amount,
        auto_exit=trade.auto_exit,
        trail_to_breakeven=trade.trail_to_breakeven,
        net_delta=trade.net_delta,
        net_theta=trade.net_theta,
        net_vega=trade.net_vega,
        max_profit_seen=trade.max_profit_seen,
        max_loss_seen=trade.max_loss_seen,
        entry_ts=trade.entry_ts,
        exit_ts=trade.exit_ts,
        last_tracked_at=trade.last_tracked_at,
        alerts=list(trade.alerts or []),
        meta=dict(trade.meta or {}),
        legs=[
            TradeLegOut(
                id=leg.id,
                strike=leg.strike,
                option_type=leg.option_type,
                side=leg.side,
                lots=leg.lots,
                quantity=leg.quantity,
                status=leg.status,
                entry_price=leg.entry_price,
                exit_price=leg.exit_price,
                ltp=leg.ltp,
                realized_pnl=leg.realized_pnl,
                unrealized_pnl=leg.unrealized_pnl,
                delta=leg.delta,
                theta=leg.theta,
                vega=leg.vega,
                tradingsymbol=leg.tradingsymbol,
            )
            for leg in sorted(trade.legs, key=lambda lg: (lg.option_type, lg.strike))
        ],
        exit_conditions=[
            ExitConditionOut(
                id=c.id,
                kind=c.kind,
                above=c.above,
                below=c.below,
                target_amount=c.target_amount,
                stop_loss_amount=c.stop_loss_amount,
                leg_ids=list(c.leg_ids or []),
                status=c.status,
                triggered_at=c.triggered_at,
                trigger_note=c.trigger_note,
            )
            for c in trade.exit_conditions
        ],
    )


def custom_to_out(build: CustomBuild, violations: list[str]) -> CustomPreviewOut:
    c, chain, g = build.candidate, build.chain, build.greeks
    return CustomPreviewOut(
        underlying=c.underlying,
        expiry=c.expiry,
        spot=chain.spot,
        ts=chain.ts,
        source=chain.source,
        dte=chain.dte(),
        legs=[
            CustomLegOut(
                strike=leg.strike,
                option_type=leg.option_type.value,
                side=leg.side.value,
                lots=leg.lots,
                lot_size=leg.lot_size,
                quantity=leg.quantity,
                price=leg.ref_price,
                ltp=q.ltp,
                bid=q.bid,
                ask=q.ask,
                iv=q.iv,
                delta=q.delta,
                theta=q.theta,
                vega=q.vega,
                tradingsymbol=leg.tradingsymbol,
                instrument_key=leg.instrument_key,
            )
            for leg, q in zip(c.legs, build.quotes, strict=True)
        ],
        net_credit=c.net_credit,
        max_profit=build.max_profit,
        max_loss=build.max_loss,
        breakevens=c.breakevens,
        prob_of_profit=c.prob_of_profit,
        margin_estimate=c.margin_estimate,
        net_delta=g["delta"],
        net_gamma=g["gamma"],
        net_theta=g["theta"],
        net_vega=g["vega"],
        curve=[[x, y] for x, y in build.curve],
        curve_today=[[x, y] for x, y in build.curve_today],
        structure=structure_to_out(build.structure),
        violations=violations,
        warnings=build.warnings,
        can_place=not violations,
    )


def structure_to_out(structure: Structure | None) -> CustomStructureOut:
    if structure is None:
        return CustomStructureOut(name="", can_width=False, can_hedge=False)
    return CustomStructureOut(
        name=structure.name,
        width=structure.width,
        hedge=structure.hedge,
        can_width=structure.can_width,
        can_hedge=structure.can_hedge,
        multiplier=structure.multiplier,
    )


def position_to_out(v: PositionView) -> PositionOut:
    from datetime import date as _date

    change = round(v.spot - v.prev_close, 2) if v.spot and v.prev_close else None
    return PositionOut(
        trade_id=v.trade_id,
        underlying=v.underlying,
        expiry=v.expiry,
        dte=max((v.expiry - _date.today()).days, 0),
        status=v.status,
        ts=v.ts,
        source=v.source,
        lot_size=v.lot_size,
        spot=v.spot,
        prev_close=v.prev_close,
        change=change,
        change_pct=round(change / v.prev_close, 6) if change is not None else None,
        total_pnl=round(v.total, 2),
        booked=v.booked,
        unbooked=v.unbooked,
        charges=v.charges,
        max_profit=v.max_profit,
        max_loss=v.max_loss,
        breakevens=v.breakevens,
        delta=v.delta,
        delta_fut=round(v.delta / v.lot_size, 2) if v.lot_size else 0.0,
        gamma=v.gamma,
        theta=v.theta,
        vega=v.vega,
        decay=v.decay,
        margin_blocked=v.margin_blocked,
        legs=[
            PositionLegOut(
                id=leg.id,
                strike=leg.strike,
                option_type=leg.option_type,
                side=leg.side,
                status=leg.status,
                lots=leg.lots,
                quantity=leg.quantity,
                avg=leg.avg,
                ltp=leg.ltp,
                exit_price=leg.exit_price,
                booked=leg.booked,
                unbooked=leg.unbooked,
                pnl=round(leg.pnl, 2),
                live=leg.live,
                tradingsymbol=leg.tradingsymbol,
                delta=leg.delta,
                gamma=leg.gamma,
                theta=leg.theta,
                vega=leg.vega,
            )
            for leg in v.legs
        ],
        warnings=v.warnings,
    )
