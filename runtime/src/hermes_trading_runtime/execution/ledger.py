"""The execution ledger: one writer, one bound account, append-only history.

``<HERMES_EXECUTION_DIR>/ledger.sqlite3`` (0600, directory 0700). It is a
different file from the research store (``<state>/runs/store.sqlite3``) and
never shares a table with it.

* **Single writer.** ``open_writer`` takes an exclusive ``flock`` on
  ``writer.lock`` for as long as the ledger is open; a second writer (another
  process or another handle) is refused with ``LedgerBusy``. Readers do not
  take the lock and open the database read-only.
* **Account binding.** The first writer records provider, environment,
  account id and strategy. A later writer whose policy names another
  account, environment or strategy is refused.
* **Intents.** Terms (client_order_id, account, symbol, side, quantity,
  limit price, authorization) never change once written; triggers refuse
  UPDATE of those columns and every DELETE. Only status, status time,
  broker order id and detail move, along the transitions below, and every
  move is an append-only event.
* **Purpose (schema 3, HERMES-09c).** An intent is an ``entry`` (a buy) or
  an ``exit`` (a sale of held shares); ``purpose`` and ``exit_reason`` are
  fixed terms. ``holdings`` is filled entry shares less filled exit shares
  per symbol (CONFLICT and OPERATOR_CLOSED left out). The stop mode is the
  last row of the append-only ``stop_modes`` table (none means NORMAL).
* **Reservations.** An entry intent in PREPARED, SUBMITTING, SUBMITTED,
  SUBMIT_UNKNOWN, PARTIALLY_FILLED or CONFLICT reserves its whole notional
  (a partial fill keeps the whole reservation: conservative, like 09a's
  buying-power check). A final state (FILLED, CANCELED, EXPIRED, REJECTED,
  NOT_FOUND, ABANDONED) releases it.
* **Broker fields.** ``broker_order_id`` is set once and never changes.
  ``broker_status``, ``filled_qty``, ``filled_avg_price`` and
  ``broker_updated_at`` follow the broker. The lifecycle never lowers
  ``filled_qty``: a decrease from the broker is a CONFLICT (code-level, not
  a trigger).

Transitions (schema 2, HERMES-09b)::

    PREPARED         -> SUBMITTING | ABANDONED
    SUBMITTING       -> SUBMITTED | SUBMIT_UNKNOWN | <broker state> | NOT_FOUND
    SUBMIT_UNKNOWN   -> SUBMITTED | <broker state> | NOT_FOUND
    SUBMITTED        -> <broker state>
    PARTIALLY_FILLED -> FILLED | CANCELED | EXPIRED | CONFLICT

``<broker state>`` is PARTIALLY_FILLED, FILLED, CANCELED, EXPIRED, REJECTED
or CONFLICT (the broker order does not match the intent). SUBMITTING and
SUBMIT_UNKNOWN are never sent again; they are resolved from broker state.
NOT_FOUND is only reached through ``lifecycle.resolve_not_found``: an
operator's decision backed by a 404, a complete order listing without the
order, and the end of the order's New York day. A 404 alone never gets
there. CONFLICT leaves only through ``lifecycle.resolve_conflict`` (an
operator, and a fresh broker read showing the order in a final state): to
FILLED, CANCELED, EXPIRED or REJECTED when the order matches the intent
again, otherwise to OPERATOR_CLOSED. ``move`` and ``record_broker`` refuse
any other way out of CONFLICT. The final states have no way out.
"""
from __future__ import annotations

import fcntl
import json
import os
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .gate import EntryRequest, LedgerView, notional
from .policy import ExecutionPolicy

LEDGER_FILE = "ledger.sqlite3"
LOCK_FILE = "writer.lock"
LEDGER_SCHEMA_VERSION = 3
MARKET_TZ = ZoneInfo("America/New_York")

STATUSES = (
    "PREPARED", "SUBMITTING", "SUBMITTED", "SUBMIT_UNKNOWN", "ABANDONED",
    "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "REJECTED", "NOT_FOUND", "CONFLICT", "OPERATOR_CLOSED",
)
RESERVING = ("PREPARED", "SUBMITTING", "SUBMITTED", "SUBMIT_UNKNOWN", "PARTIALLY_FILLED", "CONFLICT")
# Intents whose broker state the lifecycle still follows.
UNSETTLED = ("SUBMITTING", "SUBMITTED", "SUBMIT_UNKNOWN", "PARTIALLY_FILLED")
FINAL = ("ABANDONED", "FILLED", "CANCELED", "EXPIRED", "REJECTED", "NOT_FOUND", "OPERATOR_CLOSED")
# The only event kind that may move an intent out of CONFLICT (lifecycle.resolve_conflict).
CONFLICT_EXIT_KIND = "resolved_conflict"
_BROKER_STATES = ("PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "REJECTED", "CONFLICT")
TRANSITIONS = {
    ("PREPARED", "SUBMITTING"),
    ("PREPARED", "ABANDONED"),
    ("SUBMITTING", "SUBMITTED"),
    ("SUBMITTING", "SUBMIT_UNKNOWN"),
    ("SUBMITTING", "NOT_FOUND"),
    ("SUBMIT_UNKNOWN", "SUBMITTED"),
    ("SUBMIT_UNKNOWN", "NOT_FOUND"),
    *(("SUBMITTING", s) for s in _BROKER_STATES),
    *(("SUBMIT_UNKNOWN", s) for s in _BROKER_STATES),
    *(("SUBMITTED", s) for s in _BROKER_STATES),
    ("PARTIALLY_FILLED", "FILLED"),
    ("PARTIALLY_FILLED", "CANCELED"),
    ("PARTIALLY_FILLED", "EXPIRED"),
    ("PARTIALLY_FILLED", "CONFLICT"),
    # Only lifecycle.resolve_conflict: an operator, with a fresh broker read showing a final state.
    ("CONFLICT", "FILLED"),
    ("CONFLICT", "CANCELED"),
    ("CONFLICT", "EXPIRED"),
    ("CONFLICT", "REJECTED"),
    ("CONFLICT", "OPERATOR_CLOSED"),
}
_BROKER_COLUMNS = ("broker_status", "filled_qty", "filled_avg_price", "broker_updated_at")
_TERMS_V2 = (
    "intent_id", "client_order_id", "request_id", "provider", "environment", "account_id", "strategy",
    "symbol", "side", "order_type", "time_in_force", "quantity", "limit_price", "notional",
    "research_ticket_id", "authorized_by", "authorized_at", "policy_sha256", "created_at", "market_date",
)
# Schema 3 (HERMES-09c): an intent is an entry (a buy) or an exit (a sale of held shares).
PURPOSES = ("entry", "exit")
_TERMS = (*_TERMS_V2, "purpose", "exit_reason")
# Stop modes (HERMES-09c). None of them cancels an order or closes a position.
STOP_MODES = ("NORMAL", "ENTRIES_HALTED", "FROZEN")


class LedgerError(Exception):
    """The ledger refused the request; nothing was written."""


class LedgerBusy(LedgerError):
    """Another writer holds the ledger."""


class LedgerBindingError(LedgerError):
    """The policy names another account, environment or strategy than the ledger is bound to."""


def iso(when: datetime) -> str:
    if when.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _intents_table(name: str, *, schema: int = LEDGER_SCHEMA_VERSION) -> str:
    statuses = ", ".join(f"'{s}'" for s in STATUSES)
    purposes = ", ".join(f"'{p}'" for p in PURPOSES)
    exit_columns = (
        f",\n            purpose TEXT NOT NULL DEFAULT 'entry' CHECK (purpose IN ({purposes})),\n"
        "            exit_reason TEXT"
    ) if schema >= 3 else ""
    return f"""CREATE TABLE {name} (
            intent_id TEXT PRIMARY KEY,
            client_order_id TEXT NOT NULL UNIQUE,
            request_id TEXT NOT NULL UNIQUE,
            provider TEXT NOT NULL, environment TEXT NOT NULL, account_id TEXT NOT NULL,
            strategy TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
            order_type TEXT NOT NULL, time_in_force TEXT NOT NULL,
            quantity TEXT NOT NULL, limit_price TEXT NOT NULL, notional TEXT NOT NULL,
            research_ticket_id TEXT,
            authorized_by TEXT NOT NULL, authorized_at TEXT NOT NULL,
            policy_sha256 TEXT NOT NULL,
            created_at TEXT NOT NULL, market_date TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ({statuses})),
            status_at TEXT NOT NULL,
            broker_order_id TEXT,
            detail TEXT,
            broker_status TEXT,
            filled_qty TEXT NOT NULL DEFAULT '0',
            filled_avg_price TEXT,
            broker_updated_at TEXT{exit_columns})"""


def _intents_triggers(terms: tuple[str, ...] = _TERMS) -> list[str]:
    transitions = " OR ".join(f"(OLD.status = '{a}' AND NEW.status = '{b}')" for a, b in sorted(TRANSITIONS))
    changed_terms = " OR ".join(f"NEW.{c} IS NOT OLD.{c}" for c in terms)
    return [
        """CREATE TRIGGER intents_insert_bound BEFORE INSERT ON intents
            WHEN NEW.status != 'PREPARED'
              OR NOT EXISTS (SELECT 1 FROM binding WHERE provider = NEW.provider AND environment = NEW.environment
                             AND account_id = NEW.account_id AND strategy = NEW.strategy)
            BEGIN SELECT RAISE(ABORT, 'a new intent must be PREPARED and match the binding'); END""",
        "CREATE TRIGGER intents_no_delete BEFORE DELETE ON intents BEGIN SELECT RAISE(ABORT, 'intents are kept'); END",
        f"""CREATE TRIGGER intents_terms_fixed BEFORE UPDATE ON intents WHEN {changed_terms}
            BEGIN SELECT RAISE(ABORT, 'intent terms never change'); END""",
        f"""CREATE TRIGGER intents_transitions BEFORE UPDATE OF status ON intents
            WHEN NEW.status IS NOT OLD.status AND NOT ({transitions})
            BEGIN SELECT RAISE(ABORT, 'transition not allowed'); END""",
        """CREATE TRIGGER intents_broker_id_fixed BEFORE UPDATE OF broker_order_id ON intents
            WHEN OLD.broker_order_id IS NOT NULL AND NEW.broker_order_id IS NOT OLD.broker_order_id
            BEGIN SELECT RAISE(ABORT, 'broker order id never changes'); END""",
    ]


def _schema() -> list[str]:
    statements = [
        """CREATE TABLE binding (
            only_row INTEGER PRIMARY KEY CHECK (only_row = 1),
            provider TEXT NOT NULL, environment TEXT NOT NULL,
            account_id TEXT NOT NULL, account_alias TEXT, strategy TEXT NOT NULL,
            bound_at TEXT NOT NULL)""",
        _intents_table("intents"),
        """CREATE TABLE intent_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            intent_id TEXT NOT NULL REFERENCES intents(intent_id),
            at TEXT NOT NULL, kind TEXT NOT NULL,
            from_status TEXT, to_status TEXT, detail TEXT NOT NULL)""",
        _stop_modes_table(),
        """CREATE TABLE refusals (
            refusal_id INTEGER PRIMARY KEY AUTOINCREMENT,
            at TEXT NOT NULL, request_id TEXT, request_json TEXT NOT NULL, reasons_json TEXT NOT NULL)""",
        "CREATE TRIGGER binding_no_update BEFORE UPDATE ON binding BEGIN SELECT RAISE(ABORT, 'binding is fixed'); END",
        "CREATE TRIGGER binding_no_delete BEFORE DELETE ON binding BEGIN SELECT RAISE(ABORT, 'binding is fixed'); END",
        *_intents_triggers(),
    ]
    for table in ("intent_events", "refusals", "stop_modes"):
        statements.extend(_append_only(table))
    return statements


def _stop_modes_table() -> str:
    modes = ", ".join(f"'{m}'" for m in STOP_MODES)
    return f"""CREATE TABLE stop_modes (
            change_id INTEGER PRIMARY KEY AUTOINCREMENT,
            at TEXT NOT NULL,
            mode TEXT NOT NULL CHECK (mode IN ({modes})),
            set_by TEXT NOT NULL, reason TEXT NOT NULL, detail TEXT NOT NULL)"""


def _append_only(table: str) -> list[str]:
    return [
        f"CREATE TRIGGER {table}_no_update BEFORE UPDATE ON {table} BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END",
        f"CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END",
    ]


# Columns of the intents table in schema 1 (HERMES-09a), in order.
_V1_COLUMNS = (*_TERMS_V2, "status", "status_at", "broker_order_id", "detail")


def _migrate_1_to_2() -> list[str]:
    """Rebuild intents with the schema 2 statuses, broker columns and triggers.

    The status CHECK of schema 1 cannot be altered in place. Dropping the old
    table drops its triggers; intent_events keeps referring to ``intents``
    by name, so the rebuilt table satisfies it again.
    """
    cols = ", ".join(_V1_COLUMNS)
    return [
        _intents_table("intents_v2", schema=2),
        f"INSERT INTO intents_v2 ({cols}) SELECT {cols} FROM intents",  # noqa: S608 - fixed column names
        "DROP TABLE intents",
        "ALTER TABLE intents_v2 RENAME TO intents",
        *_intents_triggers(_TERMS_V2),
    ]


def _migrate_2_to_3() -> list[str]:
    """Add the intent purpose (every earlier intent is an entry) and the stop mode history."""
    purposes = ", ".join(f"'{p}'" for p in PURPOSES)
    return [
        f"ALTER TABLE intents ADD COLUMN purpose TEXT NOT NULL DEFAULT 'entry' CHECK (purpose IN ({purposes}))",
        "ALTER TABLE intents ADD COLUMN exit_reason TEXT",
        "DROP TRIGGER intents_terms_fixed",
        *[t for t in _intents_triggers() if "intents_terms_fixed" in t],
        _stop_modes_table(),
        *_append_only("stop_modes"),
    ]


def _private_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not directory.is_dir():
        raise LedgerError(f"{directory} is not a directory")
    os.chmod(directory, 0o700)


class ExecutionLedger:
    def __init__(self, directory: Path, conn: sqlite3.Connection, lock_fd: int | None):
        self.directory = directory
        self.path = directory / LEDGER_FILE
        self.conn = conn
        self._lock_fd = lock_fd

    # -- opening -----------------------------------------------------------

    @classmethod
    def open_writer(cls, directory: Path, policy: ExecutionPolicy | None) -> ExecutionLedger:
        if policy is None:
            raise LedgerError("execution is disabled (no enabled execution policy); there is no ledger writer")
        _private_dir(directory)
        lock_fd = os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock_fd)
            raise LedgerBusy(f"another writer holds {directory / LOCK_FILE}; only one execution writer may run") from None
        try:
            path = directory / LEDGER_FILE
            if not path.exists():
                os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            conn = sqlite3.connect(path, isolation_level=None, timeout=10.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA synchronous = FULL")
            ledger = cls(directory, conn, lock_fd)
            ledger._migrate()
            ledger._bind(policy)
            return ledger
        except BaseException:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
            raise

    @classmethod
    def open_reader(cls, directory: Path) -> ExecutionLedger:
        path = directory / LEDGER_FILE
        if not path.is_file():
            raise LedgerError(f"no ledger at {path}")
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None, timeout=10.0)
        conn.row_factory = sqlite3.Row
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version != LEDGER_SCHEMA_VERSION:
            conn.close()
            raise LedgerError(
                f"{path} has ledger schema {version}; this runtime reads {LEDGER_SCHEMA_VERSION}. A reader never "
                "migrates: the next execution writer (for example `stop-mode --set`) migrates it in one transaction"
            )
        return cls(directory, conn, None)

    def close(self) -> None:
        self.conn.close()
        if self._lock_fd is not None:
            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            os.close(self._lock_fd)
            self._lock_fd = None

    def __enter__(self) -> ExecutionLedger:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def writable(self) -> bool:
        return self._lock_fd is not None

    def _require_writer(self) -> None:
        if not self.writable:
            raise LedgerError("this ledger handle is read-only")

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self._require_writer()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        try:
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise

    def _migrate(self) -> None:
        current = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
        if current == LEDGER_SCHEMA_VERSION:
            return
        if current > LEDGER_SCHEMA_VERSION:
            raise LedgerError(f"{self.path} has ledger schema {current}, newer than this runtime ({LEDGER_SCHEMA_VERSION})")
        if current == 0:
            with self.tx() as db:
                for statement in _schema():
                    db.execute(statement)
                db.execute(f"PRAGMA user_version = {LEDGER_SCHEMA_VERSION}")
            return
        if current not in (1, 2):
            raise LedgerError(f"{self.path} has unknown ledger schema {current}")
        # One transaction for every step: a ledger is never left half migrated.
        # foreign_keys can only change outside a transaction.
        self.conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with self.tx() as db:
                if current == 1:
                    for statement in _migrate_1_to_2():
                        db.execute(statement)
                for statement in _migrate_2_to_3():
                    db.execute(statement)
                if db.execute("PRAGMA foreign_key_check").fetchall():
                    raise LedgerError(f"{self.path}: events refer to missing intents after the migration")
                db.execute(f"PRAGMA user_version = {LEDGER_SCHEMA_VERSION}")
        finally:
            self.conn.execute("PRAGMA foreign_keys = ON")

    def _bind(self, policy: ExecutionPolicy) -> None:
        with self.tx() as db:
            row = db.execute("SELECT * FROM binding").fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO binding VALUES (1, ?, ?, ?, ?, ?, ?)",
                    (policy.provider, policy.environment, policy.account_id, policy.account_alias, policy.strategy,
                     iso(datetime.now(timezone.utc))),
                )
                return
        expected = (row["provider"], row["environment"], row["account_id"], row["strategy"])
        given = (policy.provider, policy.environment, policy.account_id, policy.strategy)
        if expected != given:
            raise LedgerBindingError(
                f"{self.path} is bound to {'/'.join(expected)}; the policy names {'/'.join(given)}. "
                "Use another HERMES_EXECUTION_DIR for another account or strategy"
            )

    # -- reading -------------------------------------------------------------

    def binding(self) -> dict | None:
        row = self.conn.execute("SELECT * FROM binding").fetchone()
        return dict(row) if row else None

    def intent(self, intent_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM intents WHERE intent_id = ?", (intent_id,)).fetchone()
        return dict(row) if row else None

    def intents(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM intents ORDER BY created_at, intent_id")]

    def events(self, intent_id: str) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM intent_events WHERE intent_id = ? ORDER BY event_id", (intent_id,))
        return [dict(r) for r in rows]

    def by_request(self, request_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM intents WHERE request_id = ?", (request_id,)).fetchone()
        return dict(row) if row else None

    def reserved_notional(self, exclude: str | None = None) -> Decimal:
        """Buying power held by entries. An exit sells held shares and reserves none."""
        marks = ",".join("?" * len(RESERVING))
        rows = self.conn.execute(
            f"SELECT intent_id, notional FROM intents WHERE status IN ({marks}) AND purpose = 'entry'",  # noqa: S608
            RESERVING,
        )
        return sum((Decimal(r["notional"]) for r in rows if r["intent_id"] != exclude), Decimal(0))

    def active_intents(self, exclude: str | None = None) -> list[dict]:
        """Intents that hold a symbol: not yet final (entries and exits)."""
        marks = ",".join("?" * len(RESERVING))
        rows = self.conn.execute(f"SELECT * FROM intents WHERE status IN ({marks})", RESERVING)  # noqa: S608
        return [dict(r) for r in rows if r["intent_id"] != exclude]

    def view(self, now: datetime, exclude: str | None = None) -> LedgerView:
        active = {r["symbol"] for r in self.active_intents(exclude)}
        today = market_date(now)
        entries = self.conn.execute(
            "SELECT COUNT(*) FROM intents WHERE market_date = ? AND status != 'ABANDONED' AND purpose = 'entry' "
            "AND intent_id IS NOT ?",
            (today, exclude),
        ).fetchone()[0]
        return LedgerView(
            reserved_notional=self.reserved_notional(exclude),
            active_symbols=frozenset(active),
            entries_today=entries,
            holdings=self.holdings(),
            stop_mode=self.stop_mode()["mode"],
        )

    def holdings(self) -> dict[str, Decimal]:
        """Shares the ledger attributes to this component: filled entry shares less filled exit shares.

        Entries in CONFLICT or OPERATOR_CLOSED add nothing: the ledger no
        longer describes their orders, so their shares are the operator's.
        Exits in those states still subtract what they last showed filled:
        shares that may have been sold are never counted as held. A
        negative result counts as zero.
        """
        held: dict[str, Decimal] = {}
        rows = self.conn.execute("SELECT symbol, purpose, status, filled_qty FROM intents")
        for r in rows:
            qty = Decimal(r["filled_qty"] or "0")
            if r["purpose"] == "entry":
                if r["status"] in ("CONFLICT", "OPERATOR_CLOSED"):
                    continue
                held[r["symbol"]] = held.get(r["symbol"], Decimal(0)) + qty
            else:
                held[r["symbol"]] = held.get(r["symbol"], Decimal(0)) - qty
        return {s: q for s, q in held.items() if q > 0}

    def stop_mode(self) -> dict:
        """The current stop mode. A ledger with no change recorded is NORMAL."""
        row = self.conn.execute("SELECT * FROM stop_modes ORDER BY change_id DESC LIMIT 1").fetchone()
        if row is None:
            return {"mode": "NORMAL", "at": None, "set_by": None, "reason": "no stop mode set", "detail": "{}"}
        return dict(row)

    def stop_mode_history(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM stop_modes ORDER BY change_id")]

    def record_stop_mode(self, db: sqlite3.Connection, mode: str, now: datetime, *, set_by: str, reason: str,
                         detail: Any) -> None:
        if mode not in STOP_MODES:
            raise LedgerError(f"unknown stop mode {mode!r}; one of {', '.join(STOP_MODES)}")
        db.execute(
            "INSERT INTO stop_modes (at, mode, set_by, reason, detail) VALUES (?, ?, ?, ?, ?)",
            (iso(now), mode, set_by, reason, json.dumps(detail, default=str, sort_keys=True)),
        )

    # -- writing (call inside tx) ----------------------------------------------

    def insert_intent(self, db: sqlite3.Connection, policy: ExecutionPolicy, req: EntryRequest, now: datetime,
                      notes: list[str], *, purpose: str = "entry", exit_reason: str | None = None,
                      authorized_by: str | None = None) -> dict:
        """Commit a PREPARED intent. ``req`` is an entry or exit request (same order fields).

        ``authorized_by`` names a mechanical rule instead of an operator for
        an exit that needs no authorization (a protective stop); the
        authorization time is then ``now``.
        """
        if purpose not in PURPOSES:
            raise LedgerError(f"unknown purpose {purpose!r}")
        stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        intent_id = f"int-{stamp}-{secrets.token_hex(4)}"
        client_order_id = f"hte-{secrets.token_hex(12)}"  # 28 chars; Alpaca allows 48
        auth = req.authorization
        by = auth.authorized_by if auth is not None else authorized_by
        at = auth.authorized_at if auth is not None else now
        if not by:
            raise LedgerError("an intent needs an authorization or a named mechanical rule")
        row = {
            "intent_id": intent_id,
            "client_order_id": client_order_id,
            "request_id": req.request_id,
            "provider": policy.provider,
            "environment": policy.environment,
            "account_id": policy.account_id,
            "strategy": req.strategy,
            "symbol": req.symbol,
            "side": req.side,
            "order_type": "limit",
            "time_in_force": "day",
            "quantity": str(req.quantity),
            "limit_price": format(req.limit_price, "f"),
            "notional": format(notional(req), "f"),
            "research_ticket_id": req.research_ticket_id,
            "authorized_by": by,
            "authorized_at": iso(at),
            "policy_sha256": policy.sha256,
            "created_at": iso(now),
            "market_date": market_date(now),
            "status": "PREPARED",
            "status_at": iso(now),
            "broker_order_id": None,
            "detail": None,
            "purpose": purpose,
            "exit_reason": exit_reason,
        }
        cols = ", ".join(row)
        db.execute(f"INSERT INTO intents ({cols}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))  # noqa: S608
        self._event(db, intent_id, now, "prepared", None, "PREPARED", {"notes": notes})
        return row

    def record_refusal(self, db: sqlite3.Connection, req: EntryRequest, reasons: list[str], now: datetime) -> None:
        db.execute(
            "INSERT INTO refusals (at, request_id, request_json, reasons_json) VALUES (?, ?, ?, ?)",
            (iso(now), req.request_id if isinstance(req.request_id, str) else None, _json(req), json.dumps(reasons)),
        )

    def note(self, db: sqlite3.Connection, intent_id: str, now: datetime, kind: str, detail: Any) -> None:
        status = self.intent(intent_id)["status"]
        self._event(db, intent_id, now, kind, status, status, detail)

    def move(self, db: sqlite3.Connection, intent_id: str, to: str, now: datetime, kind: str, detail: Any,
             broker_order_id: str | None = None) -> None:
        current = self.intent(intent_id)
        if current is None:
            raise LedgerError(f"no intent {intent_id}")
        if (current["status"], to) not in TRANSITIONS:
            raise LedgerError(f"intent {intent_id} is {current['status']}; cannot move to {to}")
        _check_conflict_exit(current["status"], to, kind)
        db.execute(
            "UPDATE intents SET status = ?, status_at = ?, broker_order_id = COALESCE(?, broker_order_id), detail = ? "
            "WHERE intent_id = ?",
            (to, iso(now), broker_order_id, None if detail is None else str(detail), intent_id),
        )
        self._event(db, intent_id, now, kind, current["status"], to, detail)

    def record_broker(self, db: sqlite3.Connection, intent_id: str, now: datetime, *, to: str, kind: str,
                      detail: Any, broker_order_id: str, fields: dict[str, str | None]) -> None:
        """Write what the broker reported; move the status when ``to`` differs.

        ``fields`` holds the broker columns. ``filled_qty`` may not go down:
        the caller checks it and routes a decrease to CONFLICT instead.
        """
        unknown = set(fields) - set(_BROKER_COLUMNS)
        if unknown:
            raise LedgerError(f"not broker columns: {sorted(unknown)}")
        current = self.intent(intent_id)
        if current is None:
            raise LedgerError(f"no intent {intent_id}")
        if to != current["status"] and (current["status"], to) not in TRANSITIONS:
            raise LedgerError(f"intent {intent_id} is {current['status']}; cannot move to {to}")
        _check_conflict_exit(current["status"], to, kind)
        sets = ", ".join(f"{c} = ?" for c in fields)
        db.execute(
            f"UPDATE intents SET status = ?, status_at = ?, broker_order_id = COALESCE(?, broker_order_id), "  # noqa: S608
            f"detail = ?{', ' + sets if sets else ''} WHERE intent_id = ?",
            (to, iso(now) if to != current["status"] else current["status_at"], broker_order_id,
             None if detail is None else str(detail), *fields.values(), intent_id),
        )
        self._event(db, intent_id, now, kind, current["status"], to, detail)

    def _event(self, db: sqlite3.Connection, intent_id: str, now: datetime, kind: str, frm: str | None, to: str | None,
               detail: Any) -> None:
        db.execute(
            "INSERT INTO intent_events (intent_id, at, kind, from_status, to_status, detail) VALUES (?, ?, ?, ?, ?, ?)",
            (intent_id, iso(now), kind, frm, to, json.dumps(detail, default=str, sort_keys=True)),
        )

    def abandon(self, intent_id: str, *, by: str, reason: str, now: datetime) -> dict:
        """Drop a PREPARED intent that was never sent; its reservation is released."""
        self._require_writer()
        with self.tx() as db:
            self.move(db, intent_id, "ABANDONED", now, "abandoned", {"by": by, "reason": reason})
        return self.intent(intent_id)


def _check_conflict_exit(frm: str, to: str, kind: str) -> None:
    if frm == "CONFLICT" and to != "CONFLICT" and kind != CONFLICT_EXIT_KIND:
        raise LedgerError("an intent leaves CONFLICT only through lifecycle.resolve_conflict")


def parse_iso(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def market_date(now: datetime) -> str:
    return now.astimezone(MARKET_TZ).date().isoformat()


def _json(req: EntryRequest) -> str:
    def plain(value: Any) -> Any:
        if isinstance(value, datetime):
            return iso(value) if value.tzinfo else value.isoformat()
        if isinstance(value, Decimal):
            return str(value)
        return value

    data = {k: plain(v) for k, v in vars(req).items() if k != "authorization"}
    auth = req.authorization
    data["authorization"] = None if auth is None else {k: plain(v) for k, v in vars(auth).items()}
    return json.dumps(data, default=str, sort_keys=True)
