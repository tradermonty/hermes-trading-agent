"""Requests the user asked the agent to carry out later, such as "summarise ORCL's results tonight".

The chat agent adds them through the desk MCP tools; the web server runs each one when it is due and posts the
answer in the chat. A task may wait for a company's reported results: until FMP shows actual EPS for that
symbol, the run is pushed back, up to a limit, and then runs anyway and says the results were not out yet.
Everything is kept in market.db. Tasks only read data; none places an order.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import market

SCHEMA = """CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, due TEXT, symbol TEXT, request TEXT,
  status TEXT, tries INTEGER DEFAULT 0, ran_at REAL, runs INTEGER DEFAULT 0)"""
MAX_RUNS = 3  # failed runs before a task is marked failed (separate from waiting for results)
LA = ZoneInfo("America/Los_Angeles")
MAX_PENDING = 10
MAX_AHEAD = timedelta(days=14)
RETRY_MINUTES = 15
MAX_TRIES = 16  # about 4 hours of waiting for results


def setup() -> None:
    with market.db() as c:
        c.execute(SCHEMA)
        if "runs" not in {r[1] for r in c.execute("PRAGMA table_info(tasks)")}:
            c.execute("ALTER TABLE tasks ADD COLUMN runs INTEGER DEFAULT 0")


def _row(r) -> dict:
    due = datetime.fromisoformat(r[2])
    return {"id": r[0], "due_et": due.strftime("%Y-%m-%d %H:%M"),
            "due_pt": due.astimezone(LA).strftime("%Y-%m-%d %H:%M"),
            "weekday_ja": "月火水木金土日"[due.astimezone(LA).weekday()], "wait_for_results_of": r[3] or "",
            "request": r[4], "status": r[5]}


def add(due: datetime, request: str, symbol: str = "") -> dict | str:
    """due is a timezone-aware datetime. Returns the task, or a reason it was refused."""
    now = datetime.now(market.NY)
    if due <= now:
        return "That time has already passed."
    if due - now > MAX_AHEAD:
        return "Tasks can be set up to 14 days ahead."
    request = " ".join(request.split())[:300]
    if len(request) < 4:
        return "Describe the request."
    setup()
    with market.db() as c:
        if c.execute("SELECT count(*) FROM tasks WHERE status='pending'").fetchone()[0] >= MAX_PENDING:
            return f"There are already {MAX_PENDING} pending tasks; cancel one first."
        cur = c.execute("INSERT INTO tasks(created, due, symbol, request, status) VALUES(?,?,?,?, 'pending')",
                        (time.time(), due.astimezone(market.NY).isoformat(), symbol, request))
        r = c.execute("SELECT * FROM tasks WHERE id=?", (cur.lastrowid,)).fetchone()
    return _row(r)


def pending() -> list[dict]:
    setup()
    with market.db() as c:
        rows = c.execute("SELECT * FROM tasks WHERE status='pending' ORDER BY due").fetchall()
    return [_row(r) for r in rows]


def cancel(task_id: int) -> bool:
    setup()
    with market.db() as c:
        return c.execute("UPDATE tasks SET status='cancelled' WHERE id=? AND status='pending'", (task_id,)).rowcount == 1


def due_now() -> list[dict]:
    setup()
    now = datetime.now(market.NY)
    with market.db() as c:
        rows = c.execute("SELECT * FROM tasks WHERE status='pending' ORDER BY due").fetchall()
    out = []
    for r in rows:
        if datetime.fromisoformat(r[2]) <= now:
            t = _row(r)
            t["tries"] = r[6]
            out.append(t)
    return out


def postpone(task_id: int) -> None:
    with market.db() as c:
        r = c.execute("SELECT due FROM tasks WHERE id=?", (task_id,)).fetchone()
        due = datetime.fromisoformat(r[0]) + timedelta(minutes=RETRY_MINUTES)
        c.execute("UPDATE tasks SET due=?, tries=tries+1 WHERE id=? AND status='pending'", (due.isoformat(), task_id))


def claim(task_id: int) -> bool:
    """pending → running, only if nobody cancelled it meanwhile."""
    with market.db() as c:
        return c.execute("UPDATE tasks SET status='running' WHERE id=? AND status='pending'", (task_id,)).rowcount == 1


def retry(task_id: int) -> None:
    """A run that failed: try again later, up to MAX_TRIES, then mark it failed."""
    with market.db() as c:
        r = c.execute("SELECT due, runs FROM tasks WHERE id=?", (task_id,)).fetchone()
        if (r[1] or 0) + 1 >= MAX_RUNS:
            c.execute("UPDATE tasks SET status='failed', ran_at=? WHERE id=? AND status='running'", (time.time(), task_id))
            return
        due = max(datetime.fromisoformat(r[0]), datetime.now(market.NY)) + timedelta(minutes=RETRY_MINUTES)
        c.execute("UPDATE tasks SET status='pending', due=?, runs=runs+1 WHERE id=? AND status='running'",
                  (due.isoformat(), task_id))


def recover() -> None:
    """At startup: a task left running by a restart has not finished; run it again."""
    setup()
    with market.db() as c:
        c.execute("UPDATE tasks SET status='pending' WHERE status='running'")


def finish(task_id: int, status: str = "done") -> None:
    with market.db() as c:
        c.execute("UPDATE tasks SET status=?, ran_at=? WHERE id=?", (status, time.time(), task_id))
