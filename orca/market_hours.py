"""Exchange trading hours.

Kept apart from the scheduler so services (the tracker) can ask "is the market
open?" without importing the job module that imports them.
"""

from __future__ import annotations

from datetime import datetime

from orca.config import get_universe


def is_market_open(now: datetime | None = None) -> bool:
    market = get_universe().market
    now = (now or datetime.now(market.tz)).astimezone(market.tz)
    if now.weekday() >= 5:
        return False
    if now.date().isoformat() in set(market.holidays):
        return False
    return market.open <= now.time() <= market.close
