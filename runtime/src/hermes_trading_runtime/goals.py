"""Local review goals (Practice 06, issue #30): long-term and swing purposes kept apart.

A ticker can serve two purposes, so goals are never inferred from a ticker.
The operator keeps two files under the state dir::

    goals/goals.yaml    goal definitions, edited by hand (optional)
    goals/links.jsonl   append-only record-to-goal events, written by `goal link` / `goal unlink`

Decision records stay write-once: a link is a separate event, so linking or
relinking never rewrites a record. A record superseded by a correction passes
its goal on to the current record of the chain, unless a later event links
or unlinks that chain. Each current record belongs to at most one goal, so
per-goal counts plus the unclassified count add up to the total.

Without ``goals.yaml`` nothing changes: every record is unclassified and the
weekly views behave as before. A goal carries no allocation of its own; the
investment view computes weights only from the portfolio file it is given.
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from datetime import date, datetime, timezone
from pathlib import Path

import yaml

from . import review
from .review import ReviewError

GOALS_DIR = "goals"
GOALS_FILE = "goals.yaml"
LINKS_FILE = "links.jsonl"
GOAL_FIELDS = ("goal_id", "name", "kind", "cadence", "objective", "status", "retired_on")
KINDS = ("long_term", "swing", "other")
CADENCES = ("weekly", "monthly", "quarterly")
STATUSES = ("active", "retired")
_GOAL_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


def goals_path(state_dir: Path) -> Path:
    return Path(state_dir) / GOALS_DIR / GOALS_FILE


def links_path(state_dir: Path) -> Path:
    return Path(state_dir) / GOALS_DIR / LINKS_FILE


def load_goals(state_dir: Path) -> dict[str, dict] | None:
    """Goal definitions by id, in file order; None when there is no goals file."""
    path = goals_path(state_dir)
    if not path.is_file():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ReviewError(f"{path}: unreadable goals file ({exc.__class__.__name__})") from exc
    if not isinstance(data, dict) or set(data) - {"goals"} or not isinstance(data.get("goals"), list):
        raise ReviewError(f"{path}: expected a mapping with one key, goals (a list)")
    goals: dict[str, dict] = {}
    for n, item in enumerate(data["goals"], start=1):
        where = f"{path.name} goals[{n}]"
        if not isinstance(item, dict):
            raise ReviewError(f"{where}: expected a mapping")
        unknown = sorted(set(item) - set(GOAL_FIELDS))
        if unknown:
            raise ReviewError(f"{where}: unknown keys {', '.join(unknown)}")
        gid = item.get("goal_id")
        if not isinstance(gid, str) or not _GOAL_ID.match(gid):
            raise ReviewError(f"{where}: goal_id must be lowercase letters, digits and dashes, got {gid!r}")
        if gid in goals:
            raise ReviewError(f"{where}: goal {gid} listed twice")
        status = item.get("status", "active")
        if status not in STATUSES:
            raise ReviewError(f"{where}: status must be one of {', '.join(STATUSES)}")
        for key, allowed in (("kind", KINDS), ("cadence", CADENCES)):
            if item.get(key) is not None and item[key] not in allowed:
                raise ReviewError(f"{where}: {key} must be one of {', '.join(allowed)}")
        retired_on = item.get("retired_on")
        if retired_on is not None:
            retired_on = review._iso_date(retired_on.isoformat() if isinstance(retired_on, date) else retired_on,
                                          f"{where}.retired_on")
        goals[gid] = {
            "goal_id": gid,
            "name": review._text(item.get("name"), f"{where}.name", required=False) or gid,
            "kind": item.get("kind"),
            "cadence": item.get("cadence"),
            "objective": review._text(item.get("objective"), f"{where}.objective", required=False),
            "status": status,
            "retired_on": retired_on,
        }
    return goals


def _events(state_dir: Path) -> list[dict]:
    path = links_path(state_dir)
    if not path.is_file():
        return []
    events = []
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    for n, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError as exc:
            if n == len(lines) and not text.endswith("\n"):
                continue  # a torn final write (no newline): never completed, so not an event
            raise ReviewError(f"{path}:{n}: not JSON; the link log is append-only, fix the line by hand") from exc
        if not isinstance(event, dict) or event.get("event") not in ("link", "unlink") \
                or not isinstance(event.get("record_id"), str):
            raise ReviewError(f"{path}:{n}: not a link event")
        events.append(event)
    return events


_LOAD: dict = {}


def record_goals(state_dir: Path, records: Iterable[dict] | None = None,
                 goal_defs: dict[str, dict] | None = _LOAD) -> dict[str, str | None]:
    """Current record id -> goal id (None = unclassified), following supersedes chains.

    Without a goals file the link log is not read and every record is
    unclassified. A link to a goal no longer defined counts as unclassified
    (see ``undefined_links``).
    """
    from .review_broker import _head_map

    records = list(records) if records is not None else review._all_records(state_dir)[0]
    if goal_defs is _LOAD:
        goal_defs = load_goals(state_dir)
    heads = _head_map(records)
    out: dict[str, str | None] = {head: None for head in heads.values()}
    if goal_defs is None:
        return out
    for head, gid in _raw_links(state_dir, heads).items():
        out[head] = gid if gid in goal_defs else None
    return out


def _raw_links(state_dir: Path, heads: dict[str, str]) -> dict[str, str | None]:
    raw: dict[str, str | None] = {}
    for event in _events(state_dir):
        head = heads.get(event["record_id"])
        if head is not None:
            raw[head] = event.get("goal_id") if event["event"] == "link" else None
    return raw


def undefined_links(state_dir: Path, records: list[dict], goal_defs: dict[str, dict] | None) -> list[str]:
    """Goal ids that current records are linked to but goals.yaml no longer defines."""
    from .review_broker import _head_map

    if goal_defs is None:
        return []
    return sorted({g for g in _raw_links(state_dir, _head_map(records)).values() if g and g not in goal_defs})


def resolve(state_dir: Path, goal_ids: list[str] | None) -> tuple[dict[str, dict] | None, list[str]]:
    """(goal definitions, the selected ids). Unknown ids are refused; retired ones stay selectable."""
    goals = load_goals(state_dir)
    if not goal_ids:
        return goals, []
    if goals is None:
        raise ReviewError(f"--goal needs a goals file at {goals_path(state_dir)}")
    unknown = sorted(set(goal_ids) - set(goals))
    if unknown:
        raise ReviewError(f"unknown goal: {', '.join(unknown)} (defined: {', '.join(goals) or 'none'})")
    return goals, sorted(set(goal_ids))


def _append(state_dir: Path, event: dict) -> None:
    path = links_path(state_dir)
    review._mkdir_private(path.parent)
    if path.is_file():
        raw = path.read_bytes()
        if raw and not raw.endswith(b"\n"):
            # A torn final write never completed an event: drop that fragment so this event stays readable.
            with open(path, "r+b") as fh:
                fh.truncate(raw.rfind(b"\n") + 1)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, sort_keys=True) + "\n")


def link(state_dir: Path, record_id: str, goal_id: str | None, *, by: str, note: str | None = None) -> dict:
    """Append a link (goal_id) or unlink (None) event for a record. Never touches the record."""
    if review._non_human(by):
        raise ReviewError("--by must name the person deciding this (not an agent or model)")
    review.load_record(state_dir, record_id)  # refuses unknown ids
    from .review_broker import _head_map

    head = _head_map(review._all_records(state_dir)[0]).get(record_id, record_id)
    if goal_id is not None:
        goals = load_goals(state_dir)
        if goals is None or goal_id not in goals:
            raise ReviewError(f"unknown goal {goal_id!r}; define it in {goals_path(state_dir)} first")
        if goals[goal_id]["status"] == "retired":
            raise ReviewError(f"goal {goal_id} is retired; link new records to an active goal")
    event = {"event": "link" if goal_id else "unlink", "record_id": record_id, "goal_id": goal_id,
             "by": by.strip(), "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if note:
        event["note"] = note
    _append(state_dir, event)
    # A link on a superseded id applies to the current record of its chain.
    return {**event, "applies_to": head}


def breakdown(goal_of: dict[str, str | None], record_ids: Iterable[str]) -> dict:
    """Per-goal counts plus unclassified for a set of current records; they add up to the total."""
    ids = sorted(set(record_ids))
    by_goal: dict[str, int] = {}
    unclassified = 0
    for rid in ids:
        gid = goal_of.get(rid)
        if gid is None:
            unclassified += 1
        else:
            by_goal[gid] = by_goal.get(gid, 0) + 1
    return {"total": len(ids), "by_goal": dict(sorted(by_goal.items())), "unclassified": unclassified}


def goal_summary(goals: dict[str, dict] | None, ids: Iterable[str]) -> list[dict]:
    return [{k: goals[g][k] for k in ("goal_id", "name", "kind", "cadence", "status", "retired_on")}
            for g in ids if goals and g in goals]
