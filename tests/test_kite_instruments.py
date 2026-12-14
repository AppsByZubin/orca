"""Kite contract identifiers come from Kite's instrument dump, stored as JSON
for the next few expiries of NIFTY and SENSEX."""

from __future__ import annotations

import json
from datetime import date, datetime

import httpx
import pytest

from orca import symbols
from orca.config import get_universe
from orca.domain import OptionType
from orca.symbols import IST, KiteInstruments, resolve_tradingsymbol

HEADER = (
    "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,"
    "tick_size,lot_size,instrument_type,segment,exchange"
)


def dump(*rows: str) -> str:
    return "\n".join([HEADER, *rows]) + "\n"


def nifty(token: int, sym: str, expiry: str, strike: int, kind: str) -> str:
    return f'{token},1,{sym},"NIFTY",0,{expiry},{strike},0.05,65,{kind},NFO-OPT,NFO'


# Shapes copied from the live dumps (Dec 2026). Five NIFTY expiries, one past.
NFO = dump(
    nifty(1, "NIFTY26D0825900CE", "2026-12-08", 25900, "CE"),  # expired
    nifty(13520386, "NIFTY26D1525900CE", "2026-12-15", 25900, "CE"),
    nifty(13520642, "NIFTY26D1525900PE", "2026-12-15", 25900, "PE"),
    nifty(15033858, "NIFTY26D2225900CE", "2026-12-22", 25900, "CE"),
    nifty(16409346, "NIFTY26DEC25900CE", "2026-12-29", 25900, "CE"),
    nifty(11304194, "NIFTY2710525900CE", "2027-01-05", 25900, "CE"),
    nifty(12308738, "NIFTY2711225900CE", "2027-01-12", 25900, "CE"),  # 5th: not kept
    '9,9,NIFTY26DECFUT,"NIFTY",0,2026-12-29,0,0.1,65,FUT,NFO-FUT,NFO',
    '7,7,BANKNIFTY26DEC50000CE,"BANKNIFTY",0,2026-12-29,50000,0.05,30,CE,NFO-OPT,NFO',
)
BFO = dump(
    '211470853,826058,SENSEX26D1784600CE,"SENSEX",0,2026-12-17,84600,0.05,20,CE,BFO-OPT,BFO',
    '212887557,831592,SENSEX2710786000CE,"SENSEX",0,2027-01-07,86000,0.05,25,CE,BFO-OPT,BFO',
)
MON_9AM = datetime(2026, 12, 14, 9, 0, tzinfo=IST)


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


def u(symbol: str):
    return get_universe().get(symbol)


def store(path, fetch, now=MON_9AM, clock=None) -> KiteInstruments:
    return KiteInstruments(
        fetch=fetch,
        cache_path=path,
        underlyings=lambda: [u("NIFTY"), u("SENSEX")],
        clock=clock or (lambda: now),
    )


@pytest.fixture
def path(tmp_path):
    return tmp_path / "kite_instruments.json"


def test_downloads_once_and_writes_next_four_expiries(path) -> None:
    fetch = Fetch({"NFO": NFO, "BFO": BFO})
    inst = store(path, fetch)

    c = inst.lookup(u("NIFTY"), date(2026, 12, 15), 25900, OptionType.PE)
    assert c and c.tradingsymbol == "NIFTY26D1525900PE" and c.instrument_token == 13520642
    assert c.exchange == "NFO" and c.lot_size == 65
    s = inst.lookup(u("SENSEX"), date(2027, 1, 7), 86000.0, OptionType.CE)
    assert s and s.tradingsymbol == "SENSEX2710786000CE" and s.lot_size == 25
    assert fetch.calls == ["NFO", "BFO"]

    doc = json.loads(path.read_text())
    assert datetime.fromisoformat(doc["generated_at"]) == MON_9AM
    assert list(doc["underlyings"]) == ["NIFTY", "SENSEX"]
    assert list(doc["underlyings"]["NIFTY"]["expiries"]) == [
        "2026-12-15",
        "2026-12-22",
        "2026-12-29",
        "2027-01-05",
    ]
    assert doc["underlyings"]["NIFTY"]["expiries"]["2026-12-15"][0] == {
        "strike": 25900,
        "option_type": "CE",
        "tradingsymbol": "NIFTY26D1525900CE",
        "instrument_token": 13520386,
        "exchange_token": 1,
        "lot_size": 65,
        "tick_size": 0.05,
    }
    assert doc["underlyings"]["SENSEX"]["exchange"] == "BFO"

    # Further lookups the same day never download again.
    inst.for_expiry(u("NIFTY"), date(2026, 12, 22))
    assert fetch.calls == ["NFO", "BFO"]


def test_fifth_expiry_and_futures_are_not_kept(path) -> None:
    inst = store(path, Fetch({"NFO": NFO, "BFO": BFO}))
    assert inst.lookup(u("NIFTY"), date(2027, 1, 12), 25900, OptionType.CE) is None
    assert {
        k: c.tradingsymbol for k, c in inst.for_expiry(u("NIFTY"), date(2026, 12, 29)).items()
    } == {(25900.0, OptionType.CE): "NIFTY26DEC25900CE"}


def test_a_new_process_reads_todays_file_without_downloading(path) -> None:
    store(path, Fetch({"NFO": NFO, "BFO": BFO})).lookup(
        u("NIFTY"), date(2026, 12, 15), 25900, OptionType.CE
    )
    later = Fetch({"NFO": NFO, "BFO": BFO})
    inst = store(path, later, now=datetime(2026, 12, 14, 14, 0, tzinfo=IST))
    c = inst.lookup(u("SENSEX"), date(2026, 12, 17), 84600, OptionType.CE)
    assert c and c.instrument_token == 211470853
    assert later.calls == []


@pytest.mark.parametrize(
    ("written", "now"),
    [
        (datetime(2026, 12, 13, 16, 0, tzinfo=IST), MON_9AM),  # yesterday's
        (datetime(2026, 12, 14, 7, 0, tzinfo=IST), MON_9AM),  # before Zerodha's new dump
    ],
)
def test_old_file_is_refreshed(path, written, now) -> None:
    store(path, Fetch({"NFO": NFO, "BFO": BFO}), now=written).lookup(
        u("NIFTY"), date(2026, 12, 15), 25900, OptionType.CE
    )
    fetch = Fetch({"NFO": NFO, "BFO": BFO})
    store(path, fetch, now=now).lookup(u("NIFTY"), date(2026, 12, 15), 25900, OptionType.CE)
    assert fetch.calls == ["NFO", "BFO"]
    assert datetime.fromisoformat(json.loads(path.read_text())["generated_at"]) == now


def test_morning_refresh_within_one_process(path) -> None:
    clock = [datetime(2026, 12, 14, 7, 0, tzinfo=IST)]
    fetch = Fetch({"NFO": NFO, "BFO": BFO})
    inst = store(path, fetch, clock=lambda: clock[0])
    inst.lookup(u("NIFTY"), date(2026, 12, 15), 25900, OptionType.CE)
    clock[0] = datetime(2026, 12, 14, 8, 30, tzinfo=IST)
    inst.lookup(u("NIFTY"), date(2026, 12, 15), 25900, OptionType.CE)
    assert len(fetch.calls) == 2
    clock[0] = MON_9AM
    inst.lookup(u("NIFTY"), date(2026, 12, 15), 25900, OptionType.CE)
    assert len(fetch.calls) == 4


def test_download_failure_uses_old_file_and_retries_later(path, monkeypatch) -> None:
    store(
        path, Fetch({"NFO": NFO, "BFO": BFO}), now=datetime(2026, 12, 11, 9, 0, tzinfo=IST)
    ).lookup(u("NIFTY"), date(2026, 12, 15), 25900, OptionType.CE)
    fetch = Fetch({"NFO": NFO, "BFO": BFO})
    fetch.fail = True
    tick = [1000.0]
    monkeypatch.setattr(symbols, "monotonic", lambda: tick[0])
    inst = store(path, fetch)

    c = inst.lookup(u("NIFTY"), date(2026, 12, 15), 25900, OptionType.CE)
    assert c and c.tradingsymbol == "NIFTY26D1525900CE"  # from Friday's file
    inst.lookup(u("NIFTY"), date(2026, 12, 15), 25900, OptionType.CE)
    assert fetch.calls == ["NFO"]  # not retried inside the window

    fetch.fail = False
    tick[0] += KiteInstruments.RETRY_SEC + 1
    inst.lookup(u("NIFTY"), date(2026, 12, 15), 25900, OptionType.CE)
    assert fetch.calls == ["NFO", "NFO", "BFO"]
    assert datetime.fromisoformat(json.loads(path.read_text())["generated_at"]) == MON_9AM


def test_corrupt_file_is_ignored(path) -> None:
    path.write_text("{not json")
    fetch = Fetch({"NFO": NFO, "BFO": BFO})
    assert store(path, fetch).lookup(u("NIFTY"), date(2026, 12, 15), 25900, OptionType.CE)
    assert fetch.calls == ["NFO", "BFO"] and json.loads(path.read_text())["underlyings"]


def test_underlying_missing_from_dump_does_not_block_the_other(path) -> None:
    inst = store(path, Fetch({"NFO": NFO, "BFO": dump()}))
    assert inst.lookup(u("NIFTY"), date(2026, 12, 15), 25900, OptionType.CE)
    assert inst.for_expiry(u("SENSEX"), date(2026, 12, 17)) == {}


def test_resolve_prefers_dump_over_formatter(path, monkeypatch) -> None:
    # A monthly expiry pulled forward by a holiday: the formatter says
    # NIFTY29D2426000PE, Zerodha says NIFTY29DEC26000PE.
    nfo = dump(nifty(15815426, "NIFTY29DEC26000PE", "2029-12-24", 26000, "PE"))
    inst = store(path, Fetch({"NFO": nfo, "BFO": BFO}), now=datetime(2029, 12, 20, 10, tzinfo=IST))
    monkeypatch.setattr(symbols, "instruments", inst)
    assert resolve_tradingsymbol(u("NIFTY"), date(2029, 12, 24), 26000, OptionType.PE) == (
        "NIFTY29DEC26000PE"
    )


def test_resolve_falls_back_to_formatter_when_offline() -> None:
    # conftest makes every download fail and gives an empty store.
    assert resolve_tradingsymbol(u("NIFTY"), date(2026, 12, 15), 25900, OptionType.CE) == (
        "NIFTY26D1525900CE"
    )
