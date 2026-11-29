"""Economic data releases: US (BLS iCal), India (MoSPI calendar, from config),
and the ForexFactory weekly feed as a cross-check."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from orca.events.base import (
    ECONOMIC_DATA,
    IST,
    LOOKBACK,
    EventRecord,
    EventSource,
    FetchContext,
    SourceError,
    as_date,
    as_time,
    clock,
    ist_date,
    local_moment,
    next_weekday,
    register,
)

# --- BLS ---------------------------------------------------------------------
BLS_URL = "https://www.bls.gov/schedule/news_release/bls.ics"
EASTERN = ZoneInfo("America/New_York")

# SUMMARY prefix -> (title, impact). Anything else in the feed is skipped.
# Overridable per release in config/events.yaml (bls.releases).
BLS_RELEASES: dict[str, dict] = {
    "Employment Situation": {"title": "US jobs report", "impact": "high"},
    "Consumer Price Index": {"title": "US CPI", "impact": "high"},
    "Producer Price Index": {"title": "US PPI", "impact": "medium"},
    "Job Openings and Labor Turnover Survey": {"title": "US JOLTS", "impact": "medium"},
    "Employment Cost Index": {"title": "US employment cost index", "impact": "medium"},
}


def parse_ics(text: str) -> list[dict[str, tuple[dict[str, str], str]]]:
    """Minimal RFC 5545 reader: VEVENT properties as {NAME: (params, value)}.

    Enough for a release calendar (unfolded lines, TZID/VALUE params, escaped
    text) without a dependency for it.
    """
    unfolded = re.sub(r"\r?\n[ \t]", "", text)
    events: list[dict] = []
    current: dict | None = None
    for line in unfolded.splitlines():
        if line == "BEGIN:VEVENT":
            current = {}
        elif line == "END:VEVENT":
            if current is not None:
                events.append(current)
            current = None
        elif current is not None and ":" in line:
            head, value = line.split(":", 1)
            name, *params = head.split(";")
            current[name.upper()] = (
                dict(p.split("=", 1) for p in params if "=" in p),
                value,
            )
    return events


def ics_text(value: str) -> str:
    return (
        value.replace("\\n", " ").replace("\\N", " ").replace("\\,", ",").replace("\\;", ";")
    ).replace("\\\\", "\\")


def ics_moment(params: dict[str, str], value: str) -> datetime | date:
    value = value.strip()
    if params.get("VALUE") == "DATE" or len(value) == 8:
        return datetime.strptime(value[:8], "%Y%m%d").date()
    if value.endswith("Z"):
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    naive = datetime.strptime(value[:15], "%Y%m%dT%H%M%S")
    tzid = params.get("TZID", "").strip('"')
    try:
        zone = ZoneInfo(tzid) if tzid else EASTERN
    except (ZoneInfoNotFoundError, ValueError):
        zone = EASTERN  # "US-Eastern" and friends: BLS publishes in ET
    return naive.replace(tzinfo=zone)


def parse_bls(text: str, today: date, releases: dict[str, dict] | None = None) -> list[EventRecord]:
    releases = releases or BLS_RELEASES
    if "BEGIN:VCALENDAR" not in text:
        raise SourceError("BLS did not return an iCal feed")
    out: list[EventRecord] = []
    for ev in parse_ics(text):
        summary = ics_text(ev.get("SUMMARY", ({}, ""))[1]).strip()
        rule = next(
            (r for prefix, r in releases.items() if summary.lower().startswith(prefix.lower())),
            None,
        )
        if rule is None or "DTSTART" not in ev:
            continue
        start = ics_moment(*ev["DTSTART"])
        if isinstance(start, datetime):
            moment: datetime | None = start
            day = ist_date(start)
        else:
            moment, day = None, start
        if day < today - LOOKBACK:
            continue
        period = re.search(r"\bfor (.+)$", summary)
        title = rule["title"] + (f" ({period.group(1)})" if period else "")
        uid = ev.get("UID", ({}, ""))[1] or f"{summary}-{day.isoformat()}"
        details = summary
        if moment is not None:
            details += f"; {clock(moment.astimezone(EASTERN))} ET"
        out.append(
            EventRecord(
                external_id=f"bls-{uid}"[:128],
                title=title,
                category=ECONOMIC_DATA,
                region="US",
                event_date=day,
                event_time=moment,
                impact=rule.get("impact", "medium"),
                details=details,
                url="https://www.bls.gov/schedule/",
            )
        )
    return out


@register
class BlsSource(EventSource):
    name = "bls"
    label = "BLS (US data)"
    category = ECONOMIC_DATA
    cadence = "weekly"
    url = BLS_URL

    def fetch(self, ctx: FetchContext) -> list[EventRecord]:
        resp = ctx.get(self.source_url(ctx.config), headers={"Accept": "text/calendar"})
        return parse_bls(resp.text, ctx.today, ctx.config.get("releases"))


# --- ForexFactory --------------------------------------------------------------
FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FF_REGION = {"USD": "US", "EUR": "EU", "JPY": "JP", "CNY": "CN", "INR": "IN", "GBP": "UK"}
FF_IMPACT = {"High": "high", "Medium": "medium", "Low": "low"}
# When several rows share a moment, the first match here names the event.
FF_HEADLINE = ("non-farm", "cpi", "gdp", "rate", "unemployment")


def _headline_rank(row: dict) -> int:
    title = row.get("title", "").lower()
    return next((n for n, key in enumerate(FF_HEADLINE) if key in title), len(FF_HEADLINE))


def parse_forexfactory(
    rows: list[dict], today: date, impacts: list[str], currencies: list[str]
) -> list[EventRecord]:
    """This week's calendar, filtered, with same-moment items merged: the US
    jobs report is three FF rows (payrolls, earnings, unemployment) at 8:30."""
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in rows:
        if row.get("impact") not in impacts or row.get("country") not in currencies:
            continue
        groups[(row["country"], row["date"])].append(row)

    out: list[EventRecord] = []
    for (currency, stamp), items in sorted(groups.items(), key=lambda kv: kv[0][1]):
        moment = datetime.fromisoformat(stamp)
        day = ist_date(moment)
        if day < today - LOOKBACK:
            continue
        region = FF_REGION.get(currency, currency[:2])
        items.sort(key=_headline_rank)
        titles = [i["title"] for i in items]
        title = f"{region}: {titles[0]}" + (
            f" (+{len(titles) - 1} more)" if len(titles) > 1 else ""
        )
        lines = []
        for i in items:
            line = i["title"]
            extra = [f"{k} {i[k]}" for k in ("forecast", "previous") if i.get(k)]
            if extra:
                line += f" ({', '.join(extra)})"
            lines.append(line)
        impact = max(
            (FF_IMPACT.get(i["impact"], "low") for i in items),
            key=["low", "medium", "high"].index,
        )
        out.append(
            EventRecord(
                external_id=f"ff-{currency}-{moment.astimezone(UTC):%Y%m%dT%H%M}",
                title=title[:200],
                category=ECONOMIC_DATA,
                region=region,
                event_date=day,
                event_time=moment,
                impact=impact,
                details="; ".join(lines),
                url="https://www.forexfactory.com/calendar",
                meta={"currency": currency, "items": items},
            )
        )
    return out


@register
class ForexFactorySource(EventSource):
    """Cross-check only: catches what the official sources miss. Current week
    only, no actual values."""

    name = "forexfactory"
    label = "ForexFactory"
    category = ECONOMIC_DATA
    cadence = "daily"
    url = FF_URL

    def fetch(self, ctx: FetchContext) -> list[EventRecord]:
        try:
            rows = ctx.get(self.source_url(ctx.config)).json()
        except ValueError as exc:
            raise SourceError("ForexFactory feed was not JSON") from exc
        if not isinstance(rows, list):
            raise SourceError("ForexFactory feed had an unexpected shape")
        return parse_forexfactory(
            rows,
            ctx.today,
            impacts=list(ctx.config.get("impact") or ["High"]),
            currencies=list(ctx.config.get("currencies") or ["USD", "EUR", "JPY", "CNY", "INR"]),
        )


# --- MoSPI (hand-maintained) ---------------------------------------------------
MOSPI_URL = "https://www.mospi.gov.in/"
_MOSPI_KIND = {
    "cpi": ("India CPI inflation", "high"),
    "iip": ("India IIP", "medium"),
    "gdp": ("India GDP", "high"),
}


def _previous_month(d: date) -> date:
    return date(d.year - 1, 12, 1) if d.month == 1 else date(d.year, d.month - 1, 1)


@register
class MospiSource(EventSource):
    """MoSPI's Advance Release Calendar is a PDF whose filename changes on each
    update, so its CPI / IIP / GDP dates live in config/events.yaml. A release
    due on a weekend comes out on the next working day."""

    name = "mospi"
    label = "MoSPI (India data)"
    category = ECONOMIC_DATA
    cadence = "config"
    url = MOSPI_URL
    allow_empty = True

    def fetch(self, ctx: FetchContext) -> list[EventRecord]:
        cfg = ctx.config
        at = as_time(cfg.get("release_time"), time(16, 0))
        out: list[EventRecord] = []
        for item in cfg.get("releases") or []:
            scheduled = as_date(item["date"])
            kind = str(item.get("kind", "")).lower()
            default_title, impact = _MOSPI_KIND.get(kind, ("India data release", "medium"))
            if item.get("title"):
                title = item["title"]
            elif kind in ("cpi", "iip"):
                # CPI on the 12th and IIP on the 28th both cover the month before.
                title = f"{default_title} ({_previous_month(scheduled):%b %Y})"
            else:
                title = default_title
            day = next_weekday(scheduled)
            details = f"{clock(at)} IST"
            if day != scheduled:
                details += f"; scheduled {scheduled:%a %d %b}, released on the next working day"
            out.append(
                EventRecord(
                    external_id=f"mospi-{kind or 'other'}-{scheduled.isoformat()}",
                    title=title,
                    category=ECONOMIC_DATA,
                    region="IN",
                    event_date=day,
                    event_time=local_moment(day, at, IST),
                    impact=str(item.get("impact") or impact),
                    details=details,
                    url=cfg.get("url") or self.url,
                )
            )
        return out
