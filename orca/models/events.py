"""Market events (central banks, data releases, OPEC+, holidays) and the
per-source bookkeeping of the daily job that pulls them."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from orca.models.base import Base, TimestampMixin


class MarketEvent(Base, TimestampMixin):
    """One scheduled event. Upserted by (source, external_id) on every pull."""

    __tablename__ = "market_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(32), index=True)  # fed | ecb | bls | ...
    external_id: Mapped[str] = mapped_column(String(128))  # stable within a source
    category: Mapped[str] = mapped_column(String(24), index=True)  # see orca.events.base
    region: Mapped[str] = mapped_column(String(8), index=True)  # IN | US | EU | JP | ...
    title: Mapped[str] = mapped_column(String(200))
    # The IST calendar date the Indian market reacts on: a 2 pm ET FOMC
    # decision on Dec 9 is a Dec 10 event here.
    event_date: Mapped[date] = mapped_column(Date, index=True)
    # Exact moment, when published. None = time not announced / all day.
    event_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Multi-day meetings, as dated by the publisher (FOMC "Dec 8-9").
    span_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    span_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    impact: Mapped[str] = mapped_column(String(8), default="medium")  # high | medium | low
    tentative: Mapped[bool] = mapped_column(Boolean, default=False)
    is_decision: Mapped[bool | None] = mapped_column(Boolean, nullable=True)  # central banks
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    meta: Mapped[dict] = mapped_column(JSON, default=dict)

    __table_args__ = (Index("ix_event_source_ext", "source", "external_id", unique=True),)


class EventSourceStatus(Base):
    """Last outcome of each source, so the job knows what is due and the UI
    can show which feeds are stale or failing."""

    __tablename__ = "event_source_status"

    source: Mapped[str] = mapped_column(String(32), primary_key=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    fetched: Mapped[int] = mapped_column(Integer, default=0)  # records in the last good pull
