"""Persistent state of VCP shadow monitoring: ``<state>/vcp/shadow.sqlite3`` (HERMES-07).

Tables:

* ``sessions``: one monitored symbol/session with its frozen plan (copied
  files and hashes), CTS revision, feed, adjustment and end condition. At
  most one ACTIVE row per symbol and session date (duplicate start refused).
* ``evaluations``: every poll's outcome, with ``as_of``/``received_at``/
  ``decided_at`` (offset-aware ISO), where it came from (``cts``,
  ``hermes_precheck``, ``hermes_budget``) and the raw result.
* ``alerts``: the outbox. Inserted in the same transaction as the
  evaluation that produced it, keyed by a stable event ID, with the deadline
  after which it is expired instead of delivered.
* ``delivery_attempts``: every attempt and its outcome.

Nothing is deleted. The file is 0600 inside a 0700 directory.
"""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from ..state import init_state

STORE_DIR = "vcp"
STORE_FILE = "shadow.sqlite3"
SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE sessions (
  session_id TEXT PRIMARY KEY,
  symbol TEXT NOT NULL,
  session_date TEXT NOT NULL,
  session_open TEXT NOT NULL,
  session_close TEXT NOT NULL,
  plan_id TEXT NOT NULL,
  plan_hash TEXT NOT NULL,
  planner_path TEXT NOT NULL,
  screener_path TEXT NOT NULL,
  levels_json TEXT NOT NULL,
  cts_skill TEXT NOT NULL,
  cts_revision TEXT NOT NULL,
  feed TEXT NOT NULL,
  adjustment TEXT NOT NULL,
  mode TEXT NOT NULL CHECK (mode = 'shadow'),
  end_condition TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('ACTIVE', 'ENDED')),
  started_at TEXT NOT NULL,
  ended_at TEXT,
  end_reason TEXT
);
CREATE UNIQUE INDEX one_active_session ON sessions(symbol, session_date) WHERE state = 'ACTIVE';
CREATE TABLE evaluations (
  eval_id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES sessions(session_id),
  seq INTEGER NOT NULL,
  origin TEXT NOT NULL CHECK (origin IN ('cts', 'hermes_precheck', 'hermes_budget', 'hermes_check',
                                         'hermes_error')),
  mode TEXT NOT NULL,
  status TEXT NOT NULL,
  reason TEXT,
  cts_status TEXT,
  cts_reason TEXT,
  signal_start TEXT,
  note TEXT,
  as_of TEXT,
  received_at TEXT,
  started_at TEXT NOT NULL,
  decided_at TEXT NOT NULL,
  confirm_bar_close TEXT,
  decision_latency_seconds REAL,
  notify_candidate INTEGER NOT NULL CHECK (notify_candidate IN (0, 1)),
  exit_code INTEGER,
  snapshot_sha256 TEXT,
  result_json TEXT NOT NULL,
  UNIQUE (session_id, seq)
);
CREATE TABLE alerts (
  event_id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES sessions(session_id),
  eval_id TEXT NOT NULL UNIQUE REFERENCES evaluations(eval_id),
  signal_start TEXT NOT NULL,
  created_at TEXT NOT NULL,
  deliver_by TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('PENDING', 'DELIVERED', 'ACKED', 'EXPIRED')),
  state_at TEXT NOT NULL,
  state_note TEXT,
  payload_json TEXT NOT NULL
);
CREATE TABLE delivery_attempts (
  attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL REFERENCES alerts(event_id),
  channel TEXT NOT NULL,
  attempted_at TEXT NOT NULL,
  outcome TEXT NOT NULL CHECK (outcome IN ('delivered', 'already_present', 'failed', 'expired_before_attempt')),
  detail TEXT
);
"""


class ShadowStoreError(Exception):
    pass


class DuplicateSession(ShadowStoreError):
    """An ACTIVE session already watches this symbol and session date."""


def _iso(when: datetime) -> str:
    if when.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return when.astimezone(timezone.utc).isoformat()


def store_dir(state_dir: Path) -> Path:
    return state_dir / STORE_DIR


class ShadowStore:
    def __init__(self, state_dir: Path, *, now) -> None:  # noqa: ANN001 - clock
        self.state_dir = state_dir
        self.now = now
        init_state(state_dir)
        self.dir = store_dir(state_dir)
        self.dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(self.dir, 0o700)
        self.path = self.dir / STORE_FILE
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
        except FileExistsError:
            pass  # already there, or another first opener created it a moment ago
        self.conn = sqlite3.connect(self.path, isolation_level=None, timeout=10.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA synchronous = FULL")
        if int(self.conn.execute("PRAGMA user_version").fetchone()[0]) != SCHEMA_VERSION:
            with self.tx() as db:
                # Re-read under the write lock: two first openers must not both create tables.
                version = int(db.execute("PRAGMA user_version").fetchone()[0])
                if version > SCHEMA_VERSION:
                    raise ShadowStoreError(
                        f"{self.path} has schema {version}, newer than this runtime ({SCHEMA_VERSION})")
                if version < SCHEMA_VERSION:
                    for statement in filter(None, (s.strip() for s in _SCHEMA.split(";"))):
                        db.execute(statement)
                    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def ts(self, when: datetime | None = None) -> str:
        return _iso(when or self.now())

    # -- sessions --------------------------------------------------------

    def add_session(self, **row: object) -> str:
        session_id = f"vcps-{uuid.uuid4().hex[:16]}"
        cols = {"session_id": session_id, "state": "ACTIVE", "mode": "shadow", "started_at": self.ts(), **row}
        names = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        try:
            with self.tx() as db:
                db.execute(f"INSERT INTO sessions ({names}) VALUES ({marks})", list(cols.values()))
        except sqlite3.IntegrityError as exc:
            if "one_active_session" in str(exc) or "UNIQUE" in str(exc):
                raise DuplicateSession(
                    f"{row.get('symbol')} {row.get('session_date')} is already being watched; stop it first"
                ) from exc
            raise
        return session_id

    def end_session(self, session_id: str, reason: str, db: sqlite3.Connection | None = None) -> None:
        sql = "UPDATE sessions SET state = 'ENDED', ended_at = ?, end_reason = ? WHERE session_id = ? AND state = 'ACTIVE'"
        if db is not None:
            db.execute(sql, (self.ts(), reason, session_id))
            return
        with self.tx() as conn:
            conn.execute(sql, (self.ts(), reason, session_id))

    def session(self, session_id: str) -> dict:
        row = self.conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if row is None:
            raise ShadowStoreError(f"no session {session_id}")
        return dict(row)

    def sessions(self, state: str | None = None) -> list[dict]:
        if state:
            rows = self.conn.execute("SELECT * FROM sessions WHERE state = ? ORDER BY started_at", (state,))
        else:
            rows = self.conn.execute("SELECT * FROM sessions ORDER BY started_at")
        return [dict(r) for r in rows]

    # -- evaluations and the outbox -------------------------------------

    def _insert_alert(self, db: sqlite3.Connection, **row: object) -> None:
        names = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        db.execute(f"INSERT INTO alerts ({names}) VALUES ({marks})", list(row.values()))

    def record_evaluation(self, session_id: str, evaluation: dict, alert: dict | None = None,
                          end_reason: str | None = None) -> dict:
        """Evaluation, its alert (if any) and a session end: all or nothing.

        Returns ``{"eval_id", "status", "alert_kept"}``. A session stopped
        while the poll ran keeps the evaluation, gets no alert, and the
        evaluation's status becomes ``SESSION_ENDED_DURING_POLL``.
        """
        eval_id = f"vcpe-{uuid.uuid4().hex[:16]}"
        with self.tx() as db:
            state = db.execute("SELECT state FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            if state is None:
                raise ShadowStoreError(f"no session {session_id}")
            if state["state"] != "ACTIVE" and alert is not None:
                alert = None
                evaluation = {**evaluation, "notify_candidate": 0, "status": "SESSION_ENDED_DURING_POLL",
                              "origin": "hermes_check",
                              "note": "; ".join(filter(None, [evaluation.get("note"),
                                                              "SESSION_ENDED_DURING_POLL: no alert raised"]))}
            seq = db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM evaluations WHERE session_id = ?",
                             (session_id,)).fetchone()[0]
            cols = {"eval_id": eval_id, "session_id": session_id, "seq": seq, **evaluation}
            db.execute(f"INSERT INTO evaluations ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                       list(cols.values()))
            if alert is not None:
                now = self.ts()
                self._insert_alert(db, session_id=session_id, eval_id=eval_id, created_at=now, state="PENDING",
                                   state_at=now, **alert)
            if end_reason:
                self.end_session(session_id, end_reason, db)
        return {"eval_id": eval_id, "status": evaluation.get("status"), "alert_kept": alert is not None}

    def evaluations(self, session_id: str) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM evaluations WHERE session_id = ? ORDER BY seq", (session_id,))
        return [dict(r) for r in rows]

    def suppressed_by_hermes(self, session_id: str, signal_start: str) -> bool:
        """Did Hermes itself hold back a CTS ALERT_READY for this signal slot?"""
        row = self.conn.execute(
            "SELECT 1 FROM evaluations WHERE session_id = ? AND signal_start = ? AND cts_status = 'ALERT_READY' "
            "AND notify_candidate = 0", (session_id, signal_start)).fetchone()
        return row is not None

    def alert_exists(self, event_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM alerts WHERE event_id = ?", (event_id,)).fetchone() is not None

    def alerts(self, state: str | None = None) -> list[dict]:
        if state:
            rows = self.conn.execute("SELECT * FROM alerts WHERE state = ? ORDER BY created_at", (state,))
        else:
            rows = self.conn.execute("SELECT * FROM alerts ORDER BY created_at")
        return [dict(r) for r in rows]

    def attempts(self, event_id: str) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM delivery_attempts WHERE event_id = ? ORDER BY attempt_id",
                                 (event_id,))
        return [dict(r) for r in rows]

    def record_attempt(self, event_id: str, channel: str, outcome: str, detail: str | None = None) -> None:
        with self.tx() as db:
            db.execute("INSERT INTO delivery_attempts (event_id, channel, attempted_at, outcome, detail) "
                       "VALUES (?, ?, ?, ?, ?)", (event_id, channel, self.ts(), outcome, detail))

    def _move(self, event_id: str, frm: tuple[str, ...], to: str, note: str | None,
              attempt: tuple[str, str, str | None] | None = None) -> None:
        with self.tx() as db:
            row = db.execute("SELECT state FROM alerts WHERE event_id = ?", (event_id,)).fetchone()
            if row is None:
                raise ValueError(f"no alert {event_id}")
            if row["state"] not in frm:
                raise ValueError(f"alert {event_id} is {row['state']}; expected {' or '.join(frm)}")
            now = self.ts()
            db.execute("UPDATE alerts SET state = ?, state_at = ?, state_note = ? WHERE event_id = ?",
                       (to, now, note, event_id))
            if attempt is not None:
                channel, outcome, detail = attempt
                db.execute("INSERT INTO delivery_attempts (event_id, channel, attempted_at, outcome, detail) "
                           "VALUES (?, ?, ?, ?, ?)", (event_id, channel, now, outcome, detail))

    def mark_delivered(self, event_id: str, channel: str, outcome: str, detail: str | None = None) -> None:
        self._move(event_id, ("PENDING",), "DELIVERED", detail, (channel, outcome, detail))

    def mark_expired(self, event_id: str, note: str, channel: str | None = None) -> None:
        attempt = (channel, "expired_before_attempt", note) if channel else None
        self._move(event_id, ("PENDING",), "EXPIRED", note, attempt)

    def ack(self, event_id: str, *, by: str) -> None:
        if not by.strip():
            raise ValueError("ack needs who acknowledged it")
        self._move(event_id, ("DELIVERED",), "ACKED", f"acked by {by.strip()}")

    def payload(self, alert: dict) -> dict:
        return json.loads(alert["payload_json"])
