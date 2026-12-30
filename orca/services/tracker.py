"""Multi-leg position tracking.

Every tick, for each open Trade:

  1. mark every open leg off the live chain (or a direct quote),
  2. aggregate P&L and greeks at the *structure* level,
  3. store a TradeSnapshot so the P&L curve and ML outcome labels exist,
  4. evaluate the exit rules and either alert or auto-exit,
  5. fire any conditional exit whose level was reached.

A tick is refused outright (nothing marked, no rules) when its prices cannot be
trusted: the synthetic mock standing in for a real feed, or a spot print that
jumped implausibly far from the last mark. Auto-exit waits for market hours.

Risk is deliberately read at trade level, never leg level: a strangle whose
call leg is losing 3x is fine if the put leg is paying for it.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from orca import market_hours
from orca.analytics.greeks import greeks as bs_greeks
from orca.analytics.greeks import implied_vol, year_fraction
from orca.config import get_universe
from orca.domain import ChainSnapshot, LegStatus, OptionType, TradeEventKind, TradeStatus
from orca.feeds import feed_is_fallback
from orca.logging_setup import get_logger
from orca.models import Trade, TradeLeg, TradeSnapshot
from orca.services import accounts, exit_conditions
from orca.services.market_data import MarketDataService
from orca.services.trade_service import TradeService

log = get_logger(__name__)

DELTA_BREACH_PER_LOT = 0.45  # |net delta| per lot that counts as directional
EXPIRY_CLOSE_WARN_MIN = 45
ALERT_REPEAT_MIN = 5  # a persisting alert is re-logged at most this often
# Spot this far from a mark taken within SPOT_JUMP_WINDOW is a bad print, not a
# move: an index does not travel 2% between 15-second ticks. Once the window has
# passed since the last good mark, the new level is accepted.
SPOT_JUMP_PCT = 0.02
SPOT_JUMP_WINDOW = timedelta(minutes=10)


@dataclass
class TrackResult:
    trade_id: int
    status: str
    mtm: float = 0.0
    realized: float = 0.0
    unrealized: float = 0.0
    net_delta: float = 0.0
    net_theta: float = 0.0
    net_vega: float = 0.0
    spot: float | None = None
    action: str = "hold"  # hold | exit | adjust
    alerts: list[dict] = field(default_factory=list)
    leg_marks: dict[int, float] = field(default_factory=dict)


class Tracker:
    def __init__(
        self,
        market: MarketDataService | None = None,
        trades: TradeService | None = None,
        market_open: Callable[[], bool] | None = None,
    ) -> None:
        self.market = market or MarketDataService()
        self.trades = trades or TradeService()
        self.market_open = market_open or market_hours.is_market_open

    # -- entrypoints -----------------------------------------------------
    def open_trades(self, session: Session) -> list[Trade]:
        return list(
            session.scalars(
                select(Trade).where(
                    Trade.status.in_(
                        [
                            TradeStatus.OPEN.value,
                            TradeStatus.PENDING.value,
                            TradeStatus.CLOSING.value,
                        ]
                    )
                )
            ).all()
        )

    def track_all(self, session: Session) -> list[TrackResult]:
        # Expired contracts have no price to mark: orca.services.settlement closes them.
        today = accounts.trading_date()
        trades = [t for t in self.open_trades(session) if t.expiry >= today]
        if not trades:
            return []

        # One chain fetch per (underlying, expiry) serves every trade on it.
        groups: dict[tuple[str, date], list[Trade]] = defaultdict(list)
        for trade in trades:
            groups[(trade.underlying, trade.expiry)].append(trade)

        results: list[TrackResult] = []
        for (symbol, expiry), group in groups.items():
            chain = self._load_chain(symbol, expiry)
            for trade in group:
                try:
                    results.append(self.track(session, trade, chain))
                except Exception as exc:  # noqa: BLE001 - one bad trade must not stop the loop
                    log.exception("tracking failed for trade %s: %s", trade.id, exc)

        return results

    def _load_chain(self, symbol: str, expiry: date) -> ChainSnapshot | None:
        try:
            return self.market.chain(get_universe().get(symbol), expiry)
        except Exception as exc:  # noqa: BLE001
            log.warning("chain unavailable for %s %s: %s", symbol, expiry, exc)
            return None

    # -- the per-trade tick ----------------------------------------------
    def track(
        self, session: Session, trade: Trade, chain: ChainSnapshot | None = None
    ) -> TrackResult:
        result = TrackResult(trade_id=trade.id, status=trade.status)
        expired = trade.expiry < accounts.trading_date()
        if not expired:
            chain = chain or self._load_chain(trade.underlying, trade.expiry)
        spot = chain.spot if chain else None
        result.spot = spot

        refused = (
            f"expired on {trade.expiry:%d %b %Y}, awaiting settlement"
            if expired
            else self._untrusted_prices(session, trade, spot)
        )
        if refused:
            log.warning("trade %s not marked: %s", trade.id, refused)
            result.alerts = [
                {
                    "level": "warn",
                    "code": "not_marked",
                    "message": f"not marked: {refused}",
                    "ts": datetime.now(UTC).isoformat(),
                }
            ]
            return result

        quotes: dict[str, float] = {}
        if chain is None:
            keys = [leg.instrument_key for leg in trade.open_legs if leg.instrument_key]
            if keys:
                quotes = {k: q.ltp for k, q in self.market.feed.get_quotes(keys).items() if q.ltp}

        t_years = year_fraction(trade.expiry, datetime.now(UTC))
        net_delta = net_gamma = net_theta = net_vega = 0.0
        unrealized = 0.0

        for leg in trade.legs:
            if leg.status != LegStatus.OPEN.value:
                continue
            price, leg_greeks = self.mark_leg(leg, chain, quotes, spot, t_years)
            if price is None:
                continue
            unrealized += leg.mark(price)
            result.leg_marks[leg.id] = price
            if leg_greeks:
                sign_qty = leg.sign * leg.quantity
                leg.delta, leg.gamma = leg_greeks.get("delta"), leg_greeks.get("gamma")
                leg.theta, leg.vega = leg_greeks.get("theta"), leg_greeks.get("vega")
                net_delta += (leg.delta or 0.0) * sign_qty
                net_gamma += (leg.gamma or 0.0) * sign_qty
                net_theta += (leg.theta or 0.0) * sign_qty
                net_vega += (leg.vega or 0.0) * sign_qty

        realized = sum(leg.realized_pnl for leg in trade.legs)
        trade.realized_pnl = round(realized, 2)
        trade.unrealized_pnl = round(unrealized, 2)
        trade.net_delta, trade.net_gamma = round(net_delta, 2), round(net_gamma, 4)
        trade.net_theta, trade.net_vega = round(net_theta, 2), round(net_vega, 2)
        trade.last_tracked_at = datetime.now(UTC)

        total = trade.total_pnl
        trade.max_profit_seen = round(max(trade.max_profit_seen, total), 2)
        trade.max_loss_seen = round(min(trade.max_loss_seen, total), 2)

        result.mtm = round(total, 2)
        result.realized, result.unrealized = trade.realized_pnl, trade.unrealized_pnl
        result.net_delta, result.net_theta, result.net_vega = (
            trade.net_delta,
            trade.net_theta,
            trade.net_vega,
        )

        session.add(
            TradeSnapshot(
                trade_id=trade.id,
                ts=datetime.now(UTC),
                spot=spot,
                mtm=result.mtm,
                net_delta=trade.net_delta,
                net_theta=trade.net_theta,
                net_vega=trade.net_vega,
                leg_marks={str(k): v for k, v in result.leg_marks.items()},
            )
        )

        self._evaluate_rules(session, trade, result, chain)
        if trade.account_id is not None:
            accounts.update_mtm_range(session, trade.account_id)
        session.flush()
        return result

    def _untrusted_prices(self, session: Session, trade: Trade, spot: float | None) -> str | None:
        """Why this tick's prices must not be used, or None if they can be."""
        if feed_is_fallback(self.market.feed):
            return "prices are simulated (no current Upstox token)"
        if not spot:
            return None
        last = session.scalars(
            select(TradeSnapshot)
            .where(TradeSnapshot.trade_id == trade.id, TradeSnapshot.spot.is_not(None))
            .order_by(TradeSnapshot.ts.desc(), TradeSnapshot.id.desc())
            .limit(1)
        ).first()
        if last is None or not last.spot or last.ts is None:
            return None
        last_ts = last.ts if last.ts.tzinfo else last.ts.replace(tzinfo=UTC)
        if datetime.now(UTC) - last_ts > SPOT_JUMP_WINDOW:
            return None
        move = spot / last.spot - 1
        if abs(move) > SPOT_JUMP_PCT:
            return (
                f"spot {spot:,.2f} is {move:+.1%} from the last mark {last.spot:,.2f} "
                f"at {last_ts:%H:%M:%S} UTC - treating it as a bad print"
            )
        return None

    # -- marking ---------------------------------------------------------
    def mark_leg(
        self,
        leg: TradeLeg,
        chain: ChainSnapshot | None,
        quotes: dict[str, float],
        spot: float | None,
        t_years: float,
    ) -> tuple[float | None, dict[str, float] | None]:
        """(price, greeks) for a leg: from the chain, else from `quotes` by
        instrument key. Reads only - the leg is not changed."""
        option_type = OptionType(leg.option_type)
        if chain is not None:
            quote = chain.get(leg.strike, option_type)
            if quote is not None and quote.ltp > 0:
                if quote.delta is not None:
                    return quote.ltp, {
                        "delta": quote.delta,
                        "gamma": quote.gamma,
                        "theta": quote.theta,
                        "vega": quote.vega,
                    }
                return quote.ltp, self._compute_greeks(
                    quote.ltp, chain.spot, leg.strike, t_years, option_type
                )
        price = quotes.get(leg.instrument_key)
        if price is None:
            return None, None
        if spot:
            return price, self._compute_greeks(price, spot, leg.strike, t_years, option_type)
        return price, None

    @staticmethod
    def _compute_greeks(
        price: float, spot: float, strike: float, t_years: float, option_type: OptionType
    ) -> dict[str, float] | None:
        """Back out IV from the mark, then compute greeks off that."""
        iv = implied_vol(price, spot, strike, t_years, option_type)
        if iv is None:
            return None
        return bs_greeks(spot, strike, t_years, iv, option_type)

    # -- exit rules ------------------------------------------------------
    def _evaluate_rules(
        self,
        session: Session,
        trade: Trade,
        result: TrackResult,
        chain: ChainSnapshot | None,
    ) -> None:
        alerts: list[dict] = []
        total = result.mtm

        def add(level: str, code: str, message: str) -> None:
            alerts.append(
                {
                    "level": level,
                    "code": code,
                    "message": message,
                    "ts": datetime.now(UTC).isoformat(),
                }
            )

        hit_target = trade.target_amount is not None and total >= trade.target_amount
        hit_stop = trade.stop_loss_amount is not None and total <= -abs(trade.stop_loss_amount)

        if hit_target:
            add("good", "target", f"target hit: P&L {total:,.0f}")
            result.action = "exit"
        if hit_stop:
            add("bad", "stop", f"stop hit: P&L {total:,.0f}")
            result.action = "exit"

        if (
            trade.trail_to_breakeven
            and trade.target_amount
            and trade.max_profit_seen >= 0.6 * trade.target_amount
            and total <= 0
        ):
            add("warn", "trail_be", "gave back the move - breakeven trail triggered")
            result.action = "exit"

        delta_limit = DELTA_BREACH_PER_LOT * max(trade.lots, 1) * max(trade.lot_size, 1)
        if abs(result.net_delta) > delta_limit:
            add(
                "warn",
                "delta_breach",
                f"net delta {result.net_delta:,.0f} beyond "
                f"+/-{delta_limit:,.0f} - consider adjusting",
            )
            if result.action == "hold":
                result.action = "adjust"

        breakevens = (trade.meta or {}).get("breakevens") or []
        if chain and breakevens:
            lower, upper = min(breakevens), max(breakevens)
            if chain.spot < lower or chain.spot > upper:
                add("warn", "beyond_be", f"spot {chain.spot:,.0f} outside breakevens")

        if trade.expiry == date.today() and chain:
            minutes_left = (15 * 60 + 30) - (
                chain.ts.astimezone(get_universe().market.tz).hour * 60
                + chain.ts.astimezone(get_universe().market.tz).minute
            )
            if 0 < minutes_left <= EXPIRY_CLOSE_WARN_MIN:
                add("warn", "expiry_close", f"{minutes_left}m to close on expiry day")

        exit_now = result.action == "exit" and trade.auto_exit
        # Conditional exits are explicit instructions: they do not need auto_exit.
        due = exit_conditions.due(trade, result.spot, total, set(result.leg_marks))
        for hit in due:
            add(hit.level, hit.code, hit.message)
            result.action = "exit"
        if (exit_now or due) and not self.market_open():
            add("warn", "exit_deferred", "market closed - auto-exit waits for the open")
            exit_now, due = False, []

        self._log_alerts(trade, alerts)
        result.alerts = alerts

        if exit_now:
            reason = "target" if hit_target else "stop" if hit_stop else "trail"
            log.info("auto-exiting trade %s (%s)", trade.id, reason)
            self.trades.exit_trade(session, trade, reason=reason)
            result.status = trade.status
        elif due:
            for hit in due:
                exit_conditions.fire(session, self.trades, trade, hit)
            result.status = trade.status

    @staticmethod
    def _log_alerts(trade: Trade, alerts: list[dict]) -> None:
        """Record this tick's alerts as trade events. A condition that persists
        (delta breach, beyond breakevens) is re-logged at most every
        ALERT_REPEAT_MIN, not on every 15-second tick."""
        now = datetime.now(UTC)
        last_seen: dict[str, datetime] = {}
        for event in trade.events:
            code = (event.payload or {}).get("code")
            if code and event.ts is not None:
                ts = event.ts if event.ts.tzinfo else event.ts.replace(tzinfo=UTC)
                last_seen[code] = max(last_seen.get(code, ts), ts)
        kinds = {"target": TradeEventKind.TARGET_HIT, "stop": TradeEventKind.SL_HIT}
        for alert in alerts:
            seen = last_seen.get(alert["code"])
            if seen is not None and now - seen < timedelta(minutes=ALERT_REPEAT_MIN):
                continue
            trade.log_event(
                kinds.get(alert["code"], TradeEventKind.ALERT),
                alert["message"],
                level=alert["level"],
                code=alert["code"],
            )


# ---------------------------------------------------------------------------
# portfolio level
# ---------------------------------------------------------------------------


def portfolio_summary(session: Session) -> dict:
    """Aggregate open risk, served by GET /api/portfolio."""
    trades = list(
        session.scalars(
            select(Trade).where(
                Trade.status.in_([TradeStatus.OPEN.value, TradeStatus.PENDING.value])
            )
        ).all()
    )
    today = datetime.now(UTC).date()
    closed_today = [
        t
        for t in session.scalars(
            select(Trade).where(Trade.status == TradeStatus.CLOSED.value)
        ).all()
        if t.exit_ts and t.exit_ts.date() == today
    ]

    by_underlying: dict[str, dict] = {}
    for t in trades:
        node = by_underlying.setdefault(
            t.underlying, {"mtm": 0.0, "delta": 0.0, "theta": 0.0, "vega": 0.0, "trades": 0}
        )
        node["mtm"] += t.total_pnl
        node["delta"] += t.net_delta or 0.0
        node["theta"] += t.net_theta or 0.0
        node["vega"] += t.net_vega or 0.0
        node["trades"] += 1

    return {
        "open_trades": len(trades),
        "open_mtm": round(sum(t.total_pnl for t in trades), 2),
        "realized_today": round(sum(t.total_pnl for t in closed_today), 2),
        "margin_blocked": round(sum(t.margin_blocked or 0 for t in trades), 2),
        "net_delta": round(sum(t.net_delta or 0 for t in trades), 2),
        "net_theta": round(sum(t.net_theta or 0 for t in trades), 2),
        "net_vega": round(sum(t.net_vega or 0 for t in trades), 2),
        "by_underlying": {
            k: {kk: round(vv, 2) for kk, vv in v.items()} for k, v in by_underlying.items()
        },
        "alerts": [a for t in trades for a in (t.alerts or [])][-10:],
    }
