"""Central bank meeting calendars: Fed, ECB and BoJ scraped, RBI from config."""

from __future__ import annotations

import re
from datetime import date, time

from orca.events.base import (
    CENTRAL_BANK,
    IST,
    LOOKBACK,
    EventRecord,
    EventSource,
    FetchContext,
    as_date,
    as_time,
    ist_date,
    local_moment,
    month_number,
    register,
    span_label,
    strip_tags,
)

# --- Federal Reserve ---------------------------------------------------------
FED_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
FED_DECISION = time(14, 0)  # statement at 2:00 pm ET on the last day; presser 2:30
_FED_YEAR = re.compile(r"<h4>\s*<a[^>]*>\s*(\d{4}) FOMC Meetings\s*</a>\s*</h4>", re.I)


def parse_fomc(page: str, today: date) -> list[EventRecord]:
    """One record per FOMC meeting on the calendar page.

    The page has a panel per year; each meeting row holds a month cell
    ("Apr/May") and a date cell ("30-1", "17-18*"). An asterisk marks a
    Summary of Economic Projections meeting; a row noting "Monetary Policy
    Strategy Meeting" has no rate decision. Every date after the next meeting
    is tentative until confirmed at the meeting before it.
    """
    heads = list(_FED_YEAR.finditer(page))
    meetings: list[tuple[date, date, bool, bool, str]] = []
    for i, head in enumerate(heads):
        year = int(head.group(1))
        end_at = heads[i + 1].start() if i + 1 < len(heads) else len(page)
        panel = page[head.end() : end_at]
        panel = panel.split("panel-footer", 1)[0]
        for row in panel.split("fomc-meeting__month")[1:]:
            month_m = re.search(r"<strong>([^<]+)</strong>", row)
            date_m = re.search(r"fomc-meeting__date[^>]*>([^<]*)<", row)
            if not month_m or not date_m:
                continue
            date_text = date_m.group(1).strip()
            if "notation" in date_text.lower():  # a vote by email, not a meeting
                continue
            days = [int(d) for d in re.findall(r"\d+", date_text)]
            months = [month_number(m) for m in month_m.group(1).split("/")]
            if not days:
                continue
            start = date(year, months[0], days[0])
            end_year = year + 1 if months[-1] < months[0] else year
            end = date(end_year, months[-1], days[-1])
            text = strip_tags(row)
            decision = not re.search(r"strategy meeting", text, re.I)
            note = "unscheduled" if "unscheduled" in date_text.lower() else ""
            meetings.append((start, end, "*" in date_text, decision, note))

    meetings.sort()
    out: list[EventRecord] = []
    confirmed_one = False
    for start, end, sep, decision, note in meetings:
        if end < today - LOOKBACK:
            continue
        moment = local_moment(end, FED_DECISION, "America/New_York")
        upcoming = end >= today
        tentative = upcoming and confirmed_one
        if upcoming:
            confirmed_one = True
        bits = [f"Meeting {span_label(start, end)}"]
        if decision:
            bits.append("statement 2:00 pm ET, press conference 2:30 pm ET")
        if sep:
            bits.append("with Summary of Economic Projections")
        if note:
            bits.append(note)
        if tentative:
            bits.append("date tentative until confirmed at the previous meeting")
        out.append(
            EventRecord(
                external_id=f"fomc-{start.isoformat()}",
                title="FOMC rate decision" if decision else "FOMC strategy meeting (no decision)",
                category=CENTRAL_BANK,
                region="US",
                event_date=ist_date(moment),
                event_time=moment if decision else None,
                span_start=start,
                span_end=end,
                impact="high" if decision else "medium",
                tentative=tentative,
                is_decision=decision,
                details="; ".join(bits),
                url=FED_URL,
                meta={"sep": sep},
            )
        )
    return out


@register
class FedSource(EventSource):
    name = "fed"
    label = "US Fed (FOMC)"
    category = CENTRAL_BANK
    cadence = "weekly"
    url = FED_URL

    def fetch(self, ctx: FetchContext) -> list[EventRecord]:
        return parse_fomc(ctx.get(self.source_url(ctx.config)).text, ctx.today)


# --- ECB ---------------------------------------------------------------------
ECB_URL = "https://www.ecb.europa.eu/press/calendars/mgcgc/html/index.en.html"
ECB_DECISION = time(14, 15)  # Frankfurt time; press conference at 14:45
_ECB_ITEM = re.compile(r"<dt>\s*(\d{2})/(\d{2})/(\d{4})\s*</dt>\s*<dd>(.*?)</dd>", re.S)


def parse_ecb(page: str, today: date) -> list[EventRecord]:
    """Monetary policy decisions from the Governing Council schedule.

    The page interleaves policy and non-policy meetings. A decision is the
    "monetary policy meeting ... followed by press conference" entry; the
    "(Day 1)" entry just before it starts the meeting.
    """
    out: list[EventRecord] = []
    day_one: date | None = None
    for m in _ECB_ITEM.finditer(page):
        d = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        text = strip_tags(m.group(4))
        lower = text.lower()
        if "monetary policy meeting" not in lower or "non-monetary" in lower:
            continue
        if "press conference" not in lower:
            day_one = d
            continue
        start = day_one if day_one and 0 <= (d - day_one).days <= 3 else d
        day_one = None
        if d < today - LOOKBACK:
            continue
        place = re.search(r"meeting in ([^,(]+)", text)
        moment = local_moment(d, ECB_DECISION, "Europe/Berlin")
        details = f"Meeting {span_label(start, d)}"
        if place:
            details += f" in {place.group(1).strip()}"
        details += "; decision 14:15 CET, press conference 14:45 CET"
        out.append(
            EventRecord(
                external_id=f"ecb-{d.isoformat()}",
                title="ECB rate decision",
                category=CENTRAL_BANK,
                region="EU",
                event_date=ist_date(moment),
                event_time=moment,
                span_start=start,
                span_end=d,
                impact="high",
                is_decision=True,
                details=details,
                url=ECB_URL,
            )
        )
    return out


@register
class EcbSource(EventSource):
    name = "ecb"
    label = "ECB"
    category = CENTRAL_BANK
    cadence = "weekly"
    url = ECB_URL

    def fetch(self, ctx: FetchContext) -> list[EventRecord]:
        return parse_ecb(ctx.get(self.source_url(ctx.config)).text, ctx.today)


# --- Bank of Japan -----------------------------------------------------------
BOJ_URL = "https://www.boj.or.jp/en/mopo/mpmsche_minu/index.htm"
_BOJ_TABLE = re.compile(
    r"<caption[^>]*>\s*Table\s*:\s*(\d{4})\s*</caption>(.*?)</table>", re.S | re.I
)
_BOJ_DAY = re.compile(r"(?:([A-Z][a-z]{2,4})\.?\s+)?(\d{1,2})\s*\(")


def parse_boj(page: str, today: date) -> list[EventRecord]:
    """Monetary Policy Meetings from the BoJ schedule: one table per year,
    first cell like "Apr. 30 (Thurs.), May 1 (Fri.)". The statement time is
    not announced in advance, so these are all-day events on the last day."""
    out: list[EventRecord] = []
    for table in _BOJ_TABLE.finditer(page):
        year = int(table.group(1))
        body = table.group(2).split("<tbody>", 1)[-1]
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", body, re.S):
            cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
            if not cells:
                continue
            text = re.sub(r"\[PDF[^\]]*\]", "", strip_tags(cells[0]))
            days: list[date] = []
            month = None
            for m in _BOJ_DAY.finditer(text):
                if m.group(1):
                    month = month_number(m.group(1))
                if month is None:
                    break
                y = year + 1 if days and month < days[0].month else year
                days.append(date(y, month, int(m.group(2))))
            if not days:
                continue
            start, end = days[0], days[-1]
            if end < today - LOOKBACK:
                continue
            outlook = len(cells) > 1 and strip_tags(cells[1]) not in ("", "-")
            details = (
                f"Meeting {span_label(start, end)}; statement time is not announced "
                "in advance, so treat the whole day as the event"
            )
            if outlook:
                details += "; with Outlook Report"
            out.append(
                EventRecord(
                    external_id=f"boj-{start.isoformat()}",
                    title="BoJ policy decision",
                    category=CENTRAL_BANK,
                    region="JP",
                    event_date=end,
                    span_start=start,
                    span_end=end,
                    impact="high",
                    is_decision=True,
                    details=details,
                    url=BOJ_URL,
                    meta={"outlook_report": outlook},
                )
            )
    return out


@register
class BojSource(EventSource):
    name = "boj"
    label = "Bank of Japan"
    category = CENTRAL_BANK
    cadence = "weekly"
    url = BOJ_URL

    def fetch(self, ctx: FetchContext) -> list[EventRecord]:
        return parse_boj(ctx.get(self.source_url(ctx.config)).text, ctx.today)


# --- RBI (hand-maintained) -------------------------------------------------------
RBI_URL = "https://www.rbi.org.in/Scripts/Annualpolicy.aspx"


@register
class RbiSource(EventSource):
    """RBI publishes one MPC schedule per financial year (around March) as a
    press release, so it lives in config/events.yaml. The vote is on the last
    day and the Governor announces it that morning."""

    name = "rbi"
    label = "RBI MPC"
    category = CENTRAL_BANK
    cadence = "config"
    url = RBI_URL
    allow_empty = True

    def fetch(self, ctx: FetchContext) -> list[EventRecord]:
        cfg = ctx.config
        at = as_time(cfg.get("decision_time"), time(10, 0))
        out: list[EventRecord] = []
        for meeting in cfg.get("meetings") or []:
            start, end = as_date(meeting[0]), as_date(meeting[-1])
            moment = local_moment(end, at, IST)
            out.append(
                EventRecord(
                    external_id=f"rbi-{start.isoformat()}",
                    title="RBI MPC policy decision",
                    category=CENTRAL_BANK,
                    region="IN",
                    event_date=end,
                    event_time=moment,
                    span_start=start,
                    span_end=end,
                    impact="high",
                    is_decision=True,
                    details=f"MPC meets {span_label(start, end)}; Governor's statement "
                    f"{at:%H:%M} IST on the last day",
                    url=cfg.get("url") or self.url,
                )
            )
        return out
