"""Market events: source parsers (on fixtures shaped like the real pages), the
pull/store rules, and the /api/events surface. No network."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from orca.events.base import (
    ECONOMIC_DATA,
    IST,
    EventRecord,
    EventSource,
    FetchContext,
    SourceError,
    as_time,
)
from orca.events.central_banks import RbiSource, parse_boj, parse_ecb, parse_fomc
from orca.events.market import parse_opec_release, parse_upstox_holidays
from orca.events.releases import MospiSource, parse_bls, parse_forexfactory
from orca.services import events as svc


def ctx(config: dict | None = None, today: date = date(2026, 11, 29)) -> FetchContext:
    return FetchContext(http=httpx.Client(), config=config or {}, today=today)


# --- Fed ---------------------------------------------------------------------------
FOMC = """
<div class="panel-heading"><h4><a id="1">2026 FOMC Meetings</a></h4></div>
<div class="row fomc-meeting"><div class="fomc-meeting__month col"><strong>Apr/May</strong></div>
  <div class="fomc-meeting__date col">30-1</div><div>Press Conference</div></div>
<div class="row fomc-meeting"><div class="fomc-meeting--shaded fomc-meeting__month col">
  <strong>December</strong></div><div class="fomc-meeting__date col">8-9*</div></div>
<div class="panel-footer">* Meeting associated with a Summary of Economic Projections.</div>
<div class="panel-heading"><h4><a id="2">2027 FOMC Meetings</a></h4></div>
<div class="row fomc-meeting"><div class="fomc-meeting__month col"><strong>January</strong></div>
  <div class="fomc-meeting__date col">26-27</div></div>
<div class="row fomc-meeting"><div class="fomc-meeting__month col"><strong>August</strong></div>
  <div class="fomc-meeting__date col">22 (notation vote)</div></div>
<div class="row fomc-meeting"><div class="fomc-meeting__month col"><strong>October</strong></div>
  <div class="fomc-meeting__date col">26-27</div>
  <div class="fomc-meeting__minutes"><p>Monetary Policy Strategy Meeting</p></div></div>
<div class="panel-footer">Note: Each meeting date is tentative until confirmed.</div>
"""


def test_fomc_parses_cross_month_sep_strategy_and_tentative() -> None:
    recs = {r.span_start: r for r in parse_fomc(FOMC, today=date(2026, 4, 1))}
    assert len(recs) == 4, "the notation vote is not a meeting"

    aprmay = recs[date(2026, 4, 30)]
    assert aprmay.span_end == date(2026, 5, 1)
    assert not aprmay.tentative, "the next meeting is confirmed"

    dec = recs[date(2026, 12, 8)]
    assert dec.meta["sep"] and dec.tentative and dec.is_decision
    # 2:00 pm EST on Dec 9 is 00:30 IST on Dec 10 - the day NSE reacts.
    assert dec.event_time.astimezone(IST) == datetime(2026, 12, 10, 0, 30, tzinfo=IST)
    assert dec.event_date == date(2026, 12, 10)

    oct27 = recs[date(2027, 10, 26)]
    assert oct27.is_decision is False and oct27.event_time is None
    assert oct27.impact == "medium" and "no decision" in oct27.title


# --- ECB ---------------------------------------------------------------------------
ECB = """
<dl>
<dt> 16/12/2026 </dt><dd>Governing Council of the ECB: monetary policy meeting in Frankfurt
 (Day 1)<br></dd>
<dt> 17/12/2026 </dt><dd>Governing Council of the ECB: monetary policy meeting in Frankfurt
 (Day 2), followed by press conference<br></dd>
<dt> 24/02/2027 </dt><dd>Governing Council of the ECB: non-monetary policy meeting (virtual)</dd>
</dl>
"""


def test_ecb_keeps_only_policy_decisions() -> None:
    (rec,) = parse_ecb(ECB, today=date(2026, 11, 29))
    assert (rec.span_start, rec.span_end) == (date(2026, 12, 16), date(2026, 12, 17))
    assert rec.event_time.astimezone(IST).time() == time(18, 45)  # 14:15 CET
    assert "Frankfurt" in rec.details


# --- BoJ ---------------------------------------------------------------------------
BOJ = """
<table><caption class="non-caption">Table : 2027</caption><thead><tr><th>Date</th></tr></thead>
<tbody>
<tr><td>Apr. 30
  (Fri.), May 1 (Sat.)</td><td>May 1 (Sat.)</td><td>-</td><td>-</td></tr>
<tr><td><a href="/x.pdf">Dec. 16 (Thurs.), 17 (Fri.) [PDF 171KB]</a></td><td>-</td></tr>
</tbody></table>
"""


def test_boj_handles_line_breaks_cross_month_and_pdf_links() -> None:
    first, second = parse_boj(BOJ, today=date(2026, 11, 29))
    assert (first.span_start, first.span_end) == (date(2027, 4, 30), date(2027, 5, 1))
    assert first.meta["outlook_report"] and first.event_time is None
    assert (second.span_start, second.event_date) == (date(2027, 12, 16), date(2027, 12, 17))
    assert not second.meta["outlook_report"]


# --- BLS iCal ---------------------------------------------------------------------
BLS = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
    "BEGIN:VEVENT\r\nUID:bls-1\r\nDTSTART;TZID=US-Eastern:20261204T083000\r\n"
    "SUMMARY:Employment Situation for November\r\n  2026\r\nEND:VEVENT\r\n"
    "BEGIN:VEVENT\r\nUID:bls-2\r\nDTSTART:20261210T133000Z\r\n"
    "SUMMARY:Consumer Price Index for November 2026\r\nEND:VEVENT\r\n"
    "BEGIN:VEVENT\r\nUID:bls-3\r\nDTSTART:20261211T133000Z\r\n"
    "SUMMARY:Real Earnings for November 2026\r\nEND:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)


def test_bls_ical_unfolds_converts_and_filters() -> None:
    jobs, cpi = parse_bls(BLS, today=date(2026, 11, 29))
    assert jobs.title == "US jobs report (November 2026)", "folded SUMMARY was unfolded"
    # Unknown TZID "US-Eastern" falls back to ET: 8:30 am ET = 7:00 pm IST.
    assert jobs.event_time.astimezone(IST) == datetime(2026, 12, 4, 19, 0, tzinfo=IST)
    assert cpi.title.startswith("US CPI") and cpi.impact == "high"


def test_bls_rejects_an_html_block_page() -> None:
    with pytest.raises(SourceError):
        parse_bls("<html>Access Denied</html>", today=date(2026, 11, 29))


# --- ForexFactory -------------------------------------------------------------------
def test_forexfactory_merges_same_moment_and_filters() -> None:
    at = "2026-12-04T08:30:00-05:00"
    rows = [
        {"title": "Average Hourly Earnings m/m", "country": "USD", "date": at, "impact": "High",
         "forecast": "0.3%", "previous": "0.4%"},
        {"title": "Non-Farm Employment Change", "country": "USD", "date": at, "impact": "High",
         "forecast": "92K", "previous": "165K"},
        {"title": "Unemployment Rate", "country": "USD", "date": at, "impact": "High"},
        {"title": "Employment Change", "country": "CAD", "date": at, "impact": "High"},
        {"title": "Prelim IP m/m", "country": "JPY", "date": at, "impact": "Low"},
    ]  # fmt: skip
    (rec,) = parse_forexfactory(rows, date(2026, 11, 29), ["High"], ["USD", "JPY"])
    assert rec.title == "US: Non-Farm Employment Change (+2 more)"
    assert rec.region == "US" and rec.event_date == date(2026, 12, 4)
    assert "forecast 92K" in rec.details


# --- Upstox holidays ---------------------------------------------------------------
def test_upstox_holidays_keep_option_closures_and_special_sessions() -> None:
    rows = [
        {"date": "2026-12-25", "description": "Christmas", "holiday_type": "TRADING_HOLIDAY",
         "closed_exchanges": ["NSE", "NFO", "BSE", "BFO"], "open_exchanges": []},
        {"date": "2026-12-02", "description": "Gudi Padwa", "holiday_type": "SETTLEMENT_HOLIDAY",
         "closed_exchanges": ["CDS"], "open_exchanges": []},
        {"date": "2026-12-06", "description": "Muhurat", "holiday_type": "SPECIAL_TIMING",
         "closed_exchanges": [], "open_exchanges": [
             {"exchange": "NFO", "start_time": 1796547600000, "end_time": 1796551800000}]},
    ]  # fmt: skip
    holiday, session = sorted(
        parse_upstox_holidays(rows, date(2026, 11, 29)), key=lambda r: r.title
    )
    assert holiday.title == "Market holiday: Christmas" and holiday.event_time is None
    assert session.title == "Special session: Muhurat" and session.event_time is not None


# --- OPEC ----------------------------------------------------------------------------
def test_opec_release_names_the_next_meeting() -> None:
    page = (
        "<p>The seven participating countries decided to maintain production.</p>"
        "<p>The next meeting will be held on 29 November 2026.</p>"
        "<p>The next ONOMM will take place on Sunday, 30 May 2027.</p>"
    )
    assert parse_opec_release(page, "x") == [
        ("group", date(2026, 11, 29), "seven"),
        ("ministerial", date(2027, 5, 30), "seven"),
    ]


# --- config-backed sources -----------------------------------------------------------
def test_mospi_rolls_weekend_releases_and_names_the_reference_month() -> None:
    cfg = {
        "release_time": "16:00",
        "releases": [
            {"date": date(2026, 12, 12), "kind": "cpi"},  # a Saturday
            {"date": date(2027, 2, 28), "kind": "iip"},  # a Sunday
            {"date": date(2026, 11, 30), "kind": "gdp", "title": "India GDP, Q2 FY27"},
        ],
    }
    cpi, iip, gdp = MospiSource().fetch(ctx(cfg))
    assert cpi.event_date == date(2026, 12, 14) and cpi.title == "India CPI inflation (Nov 2026)"
    assert "next working day" in cpi.details
    assert iip.event_date == date(2027, 3, 1) and iip.title == "India IIP (Jan 2027)"
    assert gdp.event_time.astimezone(IST) == datetime(2026, 11, 30, 16, 0, tzinfo=IST)


def test_rbi_decision_is_the_last_day() -> None:
    (rec,) = RbiSource().fetch(
        ctx({"decision_time": "10:00", "meetings": [[date(2026, 12, 2), date(2026, 12, 4)]]})
    )
    assert rec.event_date == date(2026, 12, 4) and rec.span_start == date(2026, 12, 2)
    assert rec.event_time.astimezone(IST).time() == time(10, 0)


def test_unquoted_yaml_time_is_understood() -> None:
    assert as_time(600) == time(10, 0)  # YAML 1.1 reads a bare 10:00 as 600


def test_shipped_events_yaml_loads_into_every_config_source() -> None:
    from orca.config import get_events_config
    from orca.events import SOURCES

    config = get_events_config()
    for name in ("rbi", "mospi", "budget"):
        records = SOURCES[name].fetch(ctx(config.get(name) or {}))
        assert records, f"config/events.yaml has no {name} entries"


# --- pull / store ------------------------------------------------------------------------
class FakeSource(EventSource):
    category = ECONOMIC_DATA

    def __init__(self, name: str, cadence: str = "weekly", records=None, error=None):
        self.name, self.label, self.cadence = name, name.title(), cadence
        self.records, self.error, self.calls = list(records or []), error, 0

    def fetch(self, ctx: FetchContext) -> list[EventRecord]:
        self.calls += 1
        if self.error:
            raise SourceError(self.error)
        return list(self.records)


def rec(ext: str, day: date, title: str = "x", hour: int | None = None) -> EventRecord:
    when = datetime.combine(day, time(hour, 0), tzinfo=IST) if hour is not None else None
    return EventRecord(
        external_id=ext, title=title, category=ECONOMIC_DATA, region="IN",
        event_date=day, event_time=when,
    )  # fmt: skip


@pytest.fixture
def fresh_db(monkeypatch):
    from sqlalchemy import delete

    from orca.db import init_db, session_scope
    from orca.models.events import EventSourceStatus, MarketEvent

    init_db()
    with session_scope() as db:
        db.execute(delete(MarketEvent))
        db.execute(delete(EventSourceStatus))
    monkeypatch.setattr(svc, "get_events_config", lambda: {"sources": {"off": False}})
    yield


def install(monkeypatch, *sources: FakeSource) -> None:
    monkeypatch.setattr(svc, "SOURCES", {s.name: s for s in sources})


def stored(source: str) -> dict[str, object]:
    from sqlalchemy import select

    from orca.db import session_scope
    from orca.models.events import MarketEvent

    with session_scope() as db:
        rows = db.scalars(select(MarketEvent).where(MarketEvent.source == source))
        return {r.external_id: r.title for r in rows}


def status_of(statuses: list[dict], name: str) -> dict:
    return next(s for s in statuses if s["source"] == name)


def test_pull_upserts_and_drops_only_future_rows_that_vanished(fresh_db, monkeypatch) -> None:
    today = svc.today_ist()
    past, soon, later = today - timedelta(days=3), today + timedelta(days=2), today + timedelta(9)
    src = FakeSource("cb", records=[rec("a", past), rec("b", soon), rec("c", later)])
    install(monkeypatch, src)
    svc.refresh_events()
    assert set(stored("cb")) == {"a", "b", "c"}

    # The publisher moved "c" and retitled "b"; "a" is history and stays.
    src.records = [rec("b", soon, title="moved"), rec("d", later)]
    st = status_of(svc.refresh_events(force=True), "cb")
    assert stored("cb") == {"a": "x", "b": "moved", "d": "x"}
    assert st["ok"] is True and "1 new, 1 updated, 1 removed" in st["message"]


def test_empty_parse_and_errors_never_wipe_the_last_good_pull(fresh_db, monkeypatch) -> None:
    soon = svc.today_ist() + timedelta(days=2)
    src = FakeSource("cb", records=[rec("b", soon)])
    other = FakeSource("other", records=[rec("z", soon)])
    install(monkeypatch, src, other)
    svc.refresh_events()

    src.records = []  # a changed page layout parses nothing
    st = status_of(svc.refresh_events(force=True), "cb")
    assert st["ok"] is False and "parsed 0 events" in st["message"]
    assert set(stored("cb")) == {"b"}

    src.error = "www.example.org refused the request (HTTP 403)"
    statuses = svc.refresh_events(force=True)
    assert status_of(statuses, "cb")["message"].startswith("www.example.org refused")
    assert status_of(statuses, "other")["ok"] is True, "one failure must not stop the rest"
    assert status_of(statuses, "cb")["last_success_at"] is not None


def test_only_due_sources_are_pulled(fresh_db, monkeypatch) -> None:
    soon = svc.today_ist() + timedelta(days=2)
    weekly = FakeSource("weekly", records=[rec("w", soon)])
    config_src = FakeSource("cfg", cadence="config", records=[rec("c", soon)])
    disabled = FakeSource("off", records=[rec("o", soon)])
    install(monkeypatch, weekly, config_src, disabled)

    svc.refresh_events()
    svc.refresh_events()  # the next day's run, as far as a weekly source cares
    assert weekly.calls == 1, "a weekly source is not due a second time"
    assert config_src.calls == 2, "config sources sync on every run"
    assert disabled.calls == 0
    svc.refresh_events(force=True, only=["weekly"])
    assert weekly.calls == 2 and config_src.calls == 2

    with pytest.raises(KeyError):
        svc.refresh_events(only=["nope"])


def test_real_source_through_http_including_a_block(fresh_db, monkeypatch) -> None:
    from orca.events.central_banks import EcbSource
    from orca.events.releases import BlsSource

    d = svc.today_ist() + timedelta(days=20)
    page = (
        f"<dl><dt>{d:%d/%m/%Y}</dt><dd>Governing Council of the ECB: monetary policy meeting "
        "in Frankfurt (Day 2), followed by press conference</dd></dl>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if "bls.gov" in request.url.host:
            return httpx.Response(403, text="Access Denied")
        assert request.headers["user-agent"].startswith("orca-events/")
        return httpx.Response(200, text=page)

    install(monkeypatch, EcbSource(), BlsSource())
    statuses = svc.refresh_events(transport=httpx.MockTransport(handler))
    assert status_of(statuses, "ecb")["ok"] is True
    assert "refused the request (HTTP 403)" in status_of(statuses, "bls")["message"]
    assert stored("ecb") == {f"ecb-{d.isoformat()}": "ECB rate decision"}


# --- reaction ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("day", "hour", "expected"),
    [
        (date(2026, 12, 4), 10, "intraday"),  # RBI, Friday 10:00 IST
        (date(2026, 12, 4), 19, "next_open"),  # US jobs, Friday 19:00 IST
        (date(2026, 12, 10), 0, "next_open"),  # FOMC, 00:30 IST
        (date(2026, 11, 29), None, "next_open"),  # OPEC+, Sunday, time unknown
        (date(2026, 12, 18), None, None),  # BoJ, weekday, time unknown
    ],
)
def test_reaction(day, hour, expected) -> None:
    from orca.models.events import MarketEvent

    when = (
        datetime.combine(day, time(hour, 30), tzinfo=IST).astimezone(UTC)
        if hour is not None
        else None
    )
    assert svc.reaction(MarketEvent(event_date=day, event_time=when)) == expected


# --- API --------------------------------------------------------------------------------
@pytest.fixture
def client(fresh_db, monkeypatch):
    from orca.web.app import create_app

    soon = svc.today_ist() + timedelta(days=1)
    install(
        monkeypatch,
        FakeSource("cb", records=[rec("b", soon, "RBI decision", hour=10), rec("c", soon, "CPI")]),
        FakeSource("broken", error="nope"),
    )
    with TestClient(create_app()) as c:
        r = c.post("/api/session/login", json={"username": "Admin", "password": "passwordpassword"})
        c.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
        yield c


def test_events_api(client) -> None:
    assert client.get("/api/events").json() == []
    refreshed = {s["source"]: s for s in client.post("/api/events/refresh").json()}
    assert refreshed["cb"]["ok"] is True and refreshed["broken"]["ok"] is False

    events = client.get("/api/events", params={"days": 7}).json()
    assert [e["title"] for e in events] == ["CPI", "RBI decision"], "all-day first, then by time"
    timed = events[1]
    assert timed["source_label"] == "Cb"
    sent = datetime.fromisoformat(timed["event_time"].replace("Z", "+00:00"))
    assert sent.astimezone(IST).time() == time(10, 0)
    assert timed["reaction"] in ("intraday", "next_open")

    sources = {s["source"]: s for s in client.get("/api/events/sources").json()}
    assert sources["cb"]["upcoming"] == 2 and sources["broken"]["message"] == "nope"
    assert client.post("/api/events/refresh", params={"source": "nope"}).status_code == 404
    start = svc.today_ist()
    bad = {"start": start.isoformat(), "end": (start - timedelta(1)).isoformat()}
    assert client.get("/api/events", params=bad).status_code == 400


def test_events_api_needs_login() -> None:
    from orca.web.app import create_app

    with TestClient(create_app()) as anon:
        assert anon.get("/api/events").status_code == 401
        assert anon.post("/api/events/refresh").status_code == 401
