"""Trade lifecycle: build -> enter -> (track) -> exit.

A Trade owns its legs. Entry and exit always go through the configured
OrderGateway, so the paper and live paths are identical except for the gateway.
Every trade books to the gateway's account; entries, exits and their charges
land in that account's daily ledger and in the trade's event log.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session

from orca.analytics.charges import leg_charges
from orca.config import get_settings, get_universe
from orca.domain import (
    Candidate,
    ExitReason,
    LegSpec,
    LegStatus,
    OptionType,
    OrderPurpose,
    Side,
    TradeEventKind,
    TradeStatus,
)
from orca.execution import OrderGateway, OrderRequest, OrderResult, get_gateway
from orca.logging_setup import get_logger
from orca.models import BrokerOrder, OrderFill, Trade, TradeLeg
from orca.services import accounts
from orca.services.instruments import instrument_ids, upsert_from_chain
from orca.symbols import resolve_tradingsymbol

if TYPE_CHECKING:
    from orca.services.custom_trade import CustomBuild

log = get_logger(__name__)


class EntryBlocked(RuntimeError):
    """A runtime control (kill switch / order block) forbids this entry."""


class TradeService:
    def __init__(self, gateway: OrderGateway | None = None) -> None:
        self.gateway = gateway or get_gateway()

    # -- construction ----------------------------------------------------
    def create_from_candidate(
        self,
        session: Session,
        candidate: Candidate,
        lots: int = 1,
        auto_exit: bool = False,
        signal_id: int | None = None,
        notes: str | None = None,
    ) -> Trade:
        """Materialise a DRAFT trade. Nothing is sent to the broker yet."""
        settings = get_settings()
        underlying = get_universe().get(candidate.underlying)
        trade = Trade(
            underlying=candidate.underlying,
            expiry=candidate.expiry,
            strategy_id=candidate.strategy_id,
            template=candidate.template,
            status=TradeStatus.DRAFT.value,
            signal_id=signal_id,
            lots=lots,
            lot_size=underlying.lot_size,
            entry_spot=candidate.spot,
            margin_blocked=candidate.margin_estimate,
            auto_exit=auto_exit,
            notes=notes,
            meta={
                "score": candidate.score,
                "score_source": candidate.score_source,
                "expected_return": candidate.expected_return,
                "breakevens": candidate.breakevens,
                "prob_of_profit": candidate.prob_of_profit,
                "reasons": candidate.reasons,
                "features": candidate.features,
            },
        )
        for leg in candidate.legs:
            scaled_lots = max(1, int(round(leg.lots * lots / max(leg.lots, 1))))
            trade.legs.append(
                TradeLeg(
                    instrument_key=leg.instrument_key,
                    tradingsymbol=leg.tradingsymbol
                    or resolve_tradingsymbol(underlying, leg.expiry, leg.strike, leg.option_type),
                    exchange=underlying.option_exchange,
                    strike=leg.strike,
                    option_type=leg.option_type.value,
                    side=leg.side.value,
                    lots=scaled_lots,
                    lot_size=underlying.lot_size,
                    quantity=scaled_lots * underlying.lot_size,
                    status=LegStatus.PENDING.value,
                )
            )

        # Default risk envelope from the credit we expect to collect.
        expected_credit = abs(candidate.net_credit) * lots
        trade.stop_loss_amount = expected_credit * settings.default_stop_multiple
        trade.target_amount = expected_credit * settings.default_target_pct

        self._link(session, trade)
        session.add(trade)
        session.flush()
        log.info("draft trade %s created: %s", trade.id, candidate.describe())
        return trade

    def create_manual(
        self,
        session: Session,
        underlying_symbol: str,
        expiry: date,
        legs: list[dict],
        lots: int = 1,
        strategy_id: str = "manual",
        auto_exit: bool = False,
    ) -> Trade:
        """Build a trade from explicit legs: [{strike, option_type, side, lots}]."""
        underlying = get_universe().get(underlying_symbol)
        trade = Trade(
            underlying=underlying.symbol,
            expiry=expiry,
            strategy_id=strategy_id,
            template="custom",
            status=TradeStatus.DRAFT.value,
            lots=lots,
            lot_size=underlying.lot_size,
            auto_exit=auto_exit,
        )
        for spec in legs:
            option_type = OptionType(str(spec["option_type"]).upper())
            side = Side(str(spec["side"]).upper())
            leg_lots = int(spec.get("lots", lots))
            trade.legs.append(
                TradeLeg(
                    instrument_key=spec.get("instrument_key", ""),
                    tradingsymbol=spec.get("tradingsymbol")
                    or resolve_tradingsymbol(
                        underlying, expiry, float(spec["strike"]), option_type
                    ),
                    exchange=underlying.option_exchange,
                    strike=float(spec["strike"]),
                    option_type=option_type.value,
                    side=side.value,
                    lots=leg_lots,
                    lot_size=underlying.lot_size,
                    quantity=leg_lots * underlying.lot_size,
                    status=LegStatus.PENDING.value,
                )
            )
        self._link(session, trade)
        session.add(trade)
        session.flush()
        return trade

    def create_custom(
        self,
        session: Session,
        build: CustomBuild,
        auto_exit: bool = False,
        notes: str | None = None,
    ) -> Trade:
        """DRAFT trade from a hand-built leg set (see orca.services.custom_trade).

        Unlike create_from_candidate, every leg keeps its own lot count, so
        ratio structures (1x2 and the like) survive."""
        settings = get_settings()
        candidate = build.candidate
        underlying = get_universe().get(candidate.underlying)
        # The legs' contracts get instruments rows, so the trade links to them.
        upsert_from_chain(session, replace(build.chain, options=list(build.quotes)))
        trade = Trade(
            underlying=candidate.underlying,
            expiry=candidate.expiry,
            strategy_id=candidate.strategy_id,
            template=candidate.template,
            status=TradeStatus.DRAFT.value,
            lots=build.size_lots,
            lot_size=underlying.lot_size,
            entry_spot=candidate.spot,
            margin_blocked=candidate.margin_estimate,
            auto_exit=auto_exit,
            notes=notes,
            meta={
                "custom": True,
                "breakevens": candidate.breakevens,
                "prob_of_profit": candidate.prob_of_profit,
                "max_profit": build.max_profit,
                "max_loss": build.max_loss,
                "net_credit": candidate.net_credit,
                "greeks": build.greeks,
            },
        )
        for leg in candidate.legs:
            trade.legs.append(
                TradeLeg(
                    instrument_key=leg.instrument_key,
                    tradingsymbol=leg.tradingsymbol
                    or resolve_tradingsymbol(underlying, leg.expiry, leg.strike, leg.option_type),
                    exchange=underlying.option_exchange,
                    strike=leg.strike,
                    option_type=leg.option_type.value,
                    side=leg.side.value,
                    lots=leg.lots,
                    lot_size=underlying.lot_size,
                    quantity=leg.lots * underlying.lot_size,
                    status=LegStatus.PENDING.value,
                )
            )
        expected = abs(candidate.net_credit)
        trade.stop_loss_amount = expected * settings.default_stop_multiple
        trade.target_amount = expected * settings.default_target_pct
        self._link(session, trade)
        session.add(trade)
        session.flush()
        log.info("draft custom trade %s created: %s", trade.id, candidate.describe())
        return trade

    # -- entry -----------------------------------------------------------
    def enter(self, session: Session, trade: Trade, order_type: str = "MARKET") -> Trade:
        """Send the entry basket and record the fills.

        Raises EntryBlocked when a runtime control forbids new orders."""
        control = accounts.entry_block(
            session, trade.underlying, trade.strategy_id, trade.account_id
        )
        if control is not None:
            reason = accounts.describe_block(control)
            trade.log_event(
                TradeEventKind.ALERT, f"entry refused - {reason}", level="bad", code="blocked"
            )
            session.flush()
            raise EntryBlocked(reason)

        requests = [
            OrderRequest(
                tradingsymbol=leg.tradingsymbol,
                exchange=leg.exchange,
                transaction_type=leg.side,
                quantity=leg.quantity,
                order_type=order_type,
                product="NRML",
                instrument_key=leg.instrument_key,
                tag=f"orca-{trade.id}",
                purpose=OrderPurpose.ENTRY.value,
            )
            for leg in trade.legs
            if leg.status == LegStatus.PENDING.value
        ]
        if not requests:
            return trade

        by_symbol = {leg.tradingsymbol: leg for leg in trade.legs}
        results = self.gateway.place_basket(requests)

        credit = 0.0
        charges = 0.0
        for request, result in zip(
            sorted(requests, key=lambda r: 0 if r.transaction_type == "BUY" else 1),
            results,
            strict=False,
        ):
            leg = by_symbol.get(request.tradingsymbol)
            if leg is None:
                continue
            self._record_order(session, trade, leg, request, result)
            if result.ok and result.average_price:
                leg.entry_price = result.average_price
                leg.status = LegStatus.OPEN.value
                leg.entry_ts = datetime.now(UTC)
                credit += -leg.sign * result.average_price * leg.quantity
                charges += leg_charges(
                    result.average_price, leg.quantity, Side(leg.side), leg.exchange
                ).total
            else:
                leg.status = LegStatus.REJECTED.value

        open_legs = [leg for leg in trade.legs if leg.status == LegStatus.OPEN.value]
        rejected = [leg for leg in trade.legs if leg.status == LegStatus.REJECTED.value]

        trade.entry_credit = round(credit, 2)
        trade.charges = round(charges, 2)
        trade.entry_ts = datetime.now(UTC)
        if open_legs and not rejected:
            trade.status = TradeStatus.OPEN.value
        elif open_legs:
            trade.status = TradeStatus.OPEN.value
            trade.log_event(
                TradeEventKind.ALERT,
                f"{len(rejected)} leg(s) rejected",
                level="warn",
                code="partial_fill",
            )
        else:
            trade.status = TradeStatus.REJECTED.value
            trade.log_event(TradeEventKind.ALERT, "all legs rejected", level="bad", code="rejected")
        if open_legs:
            trade.log_event(
                TradeEventKind.ENTERED,
                f"entered {len(open_legs)} leg(s), credit {trade.entry_credit:,.0f}",
                code="entered",
                credit=trade.entry_credit,
            )
        accounts.record_entry(session, trade, trade.charges)

        settings = get_settings()
        if trade.entry_credit:
            trade.stop_loss_amount = abs(trade.entry_credit) * settings.default_stop_multiple
            trade.target_amount = abs(trade.entry_credit) * settings.default_target_pct

        session.flush()
        log.info(
            "trade %s %s | credit %.2f | %d legs open",
            trade.id,
            trade.status,
            trade.entry_credit,
            len(open_legs),
        )
        return trade

    # -- exit ------------------------------------------------------------
    def exit_leg(self, session: Session, leg: TradeLeg, reason: str = "manual") -> TradeLeg:
        if leg.status != LegStatus.OPEN.value:
            return leg
        opposite = "BUY" if leg.side == Side.SELL.value else "SELL"
        request = OrderRequest(
            tradingsymbol=leg.tradingsymbol,
            exchange=leg.exchange,
            transaction_type=opposite,
            quantity=leg.quantity,
            order_type="MARKET",
            product="NRML",
            instrument_key=leg.instrument_key,
            tag=f"orca-{leg.trade_id}",
            purpose=OrderPurpose.EXIT.value,
        )
        result = self.gateway.place_order(request)
        self._record_order(
            session, leg.trade, leg, request, result, message=f"{reason}: {result.message}"
        )
        if result.ok and result.average_price is not None:
            leg.exit_price = result.average_price
            leg.exit_ts = datetime.now(UTC)
            leg.status = LegStatus.CLOSED.value
            leg.realized_pnl = round(
                (leg.exit_price - (leg.entry_price or 0.0)) * leg.sign * leg.quantity, 2
            )
            leg.unrealized_pnl = 0.0
            exit_charges = leg_charges(
                leg.exit_price,
                leg.quantity,
                Side.BUY if leg.side == Side.SELL.value else Side.SELL,
                leg.exchange,
            ).total
            if leg.trade is not None:
                leg.trade.charges = round(leg.trade.charges + exit_charges, 2)
                accounts.record_leg_exit(session, leg.trade, leg.realized_pnl, exit_charges)
                leg.trade.log_event(
                    TradeEventKind.LEG_EXITED,
                    f"{leg.label()} closed @ {leg.exit_price:,.2f} ({reason}), "
                    f"P&L {leg.realized_pnl:,.0f}",
                    code="leg_exited",
                    leg=leg,
                    reason=reason,
                )
        session.flush()
        return leg

    def exit_trade(self, session: Session, trade: Trade, reason: str = "manual") -> Trade:
        """Close every open leg. Longs are closed last so hedges stay on longest."""
        trade.status = TradeStatus.CLOSING.value
        session.flush()
        legs = sorted(trade.open_legs, key=lambda lg: 0 if lg.side == Side.SELL.value else 1)
        for leg in legs:
            self.exit_leg(session, leg, reason)

        trade.unrealized_pnl = 0.0
        if not self.finish_if_flat(session, trade, reason):
            trade.status = TradeStatus.OPEN.value  # something failed to close - stays open
            trade.log_event(
                TradeEventKind.ALERT,
                f"exit ({reason}) left {len(trade.open_legs)} leg(s) open",
                level="bad",
                code="exit_incomplete",
            )
        session.flush()
        log.info("trade %s exit (%s) P&L %.2f", trade.id, reason, trade.total_pnl)
        return trade

    def exit_legs(
        self, session: Session, trade: Trade, leg_ids: list[int], reason: str = "manual-legs"
    ) -> Trade:
        """Close the chosen open legs, sold ones first (as exit_trade does), and
        close the trade too if that leaves it flat."""
        wanted = set(leg_ids)
        legs = [leg for leg in trade.open_legs if leg.id in wanted]
        for leg in sorted(legs, key=lambda lg: 0 if lg.side == Side.SELL.value else 1):
            self.exit_leg(session, leg, reason)
        self.finish_if_flat(session, trade, reason)
        session.flush()
        return trade

    @staticmethod
    def finish_if_flat(
        session: Session, trade: Trade, reason: str = "manual", at: datetime | None = None
    ) -> bool:
        """Close the trade once no leg is open. Returns True if it is (now) closed.

        `at` back-dates the close (an expiry settled after the fact)."""
        trade.realized_pnl = round(sum(leg.realized_pnl for leg in trade.legs), 2)
        # Without this a leg just closed would be counted twice, booked and marked.
        trade.unrealized_pnl = round(sum(leg.unrealized_pnl for leg in trade.open_legs), 2)
        if trade.open_legs:
            return False
        if trade.status == TradeStatus.CLOSED.value:
            return True
        exit_reason = ExitReason.from_text(reason)
        trade.status = TradeStatus.CLOSED.value
        trade.exit_ts = at or datetime.now(UTC)
        trade.exit_reason = exit_reason.value
        kind = TradeEventKind.KILLED if exit_reason is ExitReason.KILL else TradeEventKind.EXITED
        trade.log_event(
            kind,
            f"closed ({reason}) P&L {trade.total_pnl:,.0f}",
            code="closed",
            reason=reason,
            pnl=round(trade.total_pnl, 2),
        )
        accounts.record_close(session, trade, accounts.trading_date(at) if at else None)
        session.flush()
        return True

    # -- helpers ---------------------------------------------------------
    def _link(self, session: Session, trade: Trade) -> None:
        """Book the trade to the gateway's account and tie legs to instruments."""
        trade.account_id = accounts.account_for_gateway(session, self.gateway).id
        ids = instrument_ids(session, [leg.instrument_key for leg in trade.legs])
        for leg in trade.legs:
            leg.instrument_id = ids.get(leg.instrument_key)

    def _record_order(
        self,
        session: Session,
        trade: Trade | None,
        leg: TradeLeg,
        request: OrderRequest,
        result: OrderResult,
        message: str | None = None,
    ) -> BrokerOrder:
        order = BrokerOrder(
            trade_id=trade.id if trade is not None else leg.trade_id,
            leg_id=leg.id,
            gateway=self.gateway.name,
            client_order_id=request.client_order_id,
            broker_order_id=result.order_id,
            exchange_order_id=(result.raw or {}).get("exchange_order_id"),
            tag=request.tag,
            tradingsymbol=request.tradingsymbol,
            exchange=request.exchange,
            transaction_type=request.transaction_type,
            product=request.product,
            order_type=request.order_type,
            quantity=request.quantity,
            price=request.price if request.price is not None else result.average_price,
            trigger_price=request.trigger_price,
            filled_quantity=result.filled_quantity,
            average_price=result.average_price,
            status=result.status.value,
            message=message if message is not None else result.message,
            purpose=request.purpose,
        )
        if result.filled_quantity and result.average_price is not None:
            # Gateways report fills in aggregate today; one row per reported fill.
            order.fills.append(
                OrderFill(
                    fill_id=(result.raw or {}).get("trade_id") or result.order_id,
                    qty=result.filled_quantity,
                    price=result.average_price,
                    ts=datetime.now(UTC),
                )
            )
        session.add(order)
        return order


def candidate_from_signal(signal) -> Candidate:  # noqa: ANN001 - models.Signal
    """Rebuild a Candidate from a persisted Signal row."""
    legs = [
        LegSpec(
            underlying=signal.underlying,
            expiry=date.fromisoformat(leg["expiry"]),
            strike=float(leg["strike"]),
            option_type=OptionType(leg["option_type"]),
            side=Side(leg["side"]),
            lots=int(leg.get("lots", 1)),
            lot_size=int(leg.get("lot_size", 1)),
            instrument_key=leg.get("instrument_key", ""),
            tradingsymbol=leg.get("tradingsymbol", ""),
            ref_price=float(leg.get("ref_price", 0.0)),
        )
        for leg in (signal.legs or [])
    ]
    return Candidate(
        strategy_id=signal.strategy_id,
        template=signal.template,
        underlying=signal.underlying,
        expiry=signal.expiry,
        legs=legs,
        spot=signal.spot,
        net_credit=signal.net_credit,
        max_loss=signal.max_loss,
        breakevens=list(signal.breakevens or []),
        prob_of_profit=signal.prob_of_profit,
        margin_estimate=signal.margin_estimate,
        features=dict(signal.features or {}),
        score=signal.score,
        expected_return=signal.expected_return,
        score_source=signal.score_source,
        reasons=list(signal.reasons or []),
    )


def get_trade(session: Session, trade_id: int) -> Trade | None:
    return session.scalar(select(Trade).where(Trade.id == trade_id))


def list_trades(session: Session, status: str | None = None, limit: int = 100) -> list[Trade]:
    stmt = select(Trade).order_by(Trade.created_at.desc()).limit(limit)
    if status == "open":
        stmt = stmt.where(
            Trade.status.in_(
                [TradeStatus.OPEN.value, TradeStatus.PENDING.value, TradeStatus.CLOSING.value]
            )
        )
    elif status:
        stmt = stmt.where(Trade.status == status.upper())
    return list(session.scalars(stmt).all())
