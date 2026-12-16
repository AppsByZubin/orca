"""Operational state: kill switches / order blocks, and scheduler run history."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from orca.domain import ControlScope
from orca.models.base import Base, check_in, utcnow

GLOBAL_KEY = "*"


class RuntimeControl(Base):
    """A switch that survives restarts. scope/scope_key say what it covers:
    ("global", "*"), ("underlying", "NIFTY"), ("strategy", "short_strangle_16d"),
    ("account", "<accounts.id>").

    block_new_orders stops new entries; kill_enabled additionally means "flatten"
    (entries are blocked for either flag)."""

    __tablename__ = "runtime_controls"

    scope: Mapped[str] = mapped_column(String(16), primary_key=True)
    scope_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    kill_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    block_new_orders: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        check_in("scope", [s.value for s in ControlScope], "ck_runtime_controls_scope"),
    )


class JobRun(Base):
    """One execution of a scheduler job that did work (idle ticks are not kept)."""

    __tablename__ = "job_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[str] = mapped_column(String(32))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (Index("ix_job_runs_job_started", "job_id", "started_at"),)
