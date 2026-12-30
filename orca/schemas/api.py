"""Request/response models for the web API."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import AliasChoices, BaseModel, Field, model_validator


# --- session ----------------------------------------------------------------
class LoginRequest(BaseModel):
    username: str
    password: str


class SessionOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    username: str
    expires_at: int  # epoch seconds


# --- broker tokens ----------------------------------------------------------
class BrokerTokenIn(BaseModel):
    access_token: str = Field(min_length=1)


class BrokerTokenOut(BaseModel):
    broker: str
    label: str
    has_token: bool
    source: str | None = None  # "saved" (Tokens page) | "env" | None
    token_hint: str | None = None  # last 4 characters, never the token
    saved_at: datetime | None = None
    expires_at: datetime | None = None
    expired: bool
    rejected: bool
    in_use: bool  # this broker is the configured feed / gateway
    api_key_configured: bool
    needs_attention: bool  # missing, expired, or only an env token of unknown age
    verified: bool | None = None  # only on save/verify: did the broker accept it
    verify_detail: str | None = None


class TokenPushIn(BaseModel):
    """Today's access tokens. Send both, or just the one that changed."""

    zerodha: str | None = Field(default=None, validation_alias=AliasChoices("zerodha", "kite"))
    upstox: str | None = None


class TokenPushResult(BaseModel):
    ok: bool  # the broker confirmed that the token ORCA now holds works
    saved: bool  # the pushed token was stored (false if rejected or not sent)
    detail: str
    expires_at: datetime | None = None


class TokenPushOut(BaseModel):
    ok: bool  # both brokers are fine
    zerodha: TokenPushResult
    upstox: TokenPushResult


# --- market -----------------------------------------------------------------
class UnderlyingOut(BaseModel):
    symbol: str
    name: str
    lot_size: int
    strike_step: float
    option_exchange: str
    enabled: bool


class OptionQuoteOut(BaseModel):
    strike: float
    option_type: str
    ltp: float
    bid: float | None = None
    ask: float | None = None
    oi: int = 0
    oi_change: int = 0
    volume: int = 0
    iv: float | None = None
    delta: float | None = None
    theta: float | None = None
    vega: float | None = None
    instrument_key: str = ""
    tradingsymbol: str = ""
    kite_instrument_token: int | None = None


class ChainOut(BaseModel):
    underlying: str
    expiry: date
    spot: float
    ts: datetime
    atm_strike: float
    atm_iv: float | None = None
    dte: int
    source: str
    options: list[OptionQuoteOut]


# --- probability model --------------------------------------------------------
class SigmaRangeOut(BaseModel):
    sigmas: int
    lower: float
    upper: float
    prob: float


class StrikeProbabilityOut(BaseModel):
    strike: float
    iv: float  # the IV used for this strike
    iv_source: str  # "otm" (that strike's OTM option) | "itm" | "atm" (fallback)
    p_below: float
    p_above: float
    p_touch: float
    call_delta: float | None = None
    put_delta: float | None = None


class CurvePointOut(BaseModel):
    price: float
    density: float
    p_below: float


class ProbabilityOut(BaseModel):
    underlying: str
    expiry: date
    ts: datetime
    source: str
    spot: float
    atm_strike: float
    atm_iv: float
    dte: int
    t_years: float
    sigma: float  # atm_iv * sqrt(t_years): one standard deviation of log return
    ranges: list[SigmaRangeOut]
    strikes: list[StrikeProbabilityOut]
    curve: list[CurvePointOut]


# --- candidates / signals ---------------------------------------------------
class LegOut(BaseModel):
    strike: float
    option_type: str
    side: str
    lots: int
    lot_size: int
    quantity: int
    ref_price: float = 0.0
    instrument_key: str = ""
    tradingsymbol: str = ""


class CandidateOut(BaseModel):
    signal_id: int | None = None
    strategy_id: str
    template: str
    underlying: str
    expiry: date
    spot: float
    score: float | None = None
    expected_return: float | None = None
    score_source: str = "heuristic"
    net_credit: float
    max_loss: float | None = None
    margin_estimate: float | None = None
    prob_of_profit: float | None = None
    breakevens: list[float] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    legs: list[LegOut] = Field(default_factory=list)
    features: dict[str, float] = Field(default_factory=dict)
    ts: datetime | None = None


class ScanRequest(BaseModel):
    symbols: list[str] | None = None
    lots: int = 1
    max_dte: int | None = None
    persist: bool = True
    limit: int = 25


# --- trades -----------------------------------------------------------------
class TradeLegOut(BaseModel):
    id: int
    strike: float
    option_type: str
    side: str
    lots: int
    quantity: int
    status: str
    entry_price: float | None = None
    exit_price: float | None = None
    ltp: float | None = None
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0
    delta: float | None = None
    theta: float | None = None
    vega: float | None = None
    tradingsymbol: str = ""


class ExitConditionIn(BaseModel):
    """Square off when a level is reached. ASSET_LTP watches the underlying's
    LTP (`above` and/or `below`); PNL watches rupee P&L (`target_amount` and/or
    `stop_loss_amount`, both positive). No leg_ids means every leg."""

    kind: Literal["ASSET_LTP", "PNL"]
    above: float | None = Field(None, gt=0)
    below: float | None = Field(None, gt=0)
    target_amount: float | None = Field(None, gt=0)
    stop_loss_amount: float | None = Field(None, gt=0)
    leg_ids: list[int] = Field(default_factory=list)

    @model_validator(mode="after")
    def _levels_match_kind(self) -> ExitConditionIn:
        ltp = [v for v in (self.above, self.below) if v is not None]
        pnl = [v for v in (self.target_amount, self.stop_loss_amount) if v is not None]
        if self.kind == "ASSET_LTP":
            if not ltp or pnl:
                raise ValueError("an ASSET_LTP condition takes above and/or below, nothing else")
            if len(ltp) == 2 and self.above <= self.below:
                raise ValueError("above must be higher than below")
        elif not pnl or ltp:
            raise ValueError(
                "a PNL condition takes target_amount and/or stop_loss_amount, nothing else"
            )
        return self


class ExitConditionOut(BaseModel):
    id: int
    kind: str  # ASSET_LTP | PNL
    above: float | None = None
    below: float | None = None
    target_amount: float | None = None
    stop_loss_amount: float | None = None
    leg_ids: list[int] = Field(default_factory=list)  # empty = every leg
    status: str  # ACTIVE | TRIGGERED | LAPSED (its legs closed some other way)
    triggered_at: datetime | None = None
    trigger_note: str | None = None


class TradeOut(BaseModel):
    id: int
    underlying: str
    expiry: date
    strategy_id: str
    template: str
    status: str
    lots: int
    lot_size: int
    entry_credit: float
    realized_pnl: float
    unrealized_pnl: float
    charges: float
    total_pnl: float
    margin_blocked: float | None = None
    stop_loss_amount: float | None = None
    target_amount: float | None = None
    auto_exit: bool = False
    trail_to_breakeven: bool = False
    net_delta: float | None = None
    net_theta: float | None = None
    net_vega: float | None = None
    max_profit_seen: float = 0.0
    max_loss_seen: float = 0.0
    entry_ts: datetime | None = None
    exit_ts: datetime | None = None
    last_tracked_at: datetime | None = None
    alerts: list[dict] = Field(default_factory=list)
    meta: dict = Field(default_factory=dict)
    legs: list[TradeLegOut] = Field(default_factory=list)
    exit_conditions: list[ExitConditionOut] = Field(default_factory=list)


class ExitLegsRequest(BaseModel):
    leg_ids: list[int] = Field(min_length=1)
    reason: str = "manual-legs"


class PositionLegOut(BaseModel):
    id: int
    strike: float
    option_type: str
    side: str
    status: str
    lots: int
    quantity: int  # signed: + bought, - sold
    avg: float | None = None
    ltp: float | None = None  # live while open; the exit price once closed
    exit_price: float | None = None
    booked: float
    unbooked: float
    pnl: float
    live: bool  # false: no live price, ltp is the last stored mark
    tradingsymbol: str = ""
    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    vega: float | None = None


class PositionOut(BaseModel):
    """A trade marked at live prices, read-only (nothing is stored). P&L
    figures are rupees; max_profit/max_loss are P&L at expiry including what
    is booked, null meaning unlimited. decay is the time value still in the
    open legs: what the position earns (+) or pays (-) by expiry if spot holds."""

    trade_id: int
    underlying: str
    expiry: date
    dte: int
    status: str
    ts: datetime
    source: str
    lot_size: int
    spot: float | None = None
    prev_close: float | None = None
    change: float | None = None
    change_pct: float | None = None
    total_pnl: float  # booked + unbooked - charges, as Trade.total_pnl
    booked: float
    unbooked: float
    charges: float
    max_profit: float | None = None
    max_loss: float | None = None
    breakevens: list[float] = Field(default_factory=list)
    delta: float
    delta_fut: float  # delta in futures lots
    gamma: float
    theta: float
    vega: float
    decay: float
    margin_blocked: float | None = None
    legs: list[PositionLegOut] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


# --- orders -----------------------------------------------------------------
class OrderFillOut(BaseModel):
    id: int
    fill_id: str | None = None
    qty: int
    price: float
    ts: datetime


class OrderOut(BaseModel):
    """One row of broker_orders, with the trade/leg/account it belongs to."""

    id: int
    placed_at: datetime
    gateway: str
    account: str | None = None
    trade_id: int | None = None
    leg_id: int | None = None
    parent_order_id: int | None = None
    underlying: str | None = None
    expiry: date | None = None
    strategy_id: str | None = None
    leg: str | None = None  # "SELL 25700CE"
    client_order_id: str | None = None
    broker_order_id: str | None = None
    exchange_order_id: str | None = None
    tag: str | None = None
    tradingsymbol: str
    exchange: str
    transaction_type: str
    product: str
    order_type: str
    purpose: str
    quantity: int
    price: float | None = None
    trigger_price: float | None = None
    filled_quantity: int
    average_price: float | None = None
    status: str
    message: str | None = None
    fills: list[OrderFillOut] = Field(default_factory=list)


class TradeFromSignalRequest(BaseModel):
    signal_id: int
    lots: int = 1
    auto_exit: bool = False
    place: bool = True  # send the entry basket immediately
    notes: str | None = None


class ManualLegIn(BaseModel):
    strike: float
    option_type: str
    side: str
    lots: int = 1
    instrument_key: str = ""
    tradingsymbol: str = ""


class ManualTradeRequest(BaseModel):
    underlying: str
    expiry: date
    legs: list[ManualLegIn]
    lots: int = 1
    strategy_id: str = "manual"
    auto_exit: bool = False
    place: bool = True


class CustomLegIn(BaseModel):
    """One leg of a hand-built trade. Prices come from the live chain server-side."""

    strike: float = Field(gt=0)
    option_type: Literal["CE", "PE"]
    side: Literal["BUY", "SELL"]
    lots: int = Field(1, ge=1, le=100)


class CustomLegsRequest(BaseModel):
    underlying: str
    expiry: date
    legs: list[CustomLegIn] = Field(min_length=1, max_length=8)


class CustomTradeRequest(CustomLegsRequest):
    place: bool = True  # False keeps it as a DRAFT
    auto_exit: bool = False
    notes: str | None = None
    # Leave out to use the defaults ORCA derives from the entry credit/debit.
    stop_loss_amount: float | None = Field(None, gt=0)
    target_amount: float | None = Field(None, gt=0)


class CustomAdjustRequest(CustomLegsRequest):
    """Move the legs: shift/width/hedge in strike steps (negative moves
    down/in), lots in units of the position's smallest lot ratio."""

    shift: int = Field(0, ge=-40, le=40)
    width: int = Field(0, ge=-40, le=40)
    hedge: int = Field(0, ge=-40, le=40)
    lots: int = Field(0, ge=-100, le=100)


class CustomStructureOut(BaseModel):
    """What the leg set is, and the distances Shift / Width / Hedge act on."""

    name: str
    width: float | None = None  # null: no sold put + call pair
    hedge: float | None = None  # null: no wings, or wings at different distances
    can_width: bool
    can_hedge: bool
    multiplier: int = 1  # copies of the smallest lot ratio (2 for a 2x4)


class CustomAdjustOut(BaseModel):
    legs: list[CustomLegIn]
    structure: CustomStructureOut


class CustomLegOut(BaseModel):
    strike: float
    option_type: str
    side: str
    lots: int
    lot_size: int
    quantity: int
    price: float  # what the payoff assumes: bid for sells, ask for buys, else LTP
    ltp: float
    bid: float | None = None
    ask: float | None = None
    iv: float | None = None
    delta: float | None = None
    theta: float | None = None
    vega: float | None = None
    tradingsymbol: str
    instrument_key: str


class CustomPreviewOut(BaseModel):
    """A custom trade priced off the live chain. max_profit/max_loss are P&L
    values (a loss is negative); null means unlimited. net_credit is the whole
    position's premium: positive collects, negative pays."""

    underlying: str
    expiry: date
    spot: float
    ts: datetime
    source: str
    dte: int
    legs: list[CustomLegOut]
    net_credit: float
    max_profit: float | None = None
    max_loss: float | None = None
    breakevens: list[float] = Field(default_factory=list)
    prob_of_profit: float | None = None
    margin_estimate: float | None = None
    net_delta: float
    net_gamma: float
    net_theta: float
    net_vega: float
    curve: list[list[float]] = Field(default_factory=list)  # P&L at expiry
    curve_today: list[list[float]] = Field(default_factory=list)  # theoretical P&L now
    structure: CustomStructureOut
    violations: list[str] = Field(default_factory=list)  # risk checks that block placing
    warnings: list[str] = Field(default_factory=list)  # worth knowing, not blocking
    can_place: bool


class TradeUpdateRequest(BaseModel):
    stop_loss_amount: float | None = None
    target_amount: float | None = None
    auto_exit: bool | None = None
    trail_to_breakeven: bool | None = None
    notes: str | None = None


class PayoffOut(BaseModel):
    """Expiry payoff. max_profit/max_loss are P&L values, so a loss is negative
    (unlike CandidateOut.max_loss, which is a positive magnitude). max_loss is
    null when a naked short leg makes it undefined."""

    spot: float
    net_credit: float
    max_profit: float | None = None
    max_loss: float | None = None
    breakevens: list[float] = Field(default_factory=list)
    prob_of_profit: float | None = None
    curve: list[list[float]] = Field(default_factory=list)
    current_mtm: float | None = None


# --- model / system ---------------------------------------------------------
class ModelInfoOut(BaseModel):
    name: str
    is_fitted: bool
    trained_at: str = ""
    n_samples: int = 0
    synthetic: bool = False
    metrics: dict = Field(default_factory=dict)
    label_definition: str = ""
    top_features: dict[str, float] = Field(default_factory=dict)


class TrainRequest(BaseModel):
    name: str = "default"
    synthetic: bool = False
    rows: int = 4000
    underlying: str | None = None
    target_pct: float = 0.5
    stop_multiple: float = 2.0


class HealthOut(BaseModel):
    ok: bool
    env: str
    version: str
    market_open: bool
    feed: dict
    gateway: dict
    trading_enabled: bool
    model: ModelInfoOut
    universe: list[str]


# --- market events ------------------------------------------------------------
class MarketEventOut(BaseModel):
    id: int
    source: str
    source_label: str
    category: str  # central_bank | economic_data | oil | market | fiscal
    region: str  # IN | US | EU | JP | CN | GLOBAL
    title: str
    event_date: date  # IST date the Indian market reacts on
    event_time: datetime | None = None  # None = time not published (all day)
    span_start: date | None = None  # multi-day meetings, publisher's dates
    span_end: date | None = None
    impact: str  # high | medium | low
    tentative: bool = False
    is_decision: bool | None = None
    # "intraday" (during NSE hours) | "next_open" (overnight gap) | None (time unknown)
    reaction: str | None = None
    details: str | None = None
    url: str | None = None
    meta: dict = Field(default_factory=dict)
    updated_at: datetime | None = None


class EventSourceOut(BaseModel):
    source: str
    label: str
    category: str
    cadence: str  # daily | weekly | monthly | config
    url: str | None = None
    enabled: bool
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    ok: bool | None = None  # None = never pulled
    message: str | None = None
    fetched: int = 0  # records in the last good pull
    upcoming: int = 0  # stored events from today on
    next_due_at: datetime | None = None  # None = every run (config) or never pulled


# --- P&L report ---------------------------------------------------------------
class PnlGroupOut(BaseModel):
    key: str
    trades: int
    wins: int
    gross: float
    charges: float
    net: float


class PnlDayOut(BaseModel):
    date: str  # IST exit date, YYYY-MM-DD
    trades: int
    wins: int
    gross: float
    charges: float
    net: float
    cumulative: float  # net, running from the start of the period


class PnlSummaryOut(BaseModel):
    trades: int
    wins: int  # by net P&L
    losses: int
    gross: float
    charges: float
    net: float
    win_rate: float | None = None
    avg_win: float | None = None
    avg_loss: float | None = None
    expectancy: float | None = None  # average net P&L per trade
    profit_factor: float | None = None  # None without a losing trade
    best: float | None = None
    worst: float | None = None
    max_drawdown: float  # positive, on the net P&L of closed trades


class PnlOpenOut(BaseModel):
    trades: int
    booked: float
    unrealized: float
    charges: float


class PnlLegOut(BaseModel):
    id: int
    label: str
    tradingsymbol: str
    side: str
    quantity: int
    entry_price: float | None = None
    exit_price: float | None = None
    exit_ts: datetime | None = None
    pnl: float  # before charges


class PnlTradeOut(BaseModel):
    id: int
    account: str | None = None
    underlying: str
    expiry: date
    strategy_id: str
    template: str
    lots: int
    entry_ts: datetime | None = None
    exit_ts: datetime | None = None
    entry_spot: float | None = None
    exit_spot: float | None = None
    exit_reason: str | None = None
    entry_credit: float
    gross: float
    charges: float
    net: float
    legs: list[PnlLegOut] = Field(default_factory=list)


class PnlReportOut(BaseModel):
    """Trades closed in the period, by IST exit date. `open` is the current
    state of trades still open, which no other figure here includes."""

    start: date | None = None
    end: date | None = None
    accounts: list[str]
    summary: PnlSummaryOut
    daily: list[PnlDayOut]
    by_underlying: list[PnlGroupOut]
    by_strategy: list[PnlGroupOut]
    by_exit_reason: list[PnlGroupOut]
    open: PnlOpenOut
    trades: list[PnlTradeOut]
