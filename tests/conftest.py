"""Shared fixtures: in-memory DB, mock feed, paper gateway."""

from __future__ import annotations

import os
from datetime import date, timedelta

import pytest

os.environ.setdefault("ORCA_DATABASE_URL", "sqlite://")  # in-memory
os.environ.setdefault("ORCA_FEED_PROVIDER", "mock")
os.environ.setdefault("ORCA_EXECUTION_GATEWAY", "paper")
os.environ.setdefault("ORCA_SCHEDULER_ENABLED", "false")
os.environ.setdefault("ORCA_MAX_OPEN_TRADES", "10")


@pytest.fixture(scope="session", autouse=True)
def _settings_env():
    from orca.config import get_strategy_config, reload_config

    reload_config()
    # The scanner picks the nearest expiry within [min_dte, max_dte]. With the
    # shipped min_dte=0, a run that happens to fall on an expiry day scans a
    # 0-DTE chain, whose near-zero time value leaves every candidate below
    # min_credit_per_lot - so the scan returns [] and the suite fails for a
    # reason that has nothing to do with the code. Pin it clear of expiry day.
    get_strategy_config().defaults["min_dte"] = 1
    yield


@pytest.fixture(autouse=True)
def _no_kite_download(monkeypatch, tmp_path):
    """Keep the suite off the network and out of data/: Kite's instrument dump
    is "unavailable" and the JSON store lives in a temp dir, unless a test
    installs its own (see tests/test_kite_instruments.py)."""
    from orca import symbols

    def offline(exchange: str) -> str:
        raise symbols.httpx.ConnectError(f"tests do not download kite {exchange}")

    monkeypatch.setattr(symbols.instruments, "_fetch", offline)
    monkeypatch.setattr(symbols.instruments, "_cache_path", tmp_path / "kite_instruments.json")
    symbols.instruments.clear()
    yield
    symbols.instruments.clear()


@pytest.fixture
def session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from orca import models  # noqa: F401
    from orca.models.base import Base

    engine = create_engine("sqlite://", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    db = factory()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def feed():
    from orca.feeds.mock import MockProvider

    return MockProvider(seed="test")


@pytest.fixture
def nifty():
    from orca.config import get_universe

    return get_universe().get("NIFTY")


@pytest.fixture
def chain(feed, nifty):
    expiry = date.today() + timedelta(days=3)
    return feed.get_option_chain(nifty, expiry)
