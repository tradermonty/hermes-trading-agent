"""Run, ticket and broker-event store (HERMES-05a).

One SQLite file per state dir, for a single host::

    <state>/runs/store.sqlite3          the store (0600)
    <state>/runs/originals/...          byte-exact copies of ingested originals (0600, write-once)

Two kinds of data are kept apart:

* **Originals and observations** never change once written: tickets
  (each distinct content is a new version), copied capture files, the
  orders seen in each capture, broker fills, operational events and
  conflicts. SQLite triggers refuse UPDATE and DELETE on these tables.
* **Processing state** may change: a run's status, how far a capture's
  ingestion got, the latest known state of each broker order, and whether a
  link is active or retracted.

Links join run, capture, ticket, strategy, thesis, broker order and fill IDs.
Only an operator creates them; ingestion never guesses that a broker order
belongs to a ticket. An ID nobody linked stays unassigned and is reported.

A ticket's ``APPROVED`` is the research review state only. Nothing here
places, changes or cancels an order.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .state import init_state

STORE_SCHEMA_VERSION = 2
STORE_FILE = "store.sqlite3"
ORIGINALS_DIR = "originals"

RUN_STATUSES = ("running", "succeeded", "failed", "unknown")
FINAL_RUN_STATUSES = ("succeeded", "failed", "unknown")
INGEST_STAGES = ("registered", "orders", "fills", "done")
LINK_KINDS = ("run", "capture", "ticket", "strategy", "thesis", "order", "fill", "record")
# HERMES-06b: a decision record saved by `hermes-trading review record`
# (<state>/reviews/records/<record_id>.json). Same pattern as review._RECORD_ID.
_REVIEW_RECORD_ID = re.compile(r"^rec-\d{8}T\d{12}Z-[0-9a-f]{8}$")
# Free-form IDs from outside the store (a strategy name, a CTS thesis id).
EXTERNAL_KINDS = ("strategy", "thesis")

# Mirrors schemas/trade-ticket.schema.json; a test keeps them equal.
TICKET_ID_PATTERN = r"^TKT-[0-9]{8}-[a-z0-9]{6}$"
TICKET_STATUSES = ("DRAFT", "REVIEW_READY", "APPROVED", "REJECTED", "EXPIRED")
TICKET_REQUIRED = ("ticket_id", "created_at", "status", "approval", "candidate", "plan", "risk", "provenance")

_TICKET_ID = re.compile(TICKET_ID_PATTERN)
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class StoreError(Exception):
    """A request the store refuses; nothing was written."""


class ConflictError(StoreError):
    """The same identity arrived with different content; the first copy is kept."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(when: datetime) -> str:
    if when.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def decimal_text(value: Any, name: str) -> str:
    """A quantity or price as a plain decimal string ("0.125", "10")."""
    if isinstance(value, bool) or value is None or isinstance(value, float):
        raise ValueError(f"{name} must be a decimal string or integer, got {value!r}")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"{name} {value!r} is not a decimal") from None
    if not number.is_finite():
        raise ValueError(f"{name} {value!r} is not finite")
    text = format(number.normalize(), "f")
    return "0" if text in ("-0", "") else text


def check_id(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.match(value):
        raise StoreError(f"{name} {value!r}: use 1-128 letters, digits, '.', '_', ':' or '-'")
    return value


_SCHEMA_V1 = """
CREATE TABLE runs (
    run_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('running', 'succeeded', 'failed', 'unknown')),
    detail TEXT
);

CREATE TABLE originals (
    source TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    name TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (source, source_ref, name)
);

CREATE TABLE captures (
    capture_id TEXT PRIMARY KEY,
    run_id TEXT REFERENCES runs(run_id),
    provider TEXT NOT NULL,
    environment TEXT NOT NULL,
    account_id TEXT,
    account_alias TEXT,
    capture_status TEXT NOT NULL,
    complete INTEGER NOT NULL,
    attributable INTEGER NOT NULL,
    manifest_sha256 TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    registered_at TEXT NOT NULL
);

CREATE TABLE ingestions (
    capture_id TEXT PRIMARY KEY REFERENCES captures(capture_id),
    stage TEXT NOT NULL CHECK (stage IN ('registered', 'orders', 'fills', 'done')),
    updated_at TEXT NOT NULL
);

CREATE TABLE order_observations (
    capture_id TEXT NOT NULL REFERENCES captures(capture_id),
    provider TEXT NOT NULL,
    environment TEXT NOT NULL,
    account_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    parent_order_id TEXT,
    client_order_id TEXT,
    symbol TEXT,
    side TEXT,
    qty TEXT,
    filled_qty TEXT,
    status TEXT,
    submitted_at TEXT,
    observed_at TEXT NOT NULL,
    original_name TEXT NOT NULL,
    PRIMARY KEY (capture_id, order_id)
);

CREATE TABLE orders (
    provider TEXT NOT NULL,
    environment TEXT NOT NULL,
    account_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    parent_order_id TEXT,
    client_order_id TEXT,
    symbol TEXT,
    side TEXT,
    qty TEXT,
    filled_qty TEXT,
    status TEXT,
    submitted_at TEXT,
    first_capture_id TEXT NOT NULL,
    last_capture_id TEXT NOT NULL,
    last_observed_at TEXT NOT NULL,
    PRIMARY KEY (provider, environment, account_id, order_id)
);

CREATE TABLE fills (
    provider TEXT NOT NULL,
    environment TEXT NOT NULL,
    account_id TEXT NOT NULL,
    fill_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty TEXT NOT NULL,
    price TEXT NOT NULL,
    transaction_time TEXT NOT NULL,
    fill_type TEXT,
    cum_qty TEXT,
    leaves_qty TEXT,
    content_sha256 TEXT NOT NULL,
    first_capture_id TEXT NOT NULL REFERENCES captures(capture_id),
    original_name TEXT NOT NULL,
    PRIMARY KEY (provider, environment, account_id, fill_id)
);

CREATE TABLE tickets (
    ticket_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL,
    research_status TEXT NOT NULL,
    ticker TEXT,
    direction TEXT,
    body TEXT NOT NULL,
    source_name TEXT,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (ticket_id, version),
    UNIQUE (ticket_id, content_sha256)
);

CREATE TABLE links (
    link_id TEXT PRIMARY KEY,
    a_kind TEXT NOT NULL,
    a_id TEXT NOT NULL,
    b_kind TEXT NOT NULL,
    b_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('active', 'retracted')),
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    note TEXT,
    retracted_at TEXT,
    retracted_by TEXT,
    retract_note TEXT
);
CREATE UNIQUE INDEX links_one_active ON links (a_kind, a_id, b_kind, b_id) WHERE state = 'active';
CREATE INDEX links_b ON links (b_kind, b_id);

CREATE TABLE events (
    event_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    run_id TEXT REFERENCES runs(run_id),
    payload TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE TABLE conflicts (
    kind TEXT NOT NULL,
    identity TEXT NOT NULL,
    kept_sha256 TEXT NOT NULL,
    seen_sha256 TEXT NOT NULL,
    seen_in TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (kind, identity, seen_sha256)
);
"""

IMMUTABLE_TABLES = ("originals", "captures", "order_observations", "fills", "tickets", "events", "conflicts")


def _immutable_triggers() -> str:
    parts = []
    for table in IMMUTABLE_TABLES:
        for op in ("UPDATE", "DELETE"):
            parts.append(
                f"CREATE TRIGGER {table}_no_{op.lower()} BEFORE {op} ON {table} "
                f"BEGIN SELECT RAISE(ABORT, '{table} rows are immutable'); END;"
            )
    for table in ("runs", "ingestions", "orders", "links"):
        parts.append(
            f"CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table} "
            f"BEGIN SELECT RAISE(ABORT, '{table} rows are kept; change their state instead'); END;"
        )
    # A link's identity never changes and a retraction is final.
    parts.append(
        "CREATE TRIGGER links_update_guard BEFORE UPDATE ON links WHEN "
        "OLD.state != 'active' OR NEW.a_kind != OLD.a_kind OR NEW.a_id != OLD.a_id "
        "OR NEW.b_kind != OLD.b_kind OR NEW.b_id != OLD.b_id OR NEW.created_at != OLD.created_at "
        "BEGIN SELECT RAISE(ABORT, 'links change only from active to retracted'); END;"
    )
    return "\n".join(parts)


# HERMES-05b: the trader-memory-core outbox. One row per lifecycle call the
# bridge derived from broker fills. What to send (``args``) never changes once
# derived; only the processing state moves. Every state change is logged.
_SCHEMA_V2 = """
CREATE TABLE memory_ops (
    op_key TEXT PRIMARY KEY,
    thesis_id TEXT NOT NULL,
    op_kind TEXT NOT NULL CHECK (op_kind IN ('open_position', 'trim')),
    scope TEXT NOT NULL,
    symbol TEXT NOT NULL,
    source_fills TEXT NOT NULL,
    args TEXT NOT NULL,
    args_sha256 TEXT NOT NULL,
    seq_time TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('normalized', 'pending', 'in_flight', 'applied', 'unknown', 'rejected',
                                         'superseded')),
    hold_reason TEXT,
    hold_source TEXT CHECK (hold_source IS NULL OR hold_source IN ('plan', 'memory')),
    pre_thesis_sha256 TEXT,
    pre_thesis TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    detail TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX memory_ops_thesis ON memory_ops (thesis_id, seq_time, op_key);

CREATE TABLE memory_op_log (
    op_key TEXT NOT NULL REFERENCES memory_ops(op_key),
    at TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    actor TEXT NOT NULL,
    detail TEXT
);

CREATE TRIGGER memory_op_log_no_update BEFORE UPDATE ON memory_op_log
BEGIN SELECT RAISE(ABORT, 'memory_op_log rows are immutable'); END;
CREATE TRIGGER memory_op_log_no_delete BEFORE DELETE ON memory_op_log
BEGIN SELECT RAISE(ABORT, 'memory_op_log rows are immutable'); END;
CREATE TRIGGER memory_ops_no_delete BEFORE DELETE ON memory_ops
BEGIN SELECT RAISE(ABORT, 'memory_ops rows are kept; change their state instead'); END;
CREATE TRIGGER memory_ops_identity_guard BEFORE UPDATE ON memory_ops WHEN
NEW.op_key != OLD.op_key OR NEW.thesis_id != OLD.thesis_id OR NEW.op_kind != OLD.op_kind
OR NEW.scope != OLD.scope OR NEW.symbol != OLD.symbol OR NEW.source_fills != OLD.source_fills
OR NEW.args != OLD.args OR NEW.args_sha256 != OLD.args_sha256 OR NEW.seq_time != OLD.seq_time
OR NEW.created_at != OLD.created_at
BEGIN SELECT RAISE(ABORT, 'a memory op never changes what it sends; only its state moves'); END;
"""

# version -> SQL that brings the previous version to it. Add new versions at
# the end; never edit a released one.
MIGRATIONS: dict[int, str] = {1: _SCHEMA_V1 + _immutable_triggers(), 2: _SCHEMA_V2}


def store_path(state_dir: Path) -> Path:
    return state_dir / "runs" / STORE_FILE


class Store:
    """A connection to ``<state>/runs/store.sqlite3``. Use as a context manager."""

    def __init__(self, state_dir: Path, *, now=utc_now):  # noqa: ANN001 - clock for tests
        self.state_dir = state_dir
        self.now = now
        init_state(state_dir)
        self.path = store_path(state_dir)
        self.originals_root = state_dir / "runs" / ORIGINALS_DIR
        if not self.path.exists():
            # Create the file 0600 before SQLite opens it; journals inherit the mode.
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
        self.conn = sqlite3.connect(self.path, isolation_level=None, timeout=10.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA synchronous = FULL")
        self._migrate()

    # -- lifecycle -------------------------------------------------------

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """One write transaction; everything inside commits or nothing does."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def schema_version(self) -> int:
        return int(self.conn.execute("PRAGMA user_version").fetchone()[0])

    def _migrate(self) -> None:
        # Only a store that needs a migration takes the write lock on open,
        # so readers (trace, unassigned) do not queue behind an ingest.
        if self.schema_version() == STORE_SCHEMA_VERSION:
            return
        with self.tx() as db:
            current = int(db.execute("PRAGMA user_version").fetchone()[0])
            if current > STORE_SCHEMA_VERSION:
                raise StoreError(
                    f"{self.path} has store schema {current}, newer than this runtime "
                    f"({STORE_SCHEMA_VERSION}); upgrade hermes-trading-runtime instead of rolling back"
                )
            for version in range(current + 1, STORE_SCHEMA_VERSION + 1):
                for statement in _statements(MIGRATIONS[version]):
                    db.execute(statement)
                db.execute(f"PRAGMA user_version = {version}")

    # -- runs ------------------------------------------------------------

    def start_run(self, kind: str, run_id: str | None = None, started_at: datetime | None = None) -> str:
        check_id(kind, "kind")
        when = started_at or self.now()
        run_id = check_id(run_id, "run_id") if run_id else f"run-{when.astimezone(timezone.utc):%Y%m%dT%H%M%S}-{secrets.token_hex(4)}"
        with self.tx() as db:
            row = db.execute("SELECT kind FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is not None:
                if row["kind"] != kind:
                    raise ConflictError(f"run {run_id} already exists with kind {row['kind']}")
                return run_id
            db.execute("INSERT INTO runs (run_id, kind, started_at, status) VALUES (?, ?, ?, 'running')",
                       (run_id, kind, iso(when)))
        return run_id

    def finish_run(self, run_id: str, status: str, detail: str | None = None) -> dict:
        if status not in FINAL_RUN_STATUSES:
            raise StoreError(f"status must be one of {', '.join(FINAL_RUN_STATUSES)}")
        with self.tx() as db:
            row = db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                raise StoreError(f"no run {run_id}")
            if row["status"] != "running":
                if row["status"] == status:
                    return dict(row)
                raise ConflictError(f"run {run_id} already finished as {row['status']}")
            db.execute("UPDATE runs SET status = ?, finished_at = ?, detail = ? WHERE run_id = ?",
                       (status, iso(self.now()), detail, run_id))
            return dict(db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone())

    # -- originals -------------------------------------------------------

    def keep_original(self, source: str, source_ref: str, name: str, data: bytes) -> Path:
        """Write *data* once under originals/; an existing copy must match byte for byte."""
        check_id(source_ref, "source_ref")
        if "/" in name or name.startswith("."):
            raise StoreError(f"original name {name!r} is not a plain file name")
        folder = self.originals_root / source / source_ref
        for path in (self.originals_root, self.originals_root / source, folder):
            path.mkdir(mode=0o700, exist_ok=True)
            os.chmod(path, 0o700)
        target = folder / name
        if target.exists():
            if sha256_bytes(target.read_bytes()) != sha256_bytes(data):
                raise ConflictError(f"{target} already exists with different content")
            return target
        fd, tmp = tempfile.mkstemp(prefix=f".{name}.", dir=folder)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            try:
                os.link(tmp, target)  # fails if another writer got there first
            except FileExistsError:
                if sha256_bytes(target.read_bytes()) != sha256_bytes(data):
                    raise ConflictError(f"{target} already exists with different content") from None
        finally:
            Path(tmp).unlink(missing_ok=True)
        return target

    def record_original(self, db: sqlite3.Connection, source: str, source_ref: str, name: str,
                        path: Path, digest: str, size: int) -> None:
        row = db.execute("SELECT sha256 FROM originals WHERE source = ? AND source_ref = ? AND name = ?",
                         (source, source_ref, name)).fetchone()
        if row is not None:
            if row["sha256"] != digest:
                raise ConflictError(f"original {source}/{source_ref}/{name} already recorded with another hash")
            return
        db.execute(
            "INSERT INTO originals (source, source_ref, name, stored_path, sha256, bytes, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (source, source_ref, name, str(path.relative_to(self.state_dir)), digest, size, iso(self.now())),
        )

    def verify_originals(self, source: str, source_ref: str) -> list[dict]:
        out = []
        for row in self.conn.execute(
            "SELECT * FROM originals WHERE source = ? AND source_ref = ? ORDER BY name", (source, source_ref)
        ):
            path = self.state_dir / row["stored_path"]
            try:
                state = "ok" if sha256_bytes(path.read_bytes()) == row["sha256"] else "modified"
            except FileNotFoundError:
                state = "missing"
            out.append({"name": row["name"], "path": row["stored_path"], "sha256": row["sha256"],
                        "bytes": row["bytes"], "check": state})
        return out

    # -- tickets ---------------------------------------------------------

    def add_ticket(self, raw: bytes, source_name: str | None = None) -> dict:
        """Record one trade ticket version. The same content twice is one version."""
        ticket = parse_ticket(raw)
        body = canonical_json(ticket)
        digest = sha256_bytes(body.encode())
        ticket_id = ticket["ticket_id"]
        with self.tx() as db:
            row = db.execute("SELECT version FROM tickets WHERE ticket_id = ? AND content_sha256 = ?",
                             (ticket_id, digest)).fetchone()
            if row is not None:
                return {"ticket_id": ticket_id, "version": row["version"], "created": False,
                        "research_status": ticket["status"]}
            version = db.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM tickets WHERE ticket_id = ?",
                                 (ticket_id,)).fetchone()[0]
            # Named by the raw bytes: a copy left by a stop before COMMIT never
            # blocks a later, differently formatted save of the same ticket.
            name = f"v{version:03d}-{sha256_bytes(raw)[:12]}.ticket"
            path = self.keep_original("ticket", ticket_id, name, raw)
            self.record_original(db, "ticket", ticket_id, name, path, sha256_bytes(raw), len(raw))
            candidate = ticket["candidate"]
            db.execute(
                "INSERT INTO tickets (ticket_id, version, content_sha256, research_status, ticker, direction, body, "
                "source_name, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ticket_id, version, digest, ticket["status"], candidate.get("ticker"), candidate.get("direction"),
                 body, source_name, iso(self.now())),
            )
        return {"ticket_id": ticket_id, "version": version, "created": True, "research_status": ticket["status"]}

    # -- links -----------------------------------------------------------

    def resolve(self, kind: str, ident: str) -> str:
        """The stored key for *kind*:*ident*; orders and fills are account-scoped."""
        if kind not in LINK_KINDS:
            raise StoreError(f"kind must be one of {', '.join(LINK_KINDS)}")
        if kind in EXTERNAL_KINDS:
            return check_id(ident, kind)
        if kind == "record":
            if not isinstance(ident, str) or not _REVIEW_RECORD_ID.match(ident):
                raise StoreError(f"not a decision record id: {ident!r}")
            if not (self.state_dir / "reviews" / "records" / f"{ident}.json").is_file():
                raise StoreError(f"no record {ident} in {self.state_dir / 'reviews' / 'records'}")
            return ident
        if kind == "run":
            found = self.conn.execute("SELECT run_id FROM runs WHERE run_id = ?", (ident,)).fetchall()
        elif kind == "capture":
            found = self.conn.execute("SELECT capture_id FROM captures WHERE capture_id = ?", (ident,)).fetchall()
        elif kind == "ticket":
            found = self.conn.execute("SELECT DISTINCT ticket_id FROM tickets WHERE ticket_id = ?", (ident,)).fetchall()
        else:
            table, col = ("orders", "order_id") if kind == "order" else ("fills", "fill_id")
            scoped = ident.split("/")
            if len(scoped) == 4:
                found = self.conn.execute(
                    f"SELECT provider || '/' || environment || '/' || account_id || '/' || {col} FROM {table} "  # noqa: S608
                    f"WHERE provider = ? AND environment = ? AND account_id = ? AND {col} = ?", scoped).fetchall()
            else:
                found = self.conn.execute(
                    f"SELECT provider || '/' || environment || '/' || account_id || '/' || {col} FROM {table} "  # noqa: S608
                    f"WHERE {col} = ?", (ident,)).fetchall()
            if len(found) > 1:
                raise StoreError(f"{kind} {ident} exists in more than one account; "
                                 "use provider/environment/account_id/id")
        if not found:
            raise StoreError(f"no {kind} {ident} in the store")
        return found[0][0]

    def link(self, a: tuple[str, str], b: tuple[str, str], *, created_by: str, note: str | None = None) -> dict:
        if not created_by or not created_by.strip():
            raise StoreError("created_by is required: who says these belong together")
        (ak, ai), (bk, bi) = _ordered((a[0], self.resolve(*a)), (b[0], self.resolve(*b)))
        if (ak, ai) == (bk, bi):
            raise StoreError("cannot link an id to itself")
        with self.tx() as db:
            row = db.execute(
                "SELECT link_id FROM links WHERE a_kind = ? AND a_id = ? AND b_kind = ? AND b_id = ? AND state = 'active'",
                (ak, ai, bk, bi)).fetchone()
            if row is not None:
                return {"link_id": row["link_id"], "created": False}
            link_id = f"lnk-{secrets.token_hex(6)}"
            db.execute(
                "INSERT INTO links (link_id, a_kind, a_id, b_kind, b_id, state, created_at, created_by, note) "
                "VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?)",
                (link_id, ak, ai, bk, bi, iso(self.now()), created_by.strip(), note))
        return {"link_id": link_id, "created": True}

    def retract_link(self, link_id: str, *, retracted_by: str, note: str | None = None) -> dict:
        if not retracted_by or not retracted_by.strip():
            raise StoreError("retracted_by is required")
        with self.tx() as db:
            row = db.execute("SELECT * FROM links WHERE link_id = ?", (link_id,)).fetchone()
            if row is None:
                raise StoreError(f"no link {link_id}")
            if row["state"] == "retracted":
                return dict(row)
            db.execute("UPDATE links SET state = 'retracted', retracted_at = ?, retracted_by = ?, retract_note = ? "
                       "WHERE link_id = ?", (iso(self.now()), retracted_by.strip(), note, link_id))
            return dict(db.execute("SELECT * FROM links WHERE link_id = ?", (link_id,)).fetchone())

    def links_of(self, kind: str, key: str, *, include_retracted: bool = False) -> list[dict]:
        state = "" if include_retracted else " AND state = 'active'"
        rows = self.conn.execute(
            f"SELECT * FROM links WHERE ((a_kind = ? AND a_id = ?) OR (b_kind = ? AND b_id = ?)){state} "  # noqa: S608
            "ORDER BY created_at, link_id", (kind, key, kind, key)).fetchall()
        out = []
        for row in rows:
            other = (row["b_kind"], row["b_id"]) if (row["a_kind"], row["a_id"]) == (kind, key) else (row["a_kind"], row["a_id"])
            out.append({"link_id": row["link_id"], "kind": other[0], "id": other[1], "state": row["state"],
                        "created_by": row["created_by"], "created_at": row["created_at"], "note": row["note"]})
        return out

    # -- events ----------------------------------------------------------

    def record_event(self, event_key: str, kind: str, payload: Any, run_id: str | None = None) -> dict:
        """Keep one operational event. The same key with the same payload is a no-op."""
        check_id(event_key, "event_key")
        check_id(kind, "kind")
        body = canonical_json(payload)
        digest = sha256_bytes(body.encode())
        with self.tx() as db:
            if run_id is not None and db.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone() is None:
                raise StoreError(f"no run {run_id}")
            row = db.execute("SELECT * FROM events WHERE event_key = ?", (event_key,)).fetchone()
            if row is not None:
                if row["payload_sha256"] != digest or row["kind"] != kind or row["run_id"] != run_id:
                    raise ConflictError(f"event {event_key} already recorded with different content")
                return {"event_key": event_key, "created": False}
            db.execute("INSERT INTO events (event_key, kind, run_id, payload, payload_sha256, recorded_at) "
                       "VALUES (?, ?, ?, ?, ?, ?)", (event_key, kind, run_id, body, digest, iso(self.now())))
        return {"event_key": event_key, "created": True}

    def record_conflict(self, db: sqlite3.Connection, kind: str, identity: str, kept: str, seen: str,
                        seen_in: str) -> None:
        db.execute("INSERT OR IGNORE INTO conflicts (kind, identity, kept_sha256, seen_sha256, seen_in, recorded_at) "
                   "VALUES (?, ?, ?, ?, ?, ?)", (kind, identity, kept, seen, seen_in, iso(self.now())))

    # -- reports ---------------------------------------------------------

    def fill_gaps(self, provider: str | None = None, environment: str | None = None,
                  account_id: str | None = None, *, capture_id: str | None = None) -> list[dict]:
        """Orders whose reported filled_qty differs from the sum of fills the store has.

        A gap is reported, never filled in: the missing fills may predate the
        activities window, or the order changed after the last capture.
        """
        where, args = [], []
        for col, val in (("provider", provider), ("environment", environment), ("account_id", account_id)):
            if val is not None:
                where.append(f"o.{col} = ?")
                args.append(val)
        if capture_id is not None:
            # Only orders this capture observed.
            where.append("EXISTS (SELECT 1 FROM order_observations w WHERE w.capture_id = ? AND w.provider = o.provider "
                         "AND w.environment = o.environment AND w.account_id = o.account_id AND w.order_id = o.order_id)")
            args.append(capture_id)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        out = []
        for row in self.conn.execute(f"SELECT * FROM orders o {clause} ORDER BY submitted_at, order_id", args):  # noqa: S608
            fills = self.conn.execute(
                "SELECT qty FROM fills WHERE provider = ? AND environment = ? AND account_id = ? AND order_id = ?",
                (row["provider"], row["environment"], row["account_id"], row["order_id"])).fetchall()
            known = sum((Decimal(f["qty"]) for f in fills), Decimal(0))
            try:
                reported = Decimal(row["filled_qty"]) if row["filled_qty"] is not None else None
            except InvalidOperation:
                reported = None
            if reported is None or reported != known:
                out.append({
                    "order": f"{row['provider']}/{row['environment']}/{row['account_id']}/{row['order_id']}",
                    "symbol": row["symbol"], "status": row["status"],
                    "order_filled_qty": row["filled_qty"], "known_fills_qty": format(known.normalize(), "f") if known else "0",
                    "fills": len(fills), "last_capture_id": row["last_capture_id"],
                })
        return out

    def unassigned(self) -> dict:
        """Broker orders and fills no operator has linked to a ticket, thesis or strategy."""
        research = ("ticket", "thesis", "strategy")

        def linked(kind: str, key: str) -> bool:
            return any(link["kind"] in research for link in self.links_of(kind, key))

        orders_out, fills_out = [], []
        for row in self.conn.execute("SELECT * FROM orders ORDER BY submitted_at, order_id"):
            key = f"{row['provider']}/{row['environment']}/{row['account_id']}/{row['order_id']}"
            parent = (f"{row['provider']}/{row['environment']}/{row['account_id']}/{row['parent_order_id']}"
                      if row["parent_order_id"] else None)
            if not linked("order", key) and not (parent and linked("order", parent)):
                orders_out.append({"order": key, "client_order_id": row["client_order_id"], "symbol": row["symbol"],
                                   "side": row["side"], "status": row["status"], "filled_qty": row["filled_qty"]})
        for row in self.conn.execute("SELECT * FROM fills ORDER BY transaction_time, fill_id"):
            scope = f"{row['provider']}/{row['environment']}/{row['account_id']}"
            key = f"{scope}/{row['fill_id']}"
            order_key = f"{scope}/{row['order_id']}"
            order = self.conn.execute(
                "SELECT parent_order_id FROM orders WHERE provider = ? AND environment = ? AND account_id = ? "
                "AND order_id = ?", (row["provider"], row["environment"], row["account_id"], row["order_id"])).fetchone()
            parent = f"{scope}/{order['parent_order_id']}" if order and order["parent_order_id"] else None
            if not (linked("fill", key) or linked("order", order_key) or (parent and linked("order", parent))):
                fills_out.append({"fill": key, "order_id": row["order_id"], "symbol": row["symbol"],
                                  "side": row["side"], "qty": row["qty"], "price": row["price"],
                                  "transaction_time": row["transaction_time"]})
        tickets_out = []
        for row in self.conn.execute(
            "SELECT t.ticket_id, t.research_status, t.ticker FROM tickets t WHERE t.version = "
            "(SELECT MAX(version) FROM tickets x WHERE x.ticket_id = t.ticket_id) ORDER BY t.ticket_id"
        ):
            if not any(link["kind"] in ("order", "fill") for link in self.links_of("ticket", row["ticket_id"])):
                tickets_out.append(dict(row))
        return {"orders": orders_out, "fills": fills_out, "tickets_without_broker_link": tickets_out}

    def trace(self, kind: str, ident: str) -> dict:
        key = self.resolve(kind, ident)
        out: dict[str, Any] = {"kind": kind, "id": key, "links": self.links_of(kind, key, include_retracted=True)}
        db = self.conn
        if kind == "run":
            out["run"] = dict(db.execute("SELECT * FROM runs WHERE run_id = ?", (key,)).fetchone())
            out["captures"] = [r[0] for r in db.execute("SELECT capture_id FROM captures WHERE run_id = ?", (key,))]
            out["events"] = [dict(r) for r in db.execute(
                "SELECT event_key, kind, recorded_at FROM events WHERE run_id = ? ORDER BY recorded_at", (key,))]
        elif kind == "capture":
            out["capture"] = dict(db.execute("SELECT * FROM captures WHERE capture_id = ?", (key,)).fetchone())
            ing = db.execute("SELECT * FROM ingestions WHERE capture_id = ?", (key,)).fetchone()
            out["ingestion"] = dict(ing) if ing else None
            out["originals"] = self.verify_originals("alpaca_capture", key)
            out["orders_observed"] = [dict(r) for r in db.execute(
                "SELECT order_id, parent_order_id, client_order_id, symbol, side, qty, filled_qty, status, observed_at, "
                "original_name FROM order_observations WHERE capture_id = ? ORDER BY observed_at, order_id", (key,))]
            out["fills_first_seen"] = [dict(r) for r in db.execute(
                "SELECT fill_id, order_id, symbol, side, qty, price, transaction_time, original_name FROM fills "
                "WHERE first_capture_id = ? ORDER BY transaction_time, fill_id", (key,))]
            out["conflicts"] = [dict(r) for r in db.execute("SELECT * FROM conflicts WHERE seen_in = ?", (key,))]
        elif kind == "ticket":
            out["versions"] = [dict(r) for r in db.execute(
                "SELECT version, research_status, ticker, direction, content_sha256, source_name, recorded_at "
                "FROM tickets WHERE ticket_id = ? ORDER BY version", (key,))]
            out["originals"] = self.verify_originals("ticket", key)
            out["note"] = "research_status is the research review state; APPROVED does not mean an order exists"
        elif kind in ("order", "fill"):
            provider, environment, account_id, oid = key.split("/", 3)
            if kind == "order":
                out["order"] = dict(db.execute(
                    "SELECT * FROM orders WHERE provider = ? AND environment = ? AND account_id = ? AND order_id = ?",
                    (provider, environment, account_id, oid)).fetchone())
                out["observations"] = [dict(r) for r in db.execute(
                    "SELECT capture_id, status, filled_qty, observed_at, original_name FROM order_observations "
                    "WHERE provider = ? AND environment = ? AND account_id = ? AND order_id = ? ORDER BY observed_at",
                    (provider, environment, account_id, oid))]
                out["fills"] = [dict(r) for r in db.execute(
                    "SELECT fill_id, qty, price, transaction_time, first_capture_id, original_name FROM fills "
                    "WHERE provider = ? AND environment = ? AND account_id = ? AND order_id = ? "
                    "ORDER BY transaction_time, fill_id", (provider, environment, account_id, oid))]
            else:
                out["fill"] = dict(db.execute(
                    "SELECT * FROM fills WHERE provider = ? AND environment = ? AND account_id = ? AND fill_id = ?",
                    (provider, environment, account_id, oid)).fetchone())
        return out


def _ordered(a: tuple[str, str], b: tuple[str, str]) -> tuple[tuple[str, str], tuple[str, str]]:
    rank = {k: i for i, k in enumerate(LINK_KINDS)}
    return (a, b) if (rank[a[0]], a[1]) <= (rank[b[0]], b[1]) else (b, a)


def _statements(script: str) -> list[str]:
    """Split a migration script into statements, keeping trigger bodies whole."""
    out, buf = [], ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                out.append(buf.strip())
            buf = ""
    if buf.strip():
        raise ValueError("incomplete SQL statement in migration")
    return out


def parse_ticket(raw: bytes) -> dict:
    """Load a ticket (YAML or JSON) and check the fields the store relies on.

    This is the subset of schemas/trade-ticket.schema.json the store needs to
    key and label a ticket. Full schema validation stays with the profile's
    schema tests; a ticket that fails here is not recorded.
    """
    import yaml

    try:
        data = yaml.safe_load(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise StoreError(f"ticket is not readable YAML/JSON ({exc.__class__.__name__})") from None
    if not isinstance(data, dict):
        raise StoreError("ticket must be a mapping")
    missing = [k for k in TICKET_REQUIRED if k not in data]
    if missing:
        raise StoreError(f"ticket is missing {', '.join(missing)}")
    if not isinstance(data["ticket_id"], str) or not _TICKET_ID.match(data["ticket_id"]):
        raise StoreError(f"ticket_id {data['ticket_id']!r} does not match {TICKET_ID_PATTERN}")
    if data["status"] not in TICKET_STATUSES:
        raise StoreError(f"status {data['status']!r} is not one of {', '.join(TICKET_STATUSES)}")
    approval = data["approval"]
    if not isinstance(approval, dict) or approval.get("required") is not True:
        raise StoreError("approval.required must be true")
    if (data["status"] == "APPROVED") != (approval.get("approved") is True):
        raise StoreError("approval.approved must be true exactly when status is APPROVED")
    if not isinstance(data["candidate"], dict):
        raise StoreError("candidate must be a mapping")
    # YAML turns unquoted timestamps into datetime objects; keep them as text.
    return json.loads(canonical_json(data))
