"""Indian market structure (exchange holidays, special sessions, the Union
Budget) and OPEC+ meetings."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time
from urllib.parse import urljoin

from orca.events.base import (
    FISCAL,
    IST,
    LOOKBACK,
    MARKET,
    OIL,
    EventRecord,
    EventSource,
    FetchContext,
    SourceError,
    as_date,
    as_time,
    local_moment,
    month_number,
    register,
    strip_tags,
)

# --- exchange holidays (Upstox) ----------------------------------------------
UPSTOX_HOLIDAYS_URL = "https://api.upstox.com/v2/market/holidays"
OPTION_SEGMENTS = ("NFO", "BFO")  # where NIFTY and SENSEX options trade


def _ms(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def parse_upstox_holidays(rows: list[dict], today: date) -> list[EventRecord]:
    """Trading holidays that close the option segments, and special sessions
    (Muhurat trading, a weekend Budget-day session) where they open.
    Settlement-only holidays don't change trading, so they are skipped."""
    out: list[EventRecord] = []
    for row in rows:
        day = as_date(row["date"])
        if day < today - LOOKBACK:
            continue
        kind = row.get("holiday_type", "")
        closed = row.get("closed_exchanges") or []
        sessions = {o["exchange"]: o for o in row.get("open_exchanges") or [] if "exchange" in o}
        name = row.get("description") or "Holiday"
        if kind == "TRADING_HOLIDAY" and any(seg in closed for seg in OPTION_SEGMENTS):
            out.append(
                EventRecord(
                    external_id=f"holiday-{day.isoformat()}",
                    title=f"Market holiday: {name}",
                    category=MARKET,
                    region="IN",
                    event_date=day,
                    impact="medium",
                    details=f"Closed: {', '.join(closed)}",
                    url="https://www.nseindia.com/resources/exchange-communication-holidays",
                    meta={"closed": closed},
                )
            )
        elif kind == "SPECIAL_TIMING" and any(seg in sessions for seg in OPTION_SEGMENTS):
            seg = sessions.get("NFO") or sessions.get("BFO")
            start, end = _ms(seg["start_time"]), _ms(seg["end_time"])
            out.append(
                EventRecord(
                    external_id=f"session-{day.isoformat()}",
                    title=f"Special session: {name}",
                    category=MARKET,
                    region="IN",
                    event_date=day,
                    event_time=start,
                    impact="medium",
                    details=f"F&O open {start.astimezone(IST):%H:%M}-"
                    f"{end.astimezone(IST):%H:%M} IST",
                    url="https://www.nseindia.com/resources/exchange-communication-holidays",
                    meta={"sessions": list(sessions.values())},
                )
            )
    return out


@register
class UpstoxHolidaySource(EventSource):
    """Upstox's holiday endpoint, because NSE's own one blocks cloud IPs."""

    name = "upstox_holidays"
    label = "Exchange holidays"
    category = MARKET
    cadence = "weekly"
    url = UPSTOX_HOLIDAYS_URL
    allow_empty = True  # late in a year with no holidays left is legitimate

    def fetch(self, ctx: FetchContext) -> list[EventRecord]:
        url = self.source_url(ctx.config)
        headers = {"Accept": "application/json"}
        try:
            resp = ctx.get(url, headers=headers)
        except SourceError:
            # The endpoint answers without auth today; if that changes, use
            # the day's Upstox token from the Tokens page.
            from orca.services.broker_tokens import current_token

            token = current_token("upstox")
            if not token:
                raise
            resp = ctx.get(url, headers={**headers, "Authorization": f"Bearer {token}"})
        try:
            body = resp.json()
        except ValueError as exc:
            raise SourceError("Upstox holidays response was not JSON") from exc
        if not isinstance(body, dict) or body.get("status") != "success":
            raise SourceError(f"Upstox holidays: {str(body)[:200]}")
        return parse_upstox_holidays(body.get("data") or [], ctx.today)


# --- Union Budget (hand-maintained) ------------------------------------------------
@register
class BudgetSource(EventSource):
    name = "budget"
    label = "Union Budget"
    category = FISCAL
    cadence = "config"
    url = "https://www.indiabudget.gov.in/"
    allow_empty = True

    def fetch(self, ctx: FetchContext) -> list[EventRecord]:
        out: list[EventRecord] = []
        for item in ctx.config.get("dates") or []:
            day = as_date(item["date"])
            at = as_time(item.get("time"), time(11, 0))
            out.append(
                EventRecord(
                    external_id=f"budget-{day.isoformat()}",
                    title=item.get("title")
                    or f"Union Budget {day.year}-{(day.year + 1) % 100:02d}",
                    category=FISCAL,
                    region="IN",
                    event_date=day,
                    event_time=local_moment(day, at, IST),
                    impact="high",
                    tentative=bool(item.get("tentative", False)),
                    details=item.get("details") or f"Budget speech {at:%H:%M} IST",
                    url=ctx.config.get("url") or self.url,
                )
            )
        return out


# --- OPEC+ -----------------------------------------------------------------------
OPEC_LISTING_URL = "https://www.opec.org/press-releases.html"
_OPEC_LINK = re.compile(r'href="([^"]*pr-detail/[^"]+\.html)"')
_OPEC_SLUG_DATE = re.compile(r"(\d{1,2})-([a-z]+)-(\d{4})\.html$", re.I)
# "29 November 2026", "Sunday, 30 November 2025", "December 5th, 2024"
_DATE = (
    r"(?:\w+day,?\s+)?"
    r"(\d{1,2}(?:st|nd|rd|th)?\s+[A-Z][a-z]+,?\s+\d{4}"
    r"|[A-Z][a-z]+\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4})"
)
_OPEC_NEXT = re.compile(
    r"next\s+(?P<what>[^.]{0,80}?)\s*will\s+(?:be\s+held|take\s+place|convene)\s+on\s+" + _DATE,
    re.I,
)


def _parse_long_date(text: str) -> date:
    words = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", text.replace(",", " ")).split()
    if words[0].isdigit():
        day, month, year = words[0], words[1], words[2]
    else:
        month, day, year = words[0], words[1], words[2]
    return date(int(year), month_number(month), int(day))


def _release_date(url: str) -> date | None:
    m = _OPEC_SLUG_DATE.search(url)
    if not m:
        return None
    try:
        return date(int(m.group(3)), month_number(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def parse_opec_release(page: str, url: str) -> list[tuple[str, date, str]]:
    """[(kind, meeting date, group name)] for each "next meeting will be held
    on ..." in a press release. kind is "ministerial" for the full OPEC and
    non-OPEC Ministerial Meeting, otherwise "group" (the monthly meeting of
    the countries carrying the voluntary cuts)."""
    text = strip_tags(page)
    group = re.search(r"\bthe (\w+) (?:participating|OPEC\+) countries\b", text, re.I)
    found: list[tuple[str, date, str]] = []
    for m in _OPEC_NEXT.finditer(text):
        try:
            when = _parse_long_date(m.group(2))
        except (ValueError, IndexError):
            continue
        what = m.group("what").lower()
        kind = "ministerial" if ("ministerial" in what or "onomm" in what) else "group"
        found.append((kind, when, group.group(1).lower() if group else ""))
    return found


@register
class OpecSource(EventSource):
    """OPEC has no calendar page: each press release names the next meeting.
    The press-release listing is read first; opec.org often refuses servers,
    so the release URLs in config/events.yaml are the fallback. Full
    ministerials (twice a year) are listed there too."""

    name = "opec"
    label = "OPEC+"
    category = OIL
    cadence = "daily"
    url = OPEC_LISTING_URL

    def fetch(self, ctx: FetchContext) -> list[EventRecord]:
        cfg = ctx.config
        urls: list[str] = []
        listing = cfg.get("listing_url") or self.url
        try:
            page = ctx.get(listing).text
            urls = [urljoin(listing, u) for u in dict.fromkeys(_OPEC_LINK.findall(page))][:4]
        except SourceError as exc:
            ctx.notes.append(f"listing unavailable ({exc}); used configured release URLs")
        if not urls:
            urls = list(cfg.get("release_urls") or [])

        releases: list[tuple[date, str, list[tuple[str, date, str]]]] = []
        errors: list[str] = []
        for url in urls:
            try:
                found = parse_opec_release(ctx.get(url).text, url)
            except SourceError as exc:
                errors.append(str(exc))
                continue
            releases.append((_release_date(url) or date.min, url, found))
        if urls and not releases:
            raise SourceError("; ".join(errors) or "no OPEC press release could be read")

        # The newest release that names a meeting of each kind wins: an older
        # one may still name a date that has since been moved.
        releases.sort(key=lambda r: r[0], reverse=True)
        out: list[EventRecord] = []
        seen: set[str] = set()
        for released, url, found in releases:
            for kind, when, group in found:
                if kind in seen or when < ctx.today - LOOKBACK:
                    continue
                seen.add(kind)
                if kind == "ministerial":
                    title, impact = "OPEC+ full ministerial meeting", "high"
                else:
                    title = "OPEC+ monthly meeting" + (f" ({group}-country group)" if group else "")
                    impact = "medium"
                note = (
                    f"Named in the {released:%d %b %Y} press release"
                    if released != date.min
                    else ""
                )
                out.append(
                    EventRecord(
                        external_id=f"opec-{kind}-{when.isoformat()}",
                        title=title,
                        category=OIL,
                        region="GLOBAL",
                        event_date=when,
                        impact=impact,
                        details="; ".join(
                            x for x in (note, "dates can move; re-checked daily") if x
                        ),
                        url=url,
                        meta={"kind": kind},
                    )
                )

        for item in cfg.get("ministerials") or []:
            when = as_date(item["date"])
            if f"ministerial-{when}" in {f"{r.meta.get('kind')}-{r.event_date}" for r in out}:
                continue
            out.append(
                EventRecord(
                    external_id=f"opec-ministerial-{when.isoformat()}",
                    title=item.get("title") or "OPEC+ full ministerial meeting",
                    category=OIL,
                    region="GLOBAL",
                    event_date=when,
                    impact="high",
                    details=item.get("details") or "Full OPEC and non-OPEC Ministerial Meeting",
                    url=item.get("url") or "https://www.opec.org",
                    meta={"kind": "ministerial"},
                )
            )
        if not out and not urls:
            raise SourceError(
                "no press release to read: the listing was unavailable and "
                "opec.release_urls in config/events.yaml is empty"
            )
        return out
