"""Symbol translation between the data feed and the order gateway.

ORCA reads prices from Upstox and sends orders to Zerodha Kite, so every leg
carries two identifiers:

    instrument_key   "NSE_FO|12345"            Upstox - what we quote
    tradingsymbol    "NIFTY25N1125000CE"       Kite   - what we trade

Kite option tradingsymbols:
    weekly   <NAME><YY><M><DD><STRIKE><CE|PE>   NIFTY25N1125000CE   (M: 1-9,O,N,D)
    monthly  <NAME><YY><MMM><STRIKE><CE|PE>     NIFTY25NOV25000CE

Kite's instrument dump is the only authoritative mapping, so the live paths
(the Upstox chain, trade creation) take the tradingsymbol and instrument_token
from `instruments` and fall back to the formatter below only when the dump is
unavailable. The formatter is right for most contracts but not all - e.g. a monthly expiry
moved a day earlier by a holiday (NIFTY 2029-12-24, Kite: NIFTY29DEC...) is
formatted as a weekly because a later date in the month still looks free.
"""

from __future__ import annotations

import csv
import io
import json
import os
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

import httpx

from orca.config import DATA_DIR, Underlying
from orca.domain import OptionType
from orca.logging_setup import get_logger

log = get_logger(__name__)

IST = ZoneInfo("Asia/Kolkata")

MONTH_CODE = {10: "O", 11: "N", 12: "D"}
KITE_INSTRUMENTS_URL = "https://api.kite.trade/instruments/{exchange}"


def is_monthly_expiry(expiry: date) -> bool:
    """True when no later weekly expiry exists in the same calendar month."""
    return (expiry + timedelta(days=7)).month != expiry.month


def _fmt_strike(strike: float) -> str:
    return str(int(strike)) if float(strike).is_integer() else str(strike)


def kite_tradingsymbol(
    underlying: Underlying,
    expiry: date,
    strike: float,
    option_type: OptionType,
    monthly: bool | None = None,
) -> str:
    """Format a Kite option tradingsymbol (best-effort, see module docstring)."""
    name = underlying.kite_symbol_prefix
    yy = f"{expiry.year % 100:02d}"
    if monthly is None:
        monthly = is_monthly_expiry(expiry)
    if monthly:
        return f"{name}{yy}{expiry.strftime('%b').upper()}{_fmt_strike(strike)}{option_type.value}"
    month = MONTH_CODE.get(expiry.month, str(expiry.month))
    return f"{name}{yy}{month}{expiry.day:02d}{_fmt_strike(strike)}{option_type.value}"


@dataclass(frozen=True)
class KiteContract:
    """One option contract as Zerodha lists it - the identifiers Kite accepts."""

    tradingsymbol: str  # what orders are placed with, e.g. NIFTY26D1525900CE
    instrument_token: int  # Kite's numeric key (quotes, websocket, historical)
    exchange_token: int
    exchange: str  # NFO / BFO
    lot_size: int
    tick_size: float


ContractKey = tuple[str, str, float, str]  # (ORCA symbol, expiry ISO, strike, CE|PE)


class KiteInstruments:
    """Kite identifiers for the next few expiries of every enabled underlying
    (NIFTY, SENSEX), kept in a JSON file so they are not downloaded all the time.

    Source: Kite's public instrument dump, https://api.kite.trade/instruments/<exchange>
    (no token needed). Zerodha regenerates it every trading morning, so:

    - in memory and still today's            -> used as is
    - else the JSON file, if it is today's   -> loaded (shared across restarts
                                                and between the web and scheduler
                                                processes, which share ORCA_DATA_DIR)
    - else download, keep the next EXPIRIES expiries, rewrite the file.

    "Today's" means taken on the current IST date, and after REFRESH_AFTER once
    that time has passed (a copy taken at 07:00 predates Zerodha's new dump). A
    failed download is retried after RETRY_SEC; meanwhile an older file is used
    rather than nothing. Contracts beyond the stored expiries are not found, and
    callers fall back to the formatter.
    """

    EXPIRIES = 4
    REFRESH_AFTER = time(8, 45)  # IST
    RETRY_SEC = 300.0
    FILENAME = "kite_instruments.json"

    def __init__(
        self,
        fetch: Callable[[str], str] | None = None,
        cache_path: Path | None = None,
        underlyings: Callable[[], list[Underlying]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._fetch = fetch or _download
        self._clock = clock or (lambda: datetime.now(IST))
        self._cache_path = cache_path
        self._underlyings = underlyings or _enabled_underlyings
        self._lock = threading.Lock()
        self._index: dict[ContractKey, KiteContract] = {}
        self._generated_at: datetime | None = None
        self._failed_at: float | None = None

    @property
    def cache_path(self) -> Path:
        return self._cache_path or DATA_DIR / self.FILENAME

    # -- lookups ---------------------------------------------------------
    def lookup(
        self, underlying: Underlying, expiry: date, strike: float, option_type: OptionType
    ) -> KiteContract | None:
        key = (underlying.symbol, expiry.isoformat(), float(strike), option_type.value)
        return self._current().get(key)

    def for_expiry(
        self, underlying: Underlying, expiry: date
    ) -> dict[tuple[float, OptionType], KiteContract]:
        """The contracts of one underlying and expiry, keyed (strike, CE|PE)."""
        sym, iso = underlying.symbol, expiry.isoformat()
        return {
            (strike, OptionType(kind)): c
            for (s, e, strike, kind), c in self._current().items()
            if s == sym and e == iso
        }

    def clear(self) -> None:
        """Forget the in-memory copy (the file is kept)."""
        with self._lock:
            self._index = {}
            self._generated_at = None
            self._failed_at = None

    # -- loading ---------------------------------------------------------
    def _stale(self, generated_at: datetime | None, now: datetime) -> bool:
        if generated_at is None:
            return True
        taken = generated_at.astimezone(IST)
        if taken.date() != now.date():
            return True
        return taken.time() < self.REFRESH_AFTER <= now.time()

    def _current(self) -> dict[ContractKey, KiteContract]:
        now = self._clock().astimezone(IST)
        with self._lock:
            if not self._stale(self._generated_at, now):
                return self._index
            if self._failed_at is not None and monotonic() - self._failed_at < self.RETRY_SEC:
                return self._index
            wanted = self._underlyings()
            stored = self._read_file()
            if stored and not self._stale(stored[0], now) and _covers(stored[1], wanted):
                self._adopt(*stored)
                return self._index
            try:
                doc = self._build(wanted, now)
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                log.warning("could not download kite instruments: %s", exc)
                self._failed_at = monotonic()
                if stored and (self._generated_at is None or stored[0] > self._generated_at):
                    self._adopt(*stored)  # an old file beats nothing
                return self._index
            self._write_file(doc, now)
            self._adopt(now, doc)
            self._failed_at = None
            return self._index

    def _build(self, underlyings: list[Underlying], now: datetime) -> dict:
        """Download each exchange's dump once and keep the next EXPIRIES expiries."""
        today = now.date().isoformat()
        rows_by_exchange: dict[str, list[dict]] = {}
        out: dict[str, dict] = {}
        for u in underlyings:
            ex = u.option_exchange
            if ex not in rows_by_exchange:
                rows_by_exchange[ex] = list(csv.DictReader(io.StringIO(self._fetch(ex))))
            options = [
                r
                for r in rows_by_exchange[ex]
                if r.get("name") == u.kite_symbol_prefix
                and r.get("instrument_type") in ("CE", "PE")
                and (r.get("expiry") or "") >= today
            ]
            expiries = sorted({r["expiry"] for r in options})[: self.EXPIRIES]
            if not expiries:
                log.warning("kite's %s dump has no %s options", ex, u.kite_symbol_prefix)
            out[u.symbol] = {
                "kite_name": u.kite_symbol_prefix,
                "exchange": ex,
                "expiries": {
                    e: sorted(
                        (_contract_json(r) for r in options if r["expiry"] == e),
                        key=lambda c: (c["strike"], c["option_type"]),
                    )
                    for e in expiries
                },
            }
            log.info(
                "kite instruments: %s %s (%d contracts)",
                u.symbol,
                ", ".join(expiries),
                sum(len(v) for v in out[u.symbol]["expiries"].values()),
            )
        if not any(entry["expiries"] for entry in out.values()):
            raise ValueError("kite's instrument dump has none of our option contracts")
        return out

    def _adopt(self, generated_at: datetime, doc: dict) -> None:
        index: dict[ContractKey, KiteContract] = {}
        for sym, entry in doc.items():
            for expiry, contracts in entry["expiries"].items():
                for c in contracts:
                    index[(sym, expiry, float(c["strike"]), c["option_type"])] = KiteContract(
                        tradingsymbol=c["tradingsymbol"],
                        instrument_token=int(c["instrument_token"]),
                        exchange_token=int(c.get("exchange_token") or 0),
                        exchange=entry["exchange"],
                        lot_size=int(c.get("lot_size") or 0),
                        tick_size=float(c.get("tick_size") or 0),
                    )
        self._index = index
        self._generated_at = generated_at

    # -- the file --------------------------------------------------------
    def _read_file(self) -> tuple[datetime, dict] | None:
        path = self.cache_path
        try:
            raw = json.loads(path.read_text())
            return datetime.fromisoformat(raw["generated_at"]), raw["underlyings"]
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("ignoring unreadable %s: %s", path, exc)
            return None

    def _write_file(self, doc: dict, generated_at: datetime) -> None:
        path = self.cache_path
        payload = {
            "generated_at": generated_at.isoformat(),
            "source": KITE_INSTRUMENTS_URL,
            "underlyings": doc,
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Write-then-rename, so a reader in another process never sees half a file.
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".kite_instruments.")
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(payload, f, indent=1)
                os.replace(tmp, path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        except OSError as exc:
            log.warning("could not write %s: %s", path, exc)


def _enabled_underlyings() -> list[Underlying]:
    from orca.config import get_universe

    return [u for u in get_universe().underlyings if u.enabled]


def _covers(doc: dict, underlyings: list[Underlying]) -> bool:
    return all(u.symbol in doc for u in underlyings)


def _contract_json(row: dict) -> dict:
    strike = float(row["strike"])
    return {
        "strike": int(strike) if strike.is_integer() else strike,
        "option_type": row["instrument_type"],
        "tradingsymbol": row["tradingsymbol"],
        "instrument_token": int(row["instrument_token"]),
        "exchange_token": int(row.get("exchange_token") or 0),
        "lot_size": int(float(row.get("lot_size") or 0)),
        "tick_size": float(row.get("tick_size") or 0),
    }


def _download(exchange: str) -> str:
    resp = httpx.get(
        KITE_INSTRUMENTS_URL.format(exchange=exchange), timeout=60.0, follow_redirects=True
    )
    resp.raise_for_status()
    return resp.text


instruments = KiteInstruments()


def resolve_from_instruments(
    underlying: Underlying, expiry: date, strike: float, option_type: OptionType
) -> str | None:
    """Authoritative lookup of a tradingsymbol in Kite's instrument dump."""
    contract = instruments.lookup(underlying, expiry, strike, option_type)
    return contract.tradingsymbol if contract else None


def resolve_tradingsymbol(
    underlying: Underlying, expiry: date, strike: float, option_type: OptionType
) -> str:
    """Kite's own tradingsymbol for the contract; the formatted guess only when
    the contract is not in the stored expiries or the dump is unavailable."""
    found = resolve_from_instruments(underlying, expiry, strike, option_type)
    if found:
        return found
    guess = kite_tradingsymbol(underlying, expiry, strike, option_type)
    log.warning("%s not in the stored kite instruments; using formatted symbol", guess)
    return guess


def clear_instrument_cache() -> None:
    instruments.clear()
