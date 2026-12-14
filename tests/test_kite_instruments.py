"""Kite contract identifiers come from Kite's instrument dump, not the formatter."""

from __future__ import annotations

from datetime import date, datetime

import httpx
import pytest

from orca import symbols
from orca.config import get_universe
from orca.domain import OptionType
from orca.symbols import KiteInstruments, resolve_tradingsymbol

HEADER = (
    "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,"
    "tick_size,lot_size,instrument_type,segment,exchange"
)


def dump(*rows: str) -> str:
    return "\n".join([HEADER, *rows]) + "\n"


# Rows copied from the live dumps (Dec 2026); the last NIFTY row is a monthly
# expiry pulled forward by a holiday, which the formatter names as a weekly.
NFO = dump(
    '13520386,52814,NIFTY26D1525900CE,"NIFTY",0,2026-12-15,25900,0.05,65,CE,NFO-OPT,NFO',
    '13520642,52815,NIFTY26D1525900PE,"NIFTY",0,2026-12-15,25900,0.05,65,PE,NFO-OPT,NFO',
    '16409346,64099,NIFTY26DEC25900CE,"NIFTY",0,2026-12-29,25900,0.05,65,CE,NFO-OPT,NFO',
    '1,2,NIFTY29DEC26000PE,"NIFTY",0,2029-12-24,26000,0.05,65,PE,NFO-OPT,NFO',
    '9,9,NIFTY26DECFUT,"NIFTY",0,2026-12-29,0,0.1,65,FUT,NFO-FUT,NFO',
)
BFO = dump(
    '211470853,826058,SENSEX26D1784600CE,"SENSEX",0,2026-12-17,84600,0.05,20,CE,BFO-OPT,BFO',
    '212887557,831592,SENSEX2710786000CE,"SENSEX",0,2027-01-07,86000,0.05,25,CE,BFO-OPT,BFO',
)


class Fetch:
    def __init__(self, dumps: dict[str, str]) -> None:
        self.dumps = dumps
        self.calls: list[str] = []
        self.fail = False

    def __call__(self, exchange: str) -> str:
        self.calls.append(exchange)
        if self.fail:
            raise httpx.ConnectError("down")
        return self.dumps[exchange]


@pytest.fixture
def fetch(monkeypatch) -> Fetch:
    f = Fetch({"NFO": NFO, "BFO": BFO})
    monkeypatch.setattr(symbols.instruments, "_fetch", f)
    return f


def u(symbol: str):
    return get_universe().get(symbol)


def test_lookup_nifty_and_sensex(fetch) -> None:
    c = symbols.instruments.lookup(u("NIFTY"), date(2026, 12, 15), 25900, OptionType.PE)
    assert c and c.tradingsymbol == "NIFTY26D1525900PE" and c.instrument_token == 13520642
    assert c.exchange == "NFO" and c.lot_size == 65
    s = symbols.instruments.lookup(u("SENSEX"), date(2027, 1, 7), 86000.0, OptionType.CE)
    assert s and s.tradingsymbol == "SENSEX2710786000CE" and s.instrument_token == 212887557
    assert s.lot_size == 25
    assert symbols.instruments.lookup(u("NIFTY"), date(2026, 12, 15), 26000, OptionType.CE) is None
    assert fetch.calls == ["NFO", "BFO"]  # one download per exchange


def test_for_expiry_skips_futures_and_other_expiries(fetch) -> None:
    got = symbols.instruments.for_expiry(u("NIFTY"), date(2026, 12, 29))
    assert {k: c.tradingsymbol for k, c in got.items()} == {
        (25900.0, OptionType.CE): "NIFTY26DEC25900CE"
    }


def test_resolve_prefers_dump_over_formatter(fetch) -> None:
    # The formatter gets this one wrong (NIFTY29D2426000PE); the dump does not.
    assert resolve_tradingsymbol(u("NIFTY"), date(2029, 12, 24), 26000, OptionType.PE) == (
        "NIFTY29DEC26000PE"
    )


def test_resolve_falls_back_to_formatter_when_offline() -> None:
    # conftest makes every download fail.
    assert resolve_tradingsymbol(u("NIFTY"), date(2026, 12, 15), 25900, OptionType.CE) == (
        "NIFTY26D1525900CE"
    )


def test_failed_download_is_retried_later_not_cached(monkeypatch) -> None:
    f = Fetch({"NFO": NFO})
    f.fail = True
    inst = KiteInstruments(fetch=f)
    clock = [1000.0]
    monkeypatch.setattr(symbols, "monotonic", lambda: clock[0])
    assert inst.contracts("NFO") == {}
    assert inst.contracts("NFO") == {} and f.calls == ["NFO"]  # inside the retry window
    f.fail = False
    clock[0] += KiteInstruments.RETRY_SEC + 1
    assert len(inst.contracts("NFO")) == 4 and f.calls == ["NFO", "NFO"]


def test_daily_refresh_and_morning_republish() -> None:
    inst = KiteInstruments(fetch=lambda e: NFO)
    ist = symbols.IST
    inst._fetched_at["NFO"] = datetime(2026, 12, 14, 7, 30, tzinfo=ist)
    assert inst._stale("NFO", datetime(2026, 12, 14, 8, 0, tzinfo=ist)) is False
    assert inst._stale("NFO", datetime(2026, 12, 14, 9, 0, tzinfo=ist)) is True  # new dump out
    inst._fetched_at["NFO"] = datetime(2026, 12, 14, 9, 0, tzinfo=ist)
    assert inst._stale("NFO", datetime(2026, 12, 14, 15, 0, tzinfo=ist)) is False
    assert inst._stale("NFO", datetime(2026, 12, 15, 9, 0, tzinfo=ist)) is True  # next day


def test_failed_refresh_keeps_previous_index() -> None:
    f = Fetch({"NFO": NFO})
    inst = KiteInstruments(fetch=f)
    assert len(inst.contracts("NFO")) == 4
    inst._fetched_at["NFO"] = datetime(2020, 1, 1, tzinfo=symbols.IST)  # force stale
    f.fail = True
    assert len(inst.contracts("NFO")) == 4
