"""Personal follow-up questions carried between weekly reviews (Practice 08, issue #33).

`hermes-trading review followup` keeps questions such as "Did I record why I
passed?" apart from proposed rule changes: they live in their own append-only
log, ``<state>/reviews/followups.jsonl``, and nothing here reads or writes
``rules.jsonl`` or the CTS approved-rule ledger.

Questions come from a saved weekly report (``review weekly --json``, issues
#31 and #32). Each keeps its review id, goal ids, review type (``trade`` or
``investment``), question, due date and state. A question's identity is its
review type, goal scope and question id: while it is open, importing the same
report again or a later report that asks it again adds nothing (a ``seen``
event keeps the latest wording), so it is listed once. A question closed in a
review is not reopened by replaying that review's report; a later review may
ask it again as a new question. Trading and investing questions stay apart
even for the same symbol, because the review type is part of the identity.

Only an explicit ``complete``, ``withdraw`` or ``defer`` (with a new, later
due date) changes a question; closed questions keep their history.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from . import review
from .review import NEW_YORK, ReviewError

LOG_NAME = "followups.jsonl"
TYPES = ("trade", "investment")
CLOSING = {"complete": "completed", "withdraw": "withdrawn"}
EVENTS = ("open", "seen", "defer", "complete", "withdraw")
DEFAULT_DUE_DAYS = 7


def log_path(state_dir: Path) -> Path:
    return Path(state_dir) / "reviews" / LOG_NAME


def today_new_york() -> str:
    return datetime.now(ZoneInfo(NEW_YORK)).date().isoformat()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _events(state_dir: Path) -> list[dict]:
    path = log_path(state_dir)
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    out = []
    for n, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError as exc:
            if n == len(lines) and not text.endswith("\n"):
                continue  # a torn final write never completed an event
            raise ReviewError(f"{path}:{n}: not JSON; the follow-up log is append-only, fix the line by hand") from exc
        if not isinstance(event, dict) or not isinstance(event.get("followup_id"), str) \
                or event.get("event") not in EVENTS:
            raise ReviewError(f"{path}:{n}: not a follow-up event")
        out.append(event)
    return out


@contextmanager
def _locked(state_dir: Path) -> Iterator[None]:
    """Serialize read-decide-append so two commands cannot act on the same state at once."""
    review.init_reviews(state_dir)
    fd = os.open(Path(state_dir) / "reviews" / ".followups.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _append(state_dir: Path, events: list[dict]) -> None:
    if not events:
        return
    path = log_path(state_dir)
    if path.is_file():
        raw = path.read_bytes()
        if raw and not raw.endswith(b"\n"):
            with open(path, "r+b") as fh:  # drop a torn final write so new events stay readable
                fh.truncate(raw.rfind(b"\n") + 1)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write("".join(json.dumps(e, sort_keys=True) + "\n" for e in events))


def load(state_dir: Path) -> dict[str, dict]:
    """Follow-ups by id with their current state and full history, in opening order."""
    items: dict[str, dict] = {}
    for event in _events(state_dir):
        fid = event["followup_id"]
        if event["event"] == "open":
            if fid in items:
                raise ReviewError(f"{log_path(state_dir)}: {fid} opened twice")
            items[fid] = {k: event.get(k) for k in ("followup_id", "key", "review_id", "review_type", "question_id",
                                                     "question", "evidence_ids", "due", "opened_at", "opened_by")}
            items[fid]["goal_ids"] = list(event.get("goal_ids") or [])
            items[fid].update(state="open", history=[], deferrals=0, first_due=event.get("due"),
                              last_review_id=event.get("review_id"), closed_in=None)
            continue
        item = items.get(fid)
        if item is None:
            raise ReviewError(f"{log_path(state_dir)}: {event['event']} for unknown {fid}")
        if event["event"] == "seen":
            item.update(question=event.get("question", item["question"]),
                        evidence_ids=event.get("evidence_ids", item["evidence_ids"]),
                        last_review_id=event.get("review_id", item["last_review_id"]))
            continue
        item["history"].append({k: event.get(k) for k in ("event", "at", "by", "note", "due") if event.get(k)})
        if event["event"] == "defer":
            item["due"], item["deferrals"] = event["due"], item["deferrals"] + 1
        else:
            item["state"] = CLOSING[event["event"]]
            item["closed_at"] = event.get("at")
            item["closed_in"] = item["last_review_id"]
    return items


def _key(review_type: str, goal_ids: list[str], question_id: str) -> str:
    return f"{review_type}|{','.join(goal_ids) or '-'}|{question_id}"


def _goal_ids(scope: Any) -> list[str]:
    ids = scope.get("goal_ids") if isinstance(scope, dict) else None
    return sorted({g for g in ids if isinstance(g, str)}) if isinstance(ids, list) else []


def _report_sections(report: Any, source: str) -> tuple[str, str, list[tuple[str, list[str], list[dict]]]]:
    """(review id, period end, [(review type, goal ids, questions)]) from a saved weekly report."""
    fmt = report.get("format") if isinstance(report, dict) else None
    if not isinstance(fmt, str) or fmt.split("/")[0] != "hermes-weekly-review":
        raise ReviewError(f"{source}: not a saved `hermes-trading review weekly --json` report")
    mode, period = report.get("mode"), report.get("period")
    if mode not in ("trade", "investment", "both") or not isinstance(period, dict):
        raise ReviewError(f"{source}: report has no mode or period")
    first = review._iso_date(period.get("from"), "period.from")
    last = review._iso_date(period.get("to"), "period.to")
    qs, scope = report.get("follow_up_questions"), report.get("scope")
    scope = scope if isinstance(scope, dict) else {}
    if mode == "both":
        qs = qs if isinstance(qs, dict) else {}
        sections = [("trade", _goal_ids(scope.get("trade")), qs.get("trade") or []),
                    ("investment", _goal_ids(scope.get("investment")), qs.get("investment") or [])]
    else:
        sections = [(mode, _goal_ids(scope), qs or [])]
    for _, _, items in sections:
        if not isinstance(items, list) or any(not isinstance(q, dict) or not isinstance(q.get("id"), str)
                                              or not isinstance(q.get("question"), str) for q in items):
            raise ReviewError(f"{source}: follow_up_questions are not in the weekly report shape")
    goals_part = "+".join(",".join(g) for _, g, _ in sections if g) or "all"
    return f"weekly-{mode}-{first}-{last}-{goals_part}", last, sections


def import_report(state_dir: Path, report_path: Path, *, by: str, due: str | None = None) -> dict:
    """Open each question of a saved weekly report unless it is open, or was closed in this same review."""
    if review._non_human(by):
        raise ReviewError("--by must name the person who owns these questions (not an agent or model)")
    try:
        raw = Path(report_path).read_bytes()
        report = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ReviewError(f"{report_path}: unreadable report ({exc.__class__.__name__})") from exc
    review_id, last, sections = _report_sections(report, Path(report_path).name)
    due = review._iso_date(due, "--due") if due else (date.fromisoformat(last) + timedelta(days=DEFAULT_DUE_DAYS)).isoformat()
    if due < last:
        raise ReviewError(f"--due {due} is before the end of the reviewed period {last}")
    digest = hashlib.sha256(raw).hexdigest()
    with _locked(state_dir):
        items = load(state_dir)
        open_by_key = {i["key"]: i for i in items.values() if i["state"] == "open"}
        closed_here = {i["key"]: i for i in items.values() if i["state"] != "open" and i["closed_in"] == review_id}
        events, opened, already, closed = [], [], [], []
        now = _now()
        for review_type, goal_ids, questions in sections:
            for q in questions:
                key = _key(review_type, goal_ids, q["id"])
                evidence = [str(e) for e in q.get("evidence_ids") or []]
                if key in open_by_key:
                    item = open_by_key[key]
                    changed = item["question"] != q["question"] or item["evidence_ids"] != evidence
                    if changed or item["last_review_id"] != review_id:
                        events.append({"event": "seen", "followup_id": item["followup_id"], "review_id": review_id,
                                       "question": q["question"], "evidence_ids": evidence,
                                       "at": now.isoformat(timespec="seconds"), "report_sha256": digest})
                        item.update(question=q["question"], evidence_ids=evidence, last_review_id=review_id)
                    already.append({"followup_id": item["followup_id"], "question_id": q["id"],
                                    "review_type": review_type, "text_changed": changed})
                    continue
                if key in closed_here:
                    closed.append({"followup_id": closed_here[key]["followup_id"], "question_id": q["id"],
                                   "state": closed_here[key]["state"]})
                    continue
                fid = f"fu-{now:%Y%m%dT%H%M%S%f}Z-{secrets.token_hex(4)}"
                event = {"event": "open", "followup_id": fid, "key": key, "review_id": review_id,
                         "review_type": review_type, "goal_ids": goal_ids, "question_id": q["id"],
                         "question": q["question"], "evidence_ids": evidence, "due": due,
                         "opened_at": now.isoformat(timespec="seconds"), "opened_by": by.strip(),
                         "report_sha256": digest}
                open_by_key[key] = {**event, "last_review_id": review_id}
                events.append(event)
                opened.append(fid)
        _append(state_dir, events)
    return {"review_id": review_id, "opened": opened, "already_open": already, "closed_in_this_review": closed,
            "due": due}


def check_action(state_dir: Path, followup_id: str, action: str, *, by: str, due: str | None = None) -> dict:
    """Validate an action without writing; returns the item. Run before asking for confirmation."""
    if action not in ("complete", "withdraw", "defer"):
        raise ReviewError(f"action must be complete, withdraw or defer, got {action!r}")
    if review._non_human(by):
        raise ReviewError("--by must name the person deciding this (not an agent or model)")
    item = load(state_dir).get(followup_id)
    if item is None:
        raise ReviewError(f"no follow-up {followup_id} in {log_path(state_dir)}")
    if item["state"] != "open":
        raise ReviewError(f"{followup_id} is already {item['state']}; its history is kept and it cannot change")
    if action == "defer":
        if not due:
            raise ReviewError("defer needs --due YYYY-MM-DD, a new due date")
        if review._iso_date(due, "--due") <= item["due"]:
            raise ReviewError(f"--due {due} must be later than the current due date {item['due']}")
    elif due:
        raise ReviewError("--due is only for defer")
    return item


def act(state_dir: Path, followup_id: str, action: str, *, by: str, note: str | None = None,
        due: str | None = None) -> dict:
    """complete, withdraw or defer (with a new, later due date) one open question."""
    with _locked(state_dir):
        check_action(state_dir, followup_id, action, by=by, due=due)  # re-checked under the lock
        event: dict = {"event": action, "followup_id": followup_id, "by": by.strip(),
                       "at": _now().isoformat(timespec="seconds")}
        if action == "defer":
            event["due"] = review._iso_date(due, "--due")
        if note:
            event["note"] = review._text(note, "--note", required=True)
        _append(state_dir, [event])
        return load(state_dir)[followup_id]


def _goal_match(item_goals: list[str], wanted: list[str] | None) -> bool:
    return not wanted or bool(set(item_goals) & set(wanted))


def listing(state_dir: Path, on: str, *, review_type: str | None = None, goal_id: str | None = None,
            include_closed: bool = False) -> dict:
    """Open questions split into due (due on or before `on`) and not yet due."""
    on = review._iso_date(on, "--on")
    items = [i for i in load(state_dir).values()
             if (review_type is None or i["review_type"] == review_type)
             and _goal_match(i["goal_ids"], [goal_id] if goal_id else None)]
    open_items = [i for i in items if i["state"] == "open"]
    due = [i for i in open_items if i["due"] <= on]
    later = [i for i in open_items if i["due"] > on]
    closed = [i for i in items if i["state"] != "open"] if include_closed else []
    return {"on": on, "due": due, "not_yet_due": later, "closed": closed,
            "counts": {"open": len(open_items), "due": len(due), "not_yet_due": len(later),
                       "closed": sum(1 for i in items if i["state"] != "open")},
            "source": str(log_path(state_dir)),
            "note": "Personal review questions only; rule candidates live in `review rules` and are not changed here."}


def carried_for_report(state_dir: Path, period_end: str, goals_by_type: dict[str, list[str]]) -> dict:
    """Open questions for a weekly report (read only). An unreadable log degrades to a warning."""
    try:
        if not log_path(state_dir).is_file():
            return {"items": [], "warning": None}
        items = load(state_dir)
    except (ReviewError, OSError) as exc:
        return {"items": [], "warning": f"follow-up log not read: {exc}"}
    rows = [{k: i[k] for k in ("followup_id", "review_id", "review_type", "goal_ids", "question", "due", "deferrals")}
            | {"due_by_period_end": i["due"] <= period_end}
            for i in items.values() if i["state"] == "open" and i["review_type"] in goals_by_type
            and _goal_match(i["goal_ids"], goals_by_type[i["review_type"]])]
    return {"items": rows, "warning": None}


def render(data: dict) -> str:
    lines = [f"# Follow-up questions on {data['on']}", f"Open {data['counts']['open']}: due {data['counts']['due']}, "
             f"not yet due {data['counts']['not_yet_due']}; closed {data['counts']['closed']}.", ""]
    for title, rows in (("Due", data["due"]), ("Not yet due", data["not_yet_due"]), ("Closed", data["closed"])):
        if not rows:
            continue
        lines.append(f"## {title}")
        for i in rows:
            extra = f"; deferred {i['deferrals']}x" if i["deferrals"] else ""
            goals = f" / {','.join(i['goal_ids'])}" if i["goal_ids"] else ""
            lines.append(f"- {i['followup_id']} [{i['review_type']}{goals}] {i['question']} (due {i['due']}{extra}; "
                         f"from {i['review_id']}" + (f"; {i['state']}" if i["state"] != "open" else "") + ")")
        lines.append("")
    lines.append(data["note"])
    return "\n".join(lines) + "\n"
