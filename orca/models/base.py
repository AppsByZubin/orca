"""Declarative base + shared column mixins."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import DateTime, Numeric, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


# Rupee amounts and option prices. Exact on Postgres; read back as float so
# the arithmetic in services stays plain Python floats.
Money = Numeric(14, 2, asdecimal=False)
Price = Numeric(12, 2, asdecimal=False)


def check_in(column: str, values, name: str):  # noqa: ANN001, ANN201
    """CHECK (column IN (...)) - portable stand-in for a native enum."""
    from sqlalchemy import CheckConstraint

    listed = ", ".join(f"'{v}'" for v in values)
    return CheckConstraint(f"{column} IN ({listed})", name=name)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=utcnow, onupdate=utcnow
    )
