"""In-place upgrades for databases created before a schema change.

`create_all` only creates missing tables; it never alters existing ones. Each
step here detects the old shape and upgrades it, so `init_db()` stays safe to
run on every start (web app, CLI, worker). Replace with Alembic once the
schema settles.

Steps:
  1. option_quotes with per-row contract strings  ->  instruments + instrument_id
  2. trade book: accounts on trades, instrument_id on legs, order ids/tag/trigger
     on broker_orders, trades.alerts JSON -> trade_events
  3. trades.exit_reason CHECK that predates a newer ExitReason  ->  current list
  4. every index the models declare (unique keys included) that is missing

Not upgraded in place: column types (FLOAT -> NUMERIC), and CHECK constraints
missing from tables that already exist. SQLite stores both the same way and
cannot add a CHECK to an existing table; a fresh database (or Postgres) gets
them from the models.
"""

from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, date, datetime
from pathlib import Path

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError

from orca.logging_setup import get_logger

log = get_logger(__name__)

LEGACY_QUOTES = "option_quotes_legacy"


def upgrade(engine: Engine) -> None:
    if _quotes_need_instruments(engine):
        _backup_sqlite(engine, "pre-instruments")
        with engine.begin() as conn:
            _migrate_option_quotes(conn)
    if _trading_needs_upgrade(engine):
        _backup_sqlite(engine, "pre-trading")
        with engine.begin() as conn:
            _migrate_trading(conn)
    if _exit_reasons_outdated(engine):
        _backup_sqlite(engine, "pre-exit-reasons")
        with engine.begin() as conn:
            _widen_exit_reasons(conn)
    _ensure_model_indexes(engine)


# -- 1. option_quotes -> instruments -----------------------------------------
def _quotes_need_instruments(engine: Engine) -> bool:
    insp = inspect(engine)
    if not insp.has_table("option_quotes"):
        return False
    return "instrument_key" in {c["name"] for c in insp.get_columns("option_quotes")}


def _migrate_option_quotes(conn: Connection) -> None:
    from orca.config import get_universe
    from orca.models import OptionQuoteRow

    total = conn.execute(text("SELECT COUNT(*) FROM option_quotes")).scalar_one()
    log.info("migrating %d option_quotes row(s) to the instruments layout", total)

    # One instruments row per distinct Upstox key; contract fields from the
    # quote and its snapshot.
    conn.execute(
        text(
            """
INSERT INTO instruments
    (instrument_key, tradingsymbol, exchange, underlying, expiry, strike,
     option_type, lot_size, tick_size, is_active)
SELECT q.instrument_key, MAX(q.tradingsymbol), '', MIN(s.underlying), MIN(s.expiry),
       MIN(q.strike), MIN(q.option_type), 1, 0.05,
       CASE WHEN MIN(s.expiry) >= :today THEN TRUE ELSE FALSE END
FROM option_quotes AS q
JOIN chain_snapshots AS s ON s.id = q.snapshot_id
WHERE q.instrument_key <> ''
  AND q.instrument_key NOT IN (SELECT instrument_key FROM instruments)
GROUP BY q.instrument_key
"""
        ),
        {"today": date.today()},
    )
    for u in get_universe().underlyings:
        conn.execute(
            text(
                "UPDATE instruments SET exchange = :ex, lot_size = :lot "
                "WHERE underlying = :sym AND exchange = ''"
            ),
            {"ex": u.option_exchange, "lot": u.lot_size, "sym": u.symbol},
        )
    conn.execute(text("UPDATE instruments SET exchange = 'NFO' WHERE exchange = ''"))

    # Swap tables. Index names are global (SQLite) / per schema (Postgres) and
    # follow a renamed table, so drop the old ones before the new table
    # recreates them.
    conn.execute(text(f"ALTER TABLE option_quotes RENAME TO {LEGACY_QUOTES}"))
    for index in ("ix_option_quotes_snapshot_id", "ix_option_quotes_strike"):
        conn.execute(text(f"DROP INDEX IF EXISTS {index}"))
    OptionQuoteRow.__table__.create(conn)

    # Latest row wins if a key ever appeared twice in one snapshot.
    copied = conn.execute(
        text(
            f"""
INSERT INTO option_quotes
    (snapshot_id, instrument_id, ltp, bid, ask, volume, oi, oi_change,
     iv, delta, gamma, theta, vega)
SELECT q.snapshot_id, i.id, COALESCE(q.ltp, 0), q.bid, q.ask, COALESCE(q.volume, 0),
       COALESCE(q.oi, 0), COALESCE(q.oi_change, 0), q.iv, q.delta, q.gamma, q.theta, q.vega
FROM {LEGACY_QUOTES} AS q
JOIN instruments AS i ON i.instrument_key = q.instrument_key
WHERE q.id IN (
    SELECT MAX(id) FROM {LEGACY_QUOTES}
    WHERE instrument_key <> ''
    GROUP BY snapshot_id, instrument_key
)
ORDER BY q.id
"""
        )
    ).rowcount
    conn.execute(text(f"DROP TABLE {LEGACY_QUOTES}"))
    log.info(
        "option_quotes migrated: %d copied, %d dropped (no instrument_key or duplicate)",
        copied,
        total - copied,
    )


# -- 2. trade book -----------------------------------------------------------
NEW_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "trades": [
        ("account_id", "INTEGER REFERENCES accounts(id)"),
        ("exit_reason", "VARCHAR(8)"),
    ],
    "trade_legs": [("instrument_id", "INTEGER REFERENCES instruments(id)")],
    "broker_orders": [
        ("parent_order_id", "INTEGER REFERENCES broker_orders(id)"),
        ("client_order_id", "VARCHAR(64)"),
        ("exchange_order_id", "VARCHAR(64)"),
        ("tag", "VARCHAR(32)"),
        ("trigger_price", "NUMERIC(12, 2)"),
    ],
}
ALERT_KINDS = {"target": "TARGET_HIT", "stop": "SL_HIT", "closed": "EXITED"}


def _columns(insp, table: str) -> set[str]:  # noqa: ANN001
    return {c["name"] for c in insp.get_columns(table)} if insp.has_table(table) else set()


def _trading_needs_upgrade(engine: Engine) -> bool:
    insp = inspect(engine)
    if not insp.has_table("trades"):
        return False
    if "alerts" in _columns(insp, "trades"):
        return True
    return any(
        name not in _columns(insp, table) for table, cols in NEW_COLUMNS.items() for name, _ in cols
    )


def _migrate_trading(conn: Connection) -> None:
    insp = inspect(conn)
    for table, cols in NEW_COLUMNS.items():
        present = _columns(insp, table)
        for name, ddl in cols:
            if name not in present:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))

    _assign_accounts(conn)
    conn.execute(
        text(
            """
UPDATE trade_legs
SET instrument_id = (
    SELECT i.id FROM instruments AS i WHERE i.instrument_key = trade_legs.instrument_key
)
WHERE instrument_id IS NULL AND instrument_key <> ''
"""
        )
    )
    # The paper gateway's ids restarted with the process, so the same id can
    # appear twice; make the later copies unique before the unique index.
    renamed = conn.execute(
        text(
            """
UPDATE broker_orders
SET broker_order_id = broker_order_id || '#' || CAST(id AS VARCHAR(20))
WHERE gateway = 'paper'
  AND broker_order_id IS NOT NULL
  AND id NOT IN (
      SELECT MIN(id) FROM broker_orders
      WHERE gateway = 'paper' AND broker_order_id IS NOT NULL
      GROUP BY broker_order_id
  )
"""
        )
    ).rowcount
    if renamed:
        log.info("broker_orders: %d duplicate paper order id(s) suffixed with #<row id>", renamed)

    if "alerts" in _columns(inspect(conn), "trades"):
        _alerts_to_events(conn)
        conn.execute(text("ALTER TABLE trades DROP COLUMN alerts"))
    log.info("trade book upgraded (accounts, trade_events, order ids)")


def _assign_accounts(conn: Connection) -> None:
    """Existing trades go to the account of the gateway their orders went through."""
    kite = conn.execute(text("SELECT 1 FROM broker_orders WHERE gateway = 'kite' LIMIT 1")).first()
    for name, mode in [("paper", "paper")] + ([("kite", "live")] if kite else []):
        conn.execute(
            text(
                "INSERT INTO accounts (name, broker, mode, capital, is_active) "
                "SELECT :name, :name, :mode, 0, TRUE "
                "WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE name = :name)"
            ),
            {"name": name, "mode": mode},
        )
    conn.execute(
        text(
            """
UPDATE trades
SET account_id = (
    SELECT a.id FROM accounts AS a
    WHERE a.name = COALESCE(
        (SELECT MAX(CASE WHEN bo.gateway = 'kite' THEN 'kite' ELSE 'paper' END)
         FROM broker_orders AS bo WHERE bo.trade_id = trades.id),
        'paper'
    )
)
WHERE account_id IS NULL
"""
        )
    )


def _alerts_to_events(conn: Connection) -> None:
    from orca.domain import ExitReason
    from orca.models import TradeEvent

    events: list[dict] = []
    reasons: dict[int, str] = {}
    rows = conn.execute(text("SELECT id, status, alerts, updated_at FROM trades")).all()
    for trade_id, status, raw, updated_at in rows:
        alerts = json.loads(raw) if isinstance(raw, str) else (raw or [])
        for alert in alerts:
            code = alert.get("code") or "alert"
            events.append(
                {
                    "trade_id": trade_id,
                    "leg_id": None,
                    "ts": _parse_ts(alert.get("ts")) or _parse_ts(updated_at),
                    "kind": ALERT_KINDS.get(code, "ALERT"),
                    "payload": {
                        "level": alert.get("level", "info"),
                        "code": code,
                        "message": alert.get("message", ""),
                    },
                }
            )
            match = re.match(r"closed \((.*?)\)", alert.get("message", ""))
            if code == "closed" and match and status == "CLOSED":
                reasons[trade_id] = ExitReason.from_text(match.group(1)).value
    if events:
        conn.execute(TradeEvent.__table__.insert(), events)
    for trade_id, reason in reasons.items():
        conn.execute(
            text("UPDATE trades SET exit_reason = :r WHERE id = :id AND exit_reason IS NULL"),
            {"r": reason, "id": trade_id},
        )
    log.info("trades.alerts: %d alert(s) moved to trade_events", len(events))


def _parse_ts(value) -> datetime | None:  # noqa: ANN001
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


# -- 3. trades.exit_reason vocabulary -------------------------------------------
EXIT_REASON_CHECK = "ck_trades_exit_reason"


def _exit_reason_check(conn_or_engine) -> str | None:  # noqa: ANN001
    """The CHECK's condition as this database has it; None if it has none."""
    insp = inspect(conn_or_engine)
    if not insp.has_table("trades"):
        return None
    checks = insp.get_check_constraints("trades")
    return next((c["sqltext"] for c in checks if c["name"] == EXIT_REASON_CHECK), None)


def _exit_reasons_outdated(engine: Engine) -> bool:
    from orca.domain import ExitReason

    current = _exit_reason_check(engine)
    return current is not None and any(f"'{r.value}'" not in current for r in ExitReason)


def _widen_exit_reasons(conn: Connection) -> None:
    """Allow every current ExitReason. Otherwise closing a trade with a newer
    one fails after its exit orders have already gone out."""
    from orca.models import Trade

    wanted = next(
        str(c.sqltext) for c in Trade.__table__.constraints if c.name == EXIT_REASON_CHECK
    )
    if conn.dialect.name != "sqlite":
        conn.execute(text(f"ALTER TABLE trades DROP CONSTRAINT {EXIT_REASON_CHECK}"))
        conn.execute(
            text(f"ALTER TABLE trades ADD CONSTRAINT {EXIT_REASON_CHECK} CHECK ({wanted})")
        )
        return

    # SQLite cannot alter a CHECK. For a change that touches no stored row its
    # docs give this instead of copying the table: edit the schema text, then
    # bump schema_version so other connections re-read it.
    # https://www.sqlite.org/lang_altertable.html#otheralter
    current = _exit_reason_check(conn)
    ddl = conn.execute(
        text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'trades'")
    ).scalar_one()
    if not current or ddl.count(current) != 1:
        raise RuntimeError(f"cannot upgrade {EXIT_REASON_CHECK}: unexpected trades schema")
    version = conn.execute(text("PRAGMA schema_version")).scalar_one()
    conn.execute(text("PRAGMA writable_schema = ON"))
    try:
        conn.execute(
            text("UPDATE sqlite_master SET sql = :ddl WHERE type = 'table' AND name = 'trades'"),
            {"ddl": ddl.replace(current, wanted)},
        )
        conn.execute(text(f"PRAGMA schema_version = {version + 1}"))
    finally:
        conn.execute(text("PRAGMA writable_schema = OFF"))
    problems = conn.execute(text("PRAGMA integrity_check")).scalars().all()
    if problems != ["ok"]:
        raise RuntimeError(f"trades schema upgrade failed its integrity check: {problems}")
    log.info("trades.exit_reason now allows: %s", wanted)


# -- 4. indexes ---------------------------------------------------------------
def _ensure_model_indexes(engine: Engine) -> None:
    """Create any index a model declares that an older table lacks."""
    from orca.models.base import Base

    insp = inspect(engine)
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        present = {ix["name"] for ix in insp.get_indexes(table.name)}
        for index in table.indexes:
            if index.name in present:
                continue
            try:
                with engine.begin() as conn:
                    index.create(conn)
                log.info("created index %s", index.name)
            except IntegrityError:
                log.warning(
                    "%s has duplicate rows for %s; index not created - "
                    "remove the duplicates and restart",
                    table.name,
                    index.name,
                )


# -- helpers -----------------------------------------------------------------
def _backup_sqlite(engine: Engine, label: str) -> None:
    """Copy a file-backed SQLite DB aside before a destructive step."""
    if engine.url.get_backend_name() != "sqlite":
        return
    db = engine.url.database
    if not db or db == ":memory:" or not Path(db).exists():
        return
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = Path(f"{db}.{label}-{stamp}.bak")
    engine.dispose()  # flush WAL into the main file before copying
    shutil.copy2(db, target)
    log.info("sqlite backup: %s", target)
