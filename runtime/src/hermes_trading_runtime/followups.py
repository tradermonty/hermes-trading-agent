"""Personal follow-up questions carried between weekly reviews (Practice 08, issue #33).

`hermes-trading review followup` keeps questions such as "Did I record why I
passed?" apart from proposed rule changes: they live in their own append-only
log, ``<state>/reviews/followups.jsonl``, and nothing here reads or writes
``rules.jsonl`` or the CTS approved-rule ledger.

Questions come from a saved weekly report (``review weekly --json``, issues
#31 and #32). Each keeps its review id, goal id, review type (``trade`` or
``investment``), question, due date and state. Importing the same report
again, or a later report that asks the same question, adds nothing while the
question is open, so a question is listed once. Trading and investing
questions stay apart even for the same symbol, because the review type is
part of the identity.

A question is closed only by an explicit ``complete``, ``withdraw`` or
``defer`` (which needs a new, later due date and keeps it open). Closed
questions keep their history.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import review
from .review import ReviewError

LOG_NAME = "followups.jsonl"
TYPES = ("trade", "investment")
STATES = ("open", "completed", "withdrawn")
CLOSING = {"complete": "completed", "withdraw": "withdrawn"}
DEFAULT_DUE_DAYS = 7


def log_path(state_dir: Path) -> Path:
    return Path(state_dir) / "reviews" / LOG_NAME


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _events(state_dir: Path) -> list[dict]:
    path = log_path(state_dir)
    if not path.is_file():
        return []
    out = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError as exc:
            raise ReviewError(f"{path}:{n}: not JSON; the follow-up log is append-only, fix the line by hand") from exc
        if not isinstance(event, dict) or not isinstance(event.get("followup_id"), str) \
                or event.get("event") not in ("open", "defer", "complete", "withdraw"):
            raise ReviewError(f"{path}:{n}: not a follow-up event")
        out.append(event)
    return out


def _append(state_dir: Path, events: list[dict]) -> None:
    if not events:
        return
    review.init_reviews(state_dir)
    fd = os.open(log_path(state_dir), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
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
            items[fid] = {k: event.get(k) for k in ("followup_id", "key", "review_id", "review_type", "goal_id",
                                                     "question_id", "question", "evidence_ids", "due",
                                                     "opened_at", "opened_by")}
            items[fid].update(state="open", history=[], deferrals=0, first_due=event.get("due"))
            continue
        item = items.get(fid)
        if item is None:
            raise ReviewError(f"{log_path(state_dir)}: {event['event']} for unknown {fid}")
        item["history"].append({k: event.get(k) for k in ("event", "at", "by", "note", "due") if event.get(k)})
        if event["event"] == "defer":
            item["due"], item["deferrals"] = event["due"], item["deferrals"] + 1
        else:
            item["state"] = CLOSING[event["event"]]
            item["closed_at"] = event.get("at")
    return items


def _key(review_type: str, goal_id: str | None, question_id: str) -> str:
    return f"{review_type}|{goal_id or '-'}|{question_id}"


def _report_sections(report: Any, source: str) -> tuple[str, list[tuple[str, str | None, list[dict]]]]:
    """(review id, [(review type, goal id, questions)]) from a saved `review weekly --json` report."""
    if not isinstance(report, dict) or report.get("format", "").split("/")[0] != "hermes-weekly-review":
        raise ReviewError(f"{source}: not a saved `hermes-trading review weekly --json` report")
    mode, period = report.get("mode"), report.get("period") or {}
    if mode not in ("trade", "investment", "both") or not period.get("from") or not period.get("to"):
        raise ReviewError(f"{source}: report has no mode or period")

    def goal(scope: dict | None) -> str | None:
        ids = (scope or {}).get("goal_ids") or []
        return ids[0] if len(ids) == 1 else (",".join(sorted(ids)) or None)

    qs, scope = report.get("follow_up_questions"), report.get("scope") or {}
    if mode == "both":
        sections = [("trade", goal(scope.get("trade")), (qs or {}).get("trade") or []),
                    ("investment", goal(scope.get("investment")), (qs or {}).get("investment") or [])]
    else:
        sections = [(mode, goal(scope), qs or [])]
    goals_part = "+".join(g for _, g, _ in sections if g) or "all"
    review_id = f"weekly-{mode}-{period['from']}-{period['to']}-{goals_part}"
    for _, _, items in sections:
        if not isinstance(items, list) or any(not isinstance(q, dict) or not isinstance(q.get("id"), str)
                                              or not isinstance(q.get("question"), str) for q in items):
            raise ReviewError(f"{source}: follow_up_questions are not in the weekly report shape")
    return review_id, sections


def import_report(state_dir: Path, report_path: Path, *, by: str, due: str | None = None) -> dict:
    """Open each question of a saved weekly report unless the same question is already open."""
    if review._non_human(by):
        raise ReviewError("--by must name the person who owns these questions (not an agent or model)")
    try:
        report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReviewError(f"{report_path}: unreadable report ({exc.__class__.__name__})") from exc
    review_id, sections = _report_sections(report, Path(report_path).name)
    period_end = date.fromisoformat(report["period"]["to"])
    due = review._iso_date(due, "--due") if due else (period_end + timedelta(days=DEFAULT_DUE_DAYS)).isoformat()
    if due < report["period"]["to"]:
        raise ReviewError(f"--due {due} is before the end of the reviewed period {report['period']['to']}")
    open_by_key = {i["key"]: i["followup_id"] for i in load(state_dir).values() if i["state"] == "open"}
    opened, already = [], []
    now = _now()
    for review_type, goal_id, questions in sections:
        for q in questions:
            key = _key(review_type, goal_id, q["id"])
            if key in open_by_key:
                already.append({"followup_id": open_by_key[key], "question_id": q["id"], "review_type": review_type})
                continue
            fid = f"fu-{now:%Y%m%dT%H%M%S%f}Z-{secrets.token_hex(4)}"
            event = {"event": "open", "followup_id": fid, "key": key, "review_id": review_id,
                     "review_type": review_type, "goal_id": goal_id, "question_id": q["id"],
                     "question": q["question"], "evidence_ids": list(q.get("evidence_ids") or []), "due": due,
                     "opened_at": now.isoformat(timespec="seconds"), "opened_by": by.strip(),
                     "report_sha256": hashlib.sha256(Path(report_path).read_bytes()).hexdigest()}
            open_by_key[key] = fid
            opened.append(event)
    _append(state_dir, opened)
    return {"review_id": review_id, "opened": [e["followup_id"] for e in opened], "already_open": already,
            "due": due}


def act(state_dir: Path, followup_id: str, action: str, *, by: str, note: str | None = None,
        due: str | None = None) -> dict:
    """complete, withdraw or defer (with a new, later due date) one open question."""
    if action not in ("complete", "withdraw", "defer"):
        raise ReviewError(f"action must be complete, withdraw or defer, got {action!r}")
    if review._non_human(by):
        raise ReviewError("--by must name the person deciding this (not an agent or model)")
    item = load(state_dir).get(followup_id)
    if item is None:
        raise ReviewError(f"no follow-up {followup_id} in {log_path(state_dir)}")
    if item["state"] != "open":
        raise ReviewError(f"{followup_id} is already {item['state']}; its history is kept and it cannot change")
    event: dict = {"event": action, "followup_id": followup_id, "by": by.strip(),
                   "at": _now().isoformat(timespec="seconds")}
    if action == "defer":
        if not due:
            raise ReviewError("defer needs --due YYYY-MM-DD, a new due date")
        due = review._iso_date(due, "--due")
        if due <= item["due"]:
            raise ReviewError(f"--due {due} must be later than the current due date {item['due']}")
        event["due"] = due
    elif due:
        raise ReviewError("--due is only for defer")
    if note:
        event["note"] = review._text(note, "--note", required=True)
    _append(state_dir, [event])
    return load(state_dir)[followup_id]


def listing(state_dir: Path, on: str, *, review_type: str | None = None, goal_id: str | None = None,
            include_closed: bool = False) -> dict:
    """Open questions split into due (due on or before `on`) and carried (opened earlier, due later)."""
    on = review._iso_date(on, "--on")
    items = [i for i in load(state_dir).values()
             if (review_type is None or i["review_type"] == review_type)
             and (goal_id is None or i["goal_id"] == goal_id)]
    open_items = [i for i in items if i["state"] == "open"]
    due = [i for i in open_items if i["due"] <= on]
    later = [i for i in open_items if i["due"] > on]
    closed = [i for i in items if i["state"] != "open"] if include_closed else []
    return {"on": on, "due": due, "not_yet_due": later, "closed": closed,
            "counts": {"open": len(open_items), "due": len(due), "not_yet_due": len(later),
                       "closed": sum(1 for i in items if i["state"] != "open")},
            "source": str(log_path(state_dir)),
            "note": "Personal review questions only; rule candidates live in `review rules` and are not changed here."}


def carried_for_report(state_dir: Path, period_end: str, review_types: tuple[str, ...],
                       goal_ids: list[str] | None = None) -> list[dict]:
    """Open questions to show in a weekly report (read only), limited to the report's goals when it has any."""
    if not log_path(state_dir).is_file():
        return []
    return [{k: i[k] for k in ("followup_id", "review_id", "review_type", "goal_id", "question", "due", "deferrals")}
            | {"due_now": i["due"] <= period_end}
            for i in load(state_dir).values() if i["state"] == "open" and i["review_type"] in review_types
            and (not goal_ids or i["goal_id"] in goal_ids)]


def render(data: dict) -> str:
    lines = [f"# Follow-up questions on {data['on']}", f"Open {data['counts']['open']}: due {data['counts']['due']}, "
             f"not yet due {data['counts']['not_yet_due']}; closed {data['counts']['closed']}.", ""]
    for title, rows in (("Due", data["due"]), ("Not yet due", data["not_yet_due"]), ("Closed", data["closed"])):
        if not rows:
            continue
        lines.append(f"## {title}")
        for i in rows:
            extra = f"; deferred {i['deferrals']}x" if i["deferrals"] else ""
            lines.append(f"- {i['followup_id']} [{i['review_type']}{' / ' + i['goal_id'] if i['goal_id'] else ''}] "
                         f"{i['question']} (due {i['due']}{extra}; from {i['review_id']}"
                         + (f"; {i['state']}" if i["state"] != "open" else "") + ")")
        lines.append("")
    lines.append(data["note"])
    return "\n".join(lines) + "\n"
