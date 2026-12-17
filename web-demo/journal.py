"""Journal from the chat: record drafts the user confirms, and a daily journal written automatically.

A decision record is permanent once saved, so the agent only drafts one; the user saves it with one tap.
The daily journal is a diary, not a record: it is written from the day's chat without asking.
"""
from __future__ import annotations

import json
import re
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

import market

SCHEMA = """
CREATE TABLE IF NOT EXISTS record_drafts (id INTEGER PRIMARY KEY, created REAL, spec TEXT,
                                          status TEXT DEFAULT 'draft', record_id TEXT);
CREATE TABLE IF NOT EXISTS journal (day TEXT PRIMARY KEY, text TEXT, lang TEXT, created REAL);
CREATE TABLE IF NOT EXISTS weekly (week TEXT PRIMARY KEY, text TEXT, lang TEXT, created REAL);
"""
DECISIONS = ("enter", "wait", "pass")
TICKER = re.compile(r"[A-Z][A-Z0-9.\-]{0,9}")


@contextmanager
def _db():
    with market.db() as c:
        c.executescript(SCHEMA)
        yield c


def _txt(v, n: int) -> str:
    return " ".join(str(v or "").split())[:n]


def clean_draft(ticker: str, decision: str, setup: str, rationale: str, skip_reason: str = "",
                decision_date: str = "") -> dict | str:
    """A checked draft, or the reason it was refused."""
    t = _txt(ticker, 12).upper()
    if not TICKER.fullmatch(t):
        return "ticker must be a symbol such as MU or TSLA."
    if decision not in DECISIONS:
        return "decision must be enter, wait or pass."
    try:
        day = date.fromisoformat(decision_date or datetime.now(market.NY).date().isoformat()).isoformat()
    except ValueError:
        return "decision_date must be YYYY-MM-DD."
    spec = {"ticker": t, "decision": decision, "decision_date": day, "setup": _txt(setup, 60),
            "rationale": _txt(rationale, 300), "skip_reason": _txt(skip_reason, 200) if decision != "enter" else ""}
    if not spec["setup"] or not spec["rationale"]:
        return "Give the setup and the rationale in the user's own words from the chat."
    if decision != "enter" and not spec["skip_reason"]:
        return "For wait or pass, give skip_reason: which of the user's rules applied. Ask the user if the chat does not say."
    return spec


def save_draft(spec: dict) -> int:
    with _db() as c:
        return c.execute("INSERT INTO record_drafts (created, spec) VALUES (?, ?)",
                         (time.time(), json.dumps(spec, ensure_ascii=False))).lastrowid


def load_draft(did: int) -> dict | None:
    with _db() as c:
        row = c.execute("SELECT * FROM record_drafts WHERE id=?", (did,)).fetchone()
    if not row:
        return None
    return {"id": row["id"], "status": row["status"], "record_id": row["record_id"]} | json.loads(row["spec"])


def mark_draft(did: int, status: str, record_id: str = "") -> bool:
    """Only an open draft changes; a saved or discarded one stays as it is."""
    with _db() as c:
        n = c.execute("UPDATE record_drafts SET status=?, record_id=? WHERE id=? AND status='draft'",
                      (status, record_id or None, did)).rowcount
    return n == 1


def finish_draft(did: int, record_id: str) -> None:
    with _db() as c:
        c.execute("UPDATE record_drafts SET status='saved', record_id=? WHERE id=? AND status='saving'", (record_id, did))


def reopen_draft(did: int) -> None:
    """A save that failed: the draft can be saved again."""
    with _db() as c:
        c.execute("UPDATE record_drafts SET status='draft' WHERE id=? AND status='saving'", (did,))


def write_journal(day: str, text: str, lang: str) -> None:
    with _db() as c:
        c.execute("INSERT OR REPLACE INTO journal VALUES (?, ?, ?, ?)", (day, text, lang, time.time()))


def written_at(day: str) -> float | None:
    """When the day's journal was last written (epoch seconds), or None."""
    with _db() as c:
        row = c.execute("SELECT created FROM journal WHERE day=?", (day,)).fetchone()
    return row["created"] if row else None


def journals(n: int = 14) -> list[dict]:
    with _db() as c:
        return [dict(r) for r in c.execute("SELECT day, text, lang, created FROM journal ORDER BY day DESC LIMIT ?", (n,))]


# Weekly summaries: written automatically from the week's chat, daily journals and decision records.
# A week is named by its Monday (New York date).

def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def write_weekly(week: str, text: str, lang: str) -> None:
    with _db() as c:
        c.execute("INSERT OR REPLACE INTO weekly VALUES (?, ?, ?, ?)", (week, text, lang, time.time()))


def weekly(week: str) -> dict | None:
    with _db() as c:
        row = c.execute("SELECT week, text, lang, created FROM weekly WHERE week=?", (week,)).fetchone()
    return dict(row) if row else None


def weeklies(n: int = 12) -> list[dict]:
    with _db() as c:
        return [dict(r) for r in c.execute("SELECT week, text, lang, created FROM weekly ORDER BY week DESC LIMIT ?", (n,))]


def journals_between(first: str, last: str) -> list[dict]:
    with _db() as c:
        return [dict(r) for r in c.execute("SELECT day, text, lang FROM journal WHERE day BETWEEN ? AND ? ORDER BY day",
                                           (first, last))]


def records(folder: Path, first: str = "", last: str = "9999") -> list[dict]:
    """The owner's saved decision records, newest first. Practice records (SYN- tickers) are left out."""
    out = []
    for path in sorted(folder.glob("*.json"), reverse=True):
        try:
            r = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        rec = r.get("record", r) if isinstance(r, dict) else None
        if not isinstance(rec, dict) or str(rec.get("ticker", "")).upper().startswith("SYN-"):
            continue
        day = str(rec.get("decision_date") or "")
        try:
            date.fromisoformat(day)
        except ValueError:
            continue
        if first <= day <= last:
            out.append({k: rec.get(k) for k in ("ticker", "setup", "decision", "decision_date", "rationale", "skip_reason")}
                       | {"record_id": r.get("record_id", path.stem)})
    return out
