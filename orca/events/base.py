"""What an event source is, and the record each one produces.

A source fetches (or reads from config/events.yaml) one publisher's schedule
and returns `EventRecord`s. It does no database work: the service in
orca/services/events.py decides when a source is due, stores what it returns,
and records the outcome.
"""

from __future__ import annotations

import calendar
import html as _html
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import ClassVar
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

IST = ZoneInfo("Asia/Kolkata")

# Honest and generic: no browser impersonation. A site that refuses this is
# reported as refusing it, not worked around.
USER_AGENT = "orca-events/0.1 (market event calendar)"

# --- categories -----------------------------------------------------------
CENTRAL_BANK = "central_bank"
ECONOMIC_DATA = "economic_data"
OIL = "oil"
MARKET = "market"  # exchange holidays, special sessions
FISCAL = "fiscal"

# How often each cadence re-fetches. "config" sources only read
# config/events.yaml, so they cost nothing and sync on every run.
CADENCE: dict[str, timedelta] = {
    "daily": timedelta(days=1),
    "weekly": timedelta(days=7),
    "monthly": timedelta(days=30),
    "config": timedelta(0),
}

# Network sources keep a month of history; older rows already in the
# database are kept, just not re-fetched.
LOOKBACK = timedelta(days=31)


class SourceError(Exception):
    """A source could not produce its schedule. The message is shown in the UI."""


@dataclass
class EventRecord:
    external_id: str
    title: str
    category: str
    region: str
    event_date: date  # IST date the market reacts on
    event_time: datetime | None = None  # timezone-aware; None = time not published
    span_start: date | None = None
    span_end: date | None = None
    impact: str = "medium"  # high | medium | low
    tentative: bool = False
    is_decision: bool | None = None
    details: str | None = None
    url: str | None = None
    meta: dict = field(default_factory=dict)


@dataclass
class FetchContext:
    http: httpx.Client
    config: dict  # this source's block of config/events.yaml
    today: date  # in IST
    notes: list[str] = field(default_factory=list)  # shown alongside a successful pull

    def get(self, url: str, **kwargs) -> httpx.Response:
        host = urlsplit(url).netloc or url
        try:
            resp = self.http.get(url, **kwargs)
        except httpx.HTTPError as exc:
            raise SourceError(f"could not reach {host}: {exc}") from exc
        if resp.status_code in (401, 403):
            raise SourceError(
                f"{host} refused the request (HTTP {resp.status_code}); it blocks "
                "automated clients from this network"
            )
        if resp.status_code >= 400:
            raise SourceError(f"{host} answered HTTP {resp.status_code}")
        return resp


class EventSource:
    name: ClassVar[str]
    label: ClassVar[str]
    category: ClassVar[str]
    cadence: ClassVar[str]  # a key of CADENCE
    url: ClassVar[str | None] = None
    # A config-only source may legitimately have nothing in it. A scraper that
    # parses nothing has almost certainly met a changed page layout, and must
    # not be allowed to wipe the schedule it fetched last time.
    allow_empty: ClassVar[bool] = False

    def fetch(self, ctx: FetchContext) -> list[EventRecord]:
        raise NotImplementedError

    def source_url(self, ctx_config: dict | None = None) -> str | None:
        return (ctx_config or {}).get("url") or self.url


SOURCES: dict[str, EventSource] = {}


def register(cls: type[EventSource]) -> type[EventSource]:
    SOURCES[cls.name] = cls()
    return cls


# --- parsing helpers --------------------------------------------------------
_MONTHS = {name[:3].lower(): i for i, name in enumerate(calendar.month_name) if name}


def month_number(text: str) -> int:
    """'Sept.' / 'June' / 'dec' -> 9 / 6 / 12."""
    key = text.strip().rstrip(".")[:3].lower()
    if key not in _MONTHS:
        raise ValueError(f"not a month: {text!r}")
    return _MONTHS[key]


def strip_tags(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", _html.unescape(text)).strip()


def as_date(value: object) -> date:
    """YAML gives dates as date objects; tolerate ISO strings too."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip())


def as_time(value: object, default: time | None = None) -> time | None:
    if value is None or value == "":
        return default
    if isinstance(value, time):
        return value
    if isinstance(value, int):  # YAML 1.1 reads an unquoted 10:00 as 600 (sexagesimal)
        return time(value // 60, value % 60)
    return time.fromisoformat(str(value).strip())


def local_moment(d: date, t: time, tz: str | ZoneInfo) -> datetime:
    zone = tz if isinstance(tz, ZoneInfo) else ZoneInfo(tz)
    return datetime.combine(d, t, tzinfo=zone)


def ist_date(moment: datetime) -> date:
    return moment.astimezone(IST).date()


def span_label(start: date | None, end: date | None) -> str:
    """'Dec 8-9', 'Apr 30-May 1', 'Dec 4'."""
    if start is None or end is None or start == end:
        d = end or start
        return f"{d:%b} {d.day}" if d else ""
    if start.month == end.month:
        return f"{start:%b} {start.day}-{end.day}"
    return f"{start:%b} {start.day}-{end:%b} {end.day}"


def clock(t: time | datetime) -> str:
    """'4:00 PM', portable (no %-I)."""
    return f"{t:%I:%M %p}".lstrip("0")


def next_weekday(d: date) -> date:
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d
