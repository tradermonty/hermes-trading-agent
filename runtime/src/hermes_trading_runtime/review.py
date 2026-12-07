"""Manual decision review (HERMES-06a): one record -> review -> next small experiment.

Works without API keys, broker access, market data or VCP. The operator
writes a decision record (or drafts one from a saved trade ticket); the
runtime stores it write-once under ``<state>/reviews/``, builds a review
from it, and registers the next small experiment as a *proposed* rule
candidate. Only an explicit human command moves a candidate to ``trial``,
``adopted`` or ``rejected``; nothing here writes the claude-trading-skills
(CTS) approved-rule ledger, trader memory or a broker.

Layout under the state dir::

    reviews/records/<record_id>.json   decision records, never rewritten
    reviews/reviews/<review_id>.json   review output (+ .md)
    reviews/rules.jsonl                append-only rule candidate events
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from .state import init_state

NEW_YORK = "America/New_York"
SCHEMA_VERSION = 1

DECISIONS = ("enter", "wait", "pass")
EVALUABILITY = ("assessable", "not_assessable", "data_issue", "expired")
OUTCOME_STATUSES = ("open", "closed", "not_taken", "unknown")
SOURCES = ("manual", "ticket", "journal")
ROOT_CAUSES = ("thesis", "execution", "environment", "randomness", "undetermined")
RULE_STATUSES = ("proposed", "trial", "adopted", "rejected")
PROPOSERS = ("human", "llm")
# Allowed moves. adopted and rejected are final in Hermes: change an adopted
# rule through the CTS approved-rule ledger, and propose a new candidate
# instead of reviving a rejected one.
RULE_TRANSITIONS = {
    "proposed": ("trial", "adopted", "rejected"),
    "trial": ("adopted", "rejected"),
    "adopted": (),
    "rejected": (),
}
# decided_by names that identify a model or an automated run, not a person.
NON_HUMAN_DECIDERS = frozenset({
    "llm", "model", "assistant", "ai", "hermes", "auto", "automation", "cron", "bot", "agent", "system",
    "claude", "gpt", "chatgpt", "gemini", "openai", "anthropic", "copilot", "codex",
})
# Also refused anywhere inside the name (e.g. "gpt5", "claude-opus").
NON_HUMAN_SUBSTRINGS = ("claude", "gpt", "gemini", "openai", "anthropic", "llm", "hermes", "copilot")
EXPERIMENT_DAYS = 14

RECORD_FIELDS = (
    "ticker",
    "setup",
    "decision_date",
    "decision",
    "evaluability",
    "alerted",
    "rationale",
    "skip_reason",
    "evidence_as_of",
    "evidence_ref",
    "outcome",
    "next_hypothesis",
    "supersedes",
    "source",
    "source_ref",
)
_OUTCOME_FIELDS = ("status", "result_r", "notes")

_RECORD_ID = re.compile(r"^rec-\d{8}T\d{12}Z-[0-9a-f]{8}$")
_RULE_ID = re.compile(r"^rule-\d{8}T\d{12}Z-[0-9a-f]{8}$")


class ReviewError(ValueError):
    """A record, review or rule operation was refused."""


# --- helpers -----------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{_now().strftime('%Y%m%dT%H%M%S%fZ')}-{secrets.token_hex(4)}"


def _canonical(data: dict) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _content_hash(record: dict) -> str:
    body = {k: v for k, v in record.items() if k != "content_sha256"}
    return hashlib.sha256(_canonical(body)).hexdigest()


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _mkdir_private(path: Path) -> None:
    if path.exists():
        if not path.is_dir():
            raise ReviewError(f"{path} exists and is not a directory")
        return
    path.mkdir(mode=0o700)
    os.chmod(path, 0o700)


def init_reviews(state_dir: Path) -> Path:
    init_state(state_dir)
    root = state_dir / "reviews"
    for path in (root, root / "records", root / "reviews"):
        _mkdir_private(path)
    return root


def _write_new(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())


def _text(value: Any, name: str, *, required: bool) -> str | None:
    if value is None:
        if required:
            raise ReviewError(f"{name} is required")
        return None
    if not isinstance(value, str):
        raise ReviewError(f"{name} must be text, got {type(value).__name__}")
    value = value.strip()
    if not value:
        if required:
            raise ReviewError(f"{name} is required and cannot be blank")
        return None
    return value


def _choice(value: Any, name: str, choices: tuple[str, ...]) -> str:
    if value not in choices:
        raise ReviewError(f"{name} must be one of {', '.join(choices)}; got {value!r}")
    return value


def _iso_date(value: Any, name: str) -> str:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if not isinstance(value, str):
        raise ReviewError(f"{name} must be a YYYY-MM-DD date, got {value!r}")
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError as exc:
        raise ReviewError(f"{name} must be a YYYY-MM-DD date, got {value!r}") from exc


def _aware_time(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError as exc:
            raise ReviewError(f"{name} must be an ISO 8601 time, got {value!r}") from exc
    else:
        raise ReviewError(f"{name} must be an ISO 8601 time, got {value!r}")
    if parsed.tzinfo is None:
        raise ReviewError(f"{name} {value!r} has no UTC offset; write e.g. 2026-12-04T09:45:00-05:00")
    return parsed.isoformat()


# --- records -----------------------------------------------------------------


def validate_record(data: Any, source: str | None = None) -> dict:
    """Check an operator-written record and return its normalized form.

    Unknown keys are refused, which also keeps account numbers and other
    identifiers out of records that were never meant to hold them.
    """
    if not isinstance(data, dict):
        raise ReviewError("a record must be a mapping")
    unknown = sorted(set(data) - set(RECORD_FIELDS))
    if unknown:
        raise ReviewError(f"unknown field(s): {', '.join(unknown)}; allowed: {', '.join(RECORD_FIELDS)}")

    decision = _choice(data.get("decision"), "decision", DECISIONS)
    alerted = data.get("alerted", False)
    if not isinstance(alerted, bool):
        raise ReviewError(f"alerted must be true or false, got {alerted!r}")

    outcome_in = data.get("outcome") or {"status": "unknown"}
    if not isinstance(outcome_in, dict):
        raise ReviewError("outcome must be a mapping")
    extra = sorted(set(outcome_in) - set(_OUTCOME_FIELDS))
    if extra:
        raise ReviewError(f"outcome: unknown field(s): {', '.join(extra)}")
    result_r = outcome_in.get("result_r")
    if result_r is not None and (
        isinstance(result_r, bool) or not isinstance(result_r, (int, float)) or not math.isfinite(result_r)
    ):
        raise ReviewError(f"outcome.result_r must be a finite number or null, got {result_r!r}")
    outcome = {
        "status": _choice(outcome_in.get("status", "unknown"), "outcome.status", OUTCOME_STATUSES),
        "result_r": float(result_r) if result_r is not None else None,
        "notes": _text(outcome_in.get("notes"), "outcome.notes", required=False),
    }
    # The decision and the outcome have to describe the same trade.
    if decision == "enter" and outcome["status"] == "not_taken":
        raise ReviewError("outcome.status not_taken contradicts decision enter")
    if decision != "enter" and outcome["status"] in ("open", "closed"):
        raise ReviewError(f"outcome.status {outcome['status']} contradicts decision {decision}; "
                          "a later entry is a new record")
    if outcome["result_r"] is not None and outcome["status"] != "closed":
        raise ReviewError("outcome.result_r is only for a closed trade")

    supersedes = data.get("supersedes")
    if supersedes is not None and (not isinstance(supersedes, str) or not _RECORD_ID.match(supersedes)):
        raise ReviewError(f"supersedes must be a record id like rec-YYYYMMDDTHHMMSSffffffZ-xxxxxxxx, got {supersedes!r}")

    return {
        "ticker": _text(data.get("ticker"), "ticker", required=True),
        "setup": _text(data.get("setup"), "setup", required=True),
        "decision_date": _iso_date(data.get("decision_date"), "decision_date"),
        "decision": decision,
        "evaluability": _choice(data.get("evaluability"), "evaluability", EVALUABILITY),
        "alerted": alerted,
        "rationale": _text(data.get("rationale"), "rationale", required=True),
        # Why the trade was not taken (now, or at all).
        "skip_reason": _text(data.get("skip_reason"), "skip_reason", required=decision != "enter"),
        "evidence_as_of": _aware_time(data.get("evidence_as_of"), "evidence_as_of"),
        "evidence_ref": _text(data.get("evidence_ref"), "evidence_ref", required=False),
        "outcome": outcome,
        "next_hypothesis": _text(data.get("next_hypothesis"), "next_hypothesis", required=False),
        "supersedes": supersedes,
        "source": _choice(data.get("source") or source or "manual", "source", SOURCES),
        "source_ref": _text(data.get("source_ref"), "source_ref", required=False),
    }


@dataclass(frozen=True)
class SavedRecord:
    record_id: str
    path: Path


def _records_dir(state_dir: Path) -> Path:
    return state_dir / "reviews" / "records"


def save_record(state_dir: Path, record: dict) -> SavedRecord:
    init_reviews(state_dir)
    target = record.get("supersedes")
    if target:
        if not _record_path(state_dir, target).is_file():
            raise ReviewError(f"supersedes: no record {target} in {_records_dir(state_dir)}")
        load_record(state_dir, target)  # the record being corrected must itself be intact
        by = _superseded_by(state_dir).get(target)
        if by:
            raise ReviewError(f"supersedes: {target} is already superseded by {by}; supersede {by} instead")
    record_id = _new_id("rec")
    body = {
        "schema_version": SCHEMA_VERSION,
        "record_id": record_id,
        "recorded_at": _now().isoformat(),
        **record,
    }
    body["content_sha256"] = _content_hash(body)
    path = _records_dir(state_dir) / f"{record_id}.json"
    _write_new(path, json.dumps(body, indent=2, ensure_ascii=False) + "\n")
    return SavedRecord(record_id=record_id, path=path)


def _record_path(state_dir: Path, record_id: str) -> Path:
    if not isinstance(record_id, str) or not _RECORD_ID.match(record_id):
        raise ReviewError(f"not a record id: {record_id!r}")
    return _records_dir(state_dir) / f"{record_id}.json"


def _read_record(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReviewError(f"{path}: unreadable ({exc.__class__.__name__})") from exc
    if not isinstance(data, dict) or data.get("content_sha256") != _content_hash(data):
        raise ReviewError(f"{path}: content changed after it was recorded (content_sha256 mismatch); "
                          "save a correction as a new record with `supersedes` instead")
    if data.get("record_id") != path.stem:
        raise ReviewError(f"{path}: file name does not match record_id {data.get('record_id')!r} "
                          "(copied or renamed record)")
    return data


def _superseded_by(state_dir: Path) -> dict[str, str]:
    """Map of superseded record id -> the record that supersedes it."""
    out: dict[str, str] = {}
    for record in _all_records(state_dir)[0]:
        if record.get("supersedes"):
            out.setdefault(record["supersedes"], record["record_id"])
    return out


def load_record(state_dir: Path, record_id: str) -> dict:
    path = _record_path(state_dir, record_id)
    if not path.is_file():
        raise ReviewError(f"no record {record_id} in {_records_dir(state_dir)}")
    return _read_record(path)


def template(source_ref: str | None = None) -> dict:
    blank: dict[str, Any] = {name: None for name in RECORD_FIELDS}
    blank.update(alerted=False, source="manual",
                 outcome={"status": "unknown", "result_r": None, "notes": None})
    if source_ref:
        blank["source_ref"] = source_ref
    return blank


_TICKET_DECISIONS = {"APPROVED": "enter", "REJECTED": "pass", "EXPIRED": "wait"}


def template_from_ticket(path: Path) -> dict:
    """Draft a record from a saved Hermes trade ticket (TICKET-009/010).

    Copies what the ticket states and leaves the rest for the operator:
    evaluability, outcome and the next hypothesis are never guessed.
    """
    try:
        ticket = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ReviewError(f"{path}: unreadable ticket ({exc.__class__.__name__})") from exc
    if not isinstance(ticket, dict) or not isinstance(ticket.get("candidate"), dict):
        raise ReviewError(f"{path}: not a trade ticket (no candidate block)")
    status = ticket.get("status")
    if status not in _TICKET_DECISIONS:
        raise ReviewError(f"{path}: ticket status {status!r} has no decision yet; "
                          "review APPROVED, REJECTED or EXPIRED tickets")
    candidate = ticket["candidate"]
    approval = ticket.get("approval") if isinstance(ticket.get("approval"), dict) else {}
    if status == "APPROVED" and approval.get("approved") is not True:
        raise ReviewError(f"{path}: status APPROVED but approval.approved is not true; "
                          "fix the ticket (schemas/trade-ticket.schema.json) first")
    decided = approval.get("decided_at") or ticket.get("created_at")
    decision_date = None
    if decided:
        try:
            when = decided if isinstance(decided, datetime) else datetime.fromisoformat(str(decided))
            if when.tzinfo is not None:
                decision_date = when.astimezone(ZoneInfo(NEW_YORK)).date().isoformat()
        except ValueError:
            decision_date = None
    # Only the file name: a full path often holds a personal directory.
    draft = template(source_ref=path.name)
    draft.update(
        source="ticket",
        ticker=candidate.get("ticker"),
        setup=candidate.get("setup"),
        decision=_TICKET_DECISIONS[status],
        decision_date=decision_date,
        rationale=candidate.get("thesis"),
        skip_reason=approval.get("reason") if status != "APPROVED" else None,
        # The ticket's created_at is when it was written, not when its evidence
        # was observed; leave the evidence time for the operator.
        evidence_as_of=None,
        evaluability="expired" if status == "EXPIRED" else None,
    )
    return draft


def load_record_file(path: str) -> Any:
    try:
        raw = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
        return yaml.safe_load(raw)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ReviewError(f"{path}: unreadable ({exc.__class__.__name__})") from exc


# --- rules -------------------------------------------------------------------


@dataclass
class Rule:
    rule_id: str
    text: str
    proposed_by: str
    status: str = "proposed"
    source_review: str | None = None
    history: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "rule_id": self.rule_id,
            "text": self.text,
            "status": self.status,
            "proposed_by": self.proposed_by,
            "source_review": self.source_review,
            "history": self.history,
        }


def _rules_log(state_dir: Path) -> Path:
    return state_dir / "reviews" / "rules.jsonl"


def _append_event(state_dir: Path, event: dict) -> None:
    init_reviews(state_dir)
    path = _rules_log(state_dir)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, sort_keys=True, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def load_rules(state_dir: Path) -> dict[str, Rule]:
    path = _rules_log(state_dir)
    rules: dict[str, Rule] = {}
    if not path.is_file():
        return rules
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        where = f"{path}:{number}"
        try:
            event = json.loads(line)
            kind = event["event"]
            rule_id = event["rule_id"]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise ReviewError(f"{where}: unreadable event") from exc
        # Replay re-checks every event with the same rules as the writer, so
        # a hand-edited log cannot introduce a state the CLI would refuse.
        if kind == "proposed":
            if not isinstance(rule_id, str) or not _RULE_ID.match(rule_id):
                raise ReviewError(f"{where}: not a rule id: {rule_id!r}")
            if rule_id in rules:
                raise ReviewError(f"{where}: rule {rule_id} proposed twice")
            text = event.get("text")
            if not isinstance(text, str) or not text.strip() or event.get("proposed_by") not in PROPOSERS:
                raise ReviewError(f"{where}: proposed event needs text and proposed_by")
            rules[rule_id] = Rule(rule_id=rule_id, text=text, proposed_by=event["proposed_by"],
                                  source_review=event.get("source_review"), history=[event])
        elif kind == "status" and rule_id in rules:
            rule = rules[rule_id]
            target = event.get("to")
            if target not in RULE_TRANSITIONS[rule.status] or event.get("from") != rule.status:
                raise ReviewError(f"{where}: {rule_id} cannot move from {rule.status} to {target!r}")
            # The name list applies when a change is written, not on replay, so a
            # later addition to the list cannot make an existing log unreadable.
            decided = event.get("decided_by")
            if not isinstance(decided, str) or not decided.strip():
                raise ReviewError(f"{where}: {rule_id} change has no human decided_by")
            rule.status = target
            rule.history.append(event)
        else:
            raise ReviewError(f"{where}: event {kind!r} for unknown rule {rule_id}")
    return rules


def _non_human(decided_by: Any) -> bool:
    """True when *decided_by* is empty or names a model, agent or automation.

    This is an attestation check, not authentication: anyone who can run the
    command can type a person's name. The CLI adds an interactive
    confirmation on a terminal for that reason.
    """
    if not isinstance(decided_by, str) or not decided_by.strip():
        return True
    tokens = set(re.split(r"[^a-z0-9]+", decided_by.strip().lower())) - {""}
    lowered = decided_by.strip().lower()
    return bool(tokens & NON_HUMAN_DECIDERS) or any(word in lowered for word in NON_HUMAN_SUBSTRINGS)


def propose_rule(state_dir: Path, *, text: str, proposed_by: str, source_review: str | None,
                 rule_id: str | None = None) -> str:
    """Register a rule candidate. A candidate always starts as ``proposed``."""
    text = _text(text, "rule text", required=True)
    _choice(proposed_by, "proposed_by", PROPOSERS)
    rule_id = rule_id or _new_id("rule")
    _append_event(state_dir, {
        "event": "proposed",
        "rule_id": rule_id,
        "text": text,
        "proposed_by": proposed_by,
        "source_review": source_review,
        "at": _now().isoformat(),
    })
    return rule_id


def check_rule_transition(state_dir: Path, rule_id: str, status: str, *, decided_by: str) -> Rule:
    """Validate a requested status change without writing anything."""
    if _non_human(decided_by):
        raise ReviewError(f"decided_by must name the person who decided, got {decided_by!r}")
    _choice(status, "status", RULE_STATUSES)
    if not isinstance(rule_id, str) or not _RULE_ID.match(rule_id):
        raise ReviewError(f"not a rule id: {rule_id!r}")
    rules = load_rules(state_dir)
    if rule_id not in rules:
        raise ReviewError(f"no rule candidate {rule_id}")
    rule = rules[rule_id]
    if status not in RULE_TRANSITIONS[rule.status]:
        raise ReviewError(f"cannot move {rule_id} from {rule.status} to {status}; "
                          f"allowed: {', '.join(RULE_TRANSITIONS[rule.status]) or 'none (final)'}")
    return rule


def set_rule_status(state_dir: Path, rule_id: str, status: str, *, decided_by: str, note: str | None) -> Rule:
    """Record a human decision about a rule candidate.

    ``decided_by`` must name a person; model, agent and automation names are
    refused. The name is attested, not authenticated: the CLI also requires
    the rule id to be typed back on a terminal. ``adopted`` records the
    decision in Hermes only; activating the rule in the CTS approved-rule
    ledger (`manage_approved_rules.py activate`) stays a separate step.
    """
    rule = check_rule_transition(state_dir, rule_id, status, decided_by=decided_by)
    who = decided_by.strip()
    event = {
        "event": "status",
        "rule_id": rule_id,
        "from": rule.status,
        "to": status,
        "decided_by": who,
        "note": (note or "").strip() or None,
        "at": _now().isoformat(),
    }
    _append_event(state_dir, event)
    rule.status = status
    rule.history.append(event)
    return rule


# --- review ------------------------------------------------------------------


@dataclass(frozen=True)
class ReviewResult:
    review_id: str
    path: Path
    markdown_path: Path
    data: dict


def _handoffs() -> list[dict]:
    return [
        {"skill": "trader-memory-core", "action": "record the outcome and lessons (trade-memory-loop steps 1 and 5)",
         "delivery": "handoff_only"},
        {"skill": "signal-postmortem", "action": "classify the root cause (trade-memory-loop step 2)",
         "delivery": "handoff_only"},
        {"skill": "trade-performance-coach", "action": "optional; once closed-trade records exist",
         "delivery": "handoff_only"},
        {"skill": "pre-trade-discipline-gate",
         "action": "review_rule_experiment.py start/review, after the rule is activated in the approved-rule ledger",
         "delivery": "handoff_only"},
    ]


def run_review(
    state_dir: Path,
    record_id: str,
    *,
    root_cause: str,
    lesson: str,
    applicable_when: str,
    start: str,
    proposed_by: str,
) -> ReviewResult:
    record = load_record(state_dir, record_id)
    record_path = _record_path(state_dir, record_id)
    by = _superseded_by(state_dir).get(record_id)
    if by:
        raise ReviewError(f"{record_id} is superseded by {by}; review the current record")
    _choice(proposed_by, "proposed_by", PROPOSERS)
    _choice(root_cause, "root_cause", ROOT_CAUSES)
    lesson = _text(lesson, "lesson", required=True)
    applicable_when = _text(applicable_when, "applicable_when", required=True)
    hypothesis = record.get("next_hypothesis")
    if not hypothesis:
        raise ReviewError(f"{record_id} has no next_hypothesis; save a corrected record "
                          "with `supersedes` that states what to test next")
    first_day = date.fromisoformat(_iso_date(start, "start"))
    last_day = first_day + timedelta(days=EXPERIMENT_DAYS - 1)

    review_id = _new_id("rev")
    rule_text = f"{hypothesis} (applies when: {applicable_when})"
    rule_id = _new_id("rule")

    data = {
        "schema_version": SCHEMA_VERSION,
        "review_id": review_id,
        "created_at": _now().isoformat(),
        "output_type": "journal",
        "label": "Manual review from an operator-written record; no broker data, no market data, no API keys",
        "inputs": {"broker": "none", "market_data": "none", "vcp": "none"},
        "record_id": record_id,
        "record_sha256": sha256_file(record_path),
        "data_freshness": {
            "decision_date": record["decision_date"],
            "evidence_as_of": record.get("evidence_as_of") or "not recorded",
            "recorded_at": record["recorded_at"],
        },
        "record": {k: record[k] for k in ("ticker", "setup", "decision", "evaluability", "rationale",
                                          "skip_reason", "outcome", "source", "source_ref")},
        "root_cause": root_cause,
        "lesson": lesson,
        "next_experiment": {
            "hypothesis": hypothesis,
            "applicable_when": applicable_when,
            "window": {"start": first_day.isoformat(), "end": last_day.isoformat(), "timezone": NEW_YORK},
            "measure": ("Record each applicable occasion once (decision enter/wait/pass; followed, exception, "
                        "not_applicable or unassessed). A rate needs the full window, at least 10 assessed "
                        "applicable occasions and zero unassessed occasions, as in CTS "
                        "review_rule_experiment.py."),
        },
        "rule_candidate": {"rule_id": rule_id, "status": "proposed", "proposed_by": proposed_by},
        "handoffs": _handoffs(),
        "human_decision_gate": (
            "The operator decides whether the rule candidate moves to trial, adopted or rejected "
            "(`hermes-trading review rules set`). Adopted in Hermes is a recorded decision; activating it in "
            "the CTS approved-rule ledger is a separate step. This review places no orders."
        ),
    }
    reviews_dir = state_dir / "reviews" / "reviews"
    path = reviews_dir / f"{review_id}.json"
    md_path = reviews_dir / f"{review_id}.md"
    # Write the review first and register the rule last, so a failure never
    # leaves a rule candidate pointing at a review that does not exist.
    # A path is listed before its write so a partly written file is removed too.
    # Not covered: the rule line reaching the log and fsync then failing; the
    # review is removed and the rule stays, pointing at a missing review.
    written: list[Path] = []
    try:
        written.append(path)
        _write_new(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        written.append(md_path)
        _write_new(md_path, render_review_markdown(data))
        propose_rule(state_dir, text=rule_text, proposed_by=proposed_by, source_review=review_id,
                     rule_id=rule_id)
    except BaseException:
        for item in written:
            item.unlink(missing_ok=True)
        raise
    return ReviewResult(review_id=review_id, path=path, markdown_path=md_path, data=data)


def render_review_markdown(data: dict) -> str:
    rec = data["record"]
    exp = data["next_experiment"]
    fresh = data["data_freshness"]
    outcome = rec["outcome"]
    lines = [
        f"# Manual review: {rec['ticker']} ({rec['setup']})",
        "",
        f"Output type: {data['output_type']}. {data['label']}.",
        "",
        "## Data freshness",
        f"- Decision date (America/New_York): {fresh['decision_date']}",
        f"- Evidence as of: {fresh['evidence_as_of']}",
        f"- Recorded at: {fresh['recorded_at']}",
        f"- Source: {rec['source']}" + (f" ({rec['source_ref']})" if rec.get("source_ref") else ""),
        "",
        "## Decision",
        f"- Decision: {rec['decision']}; evaluability: {rec['evaluability']}",
        f"- Rationale: {rec['rationale']}",
        f"- Reason for not entering: {rec['skip_reason'] or '-'}",
        f"- Outcome: {outcome['status']}"
        + (f", {outcome['result_r']}R" if outcome.get("result_r") is not None else "")
        + (f". {outcome['notes']}" if outcome.get("notes") else ""),
        "",
        "## Root cause and lesson",
        f"- Root cause (operator's classification): {data['root_cause']}",
        f"- Lesson: {data['lesson']}",
        "",
        "## Next small experiment",
        f"- Hypothesis: {exp['hypothesis']}",
        f"- Applies when: {exp['applicable_when']}",
        f"- Window: {exp['window']['start']} to {exp['window']['end']} ({exp['window']['timezone']})",
        f"- Measure: {exp['measure']}",
        f"- Rule candidate: {data['rule_candidate']['rule_id']} (proposed)",
        "",
        "## Hand-offs to claude-trading-skills (not run by Hermes)",
        *[f"- {h['skill']}: {h['action']} [{h['delivery']}]" for h in data["handoffs"]],
        "",
        "## Human decision gate",
        data["human_decision_gate"],
        "",
    ]
    return "\n".join(lines)


# --- denominators ------------------------------------------------------------


def _all_records(state_dir: Path) -> tuple[list[dict], list[dict]]:
    records, invalid = [], []
    folder = _records_dir(state_dir)
    if not folder.is_dir():
        return records, invalid
    for path in sorted(folder.glob("rec-*.json")):
        try:
            records.append(_read_record(path))
        except ReviewError as exc:
            invalid.append({"path": str(path), "reason": str(exc)})
    return records, invalid


def summarize(state_dir: Path, start: str | None = None, end: str | None = None) -> dict:
    """Recompute the review denominators from the saved records.

    Nothing is cached: every call reads the records again. A record that a
    later record supersedes leaves the denominator; the record IDs behind
    each count are returned so the numbers can be checked by hand.
    """
    first = _iso_date(start, "from") if start else None
    last = _iso_date(end, "to") if end else None
    if first and last and first > last:
        raise ReviewError(f"--from {first} is after --to {last}")
    records, invalid = _all_records(state_dir)
    superseded = sorted({r["supersedes"] for r in records if r.get("supersedes")})
    live = [r for r in records if r["record_id"] not in superseded]
    if first:
        live = [r for r in live if r["decision_date"] >= first]
    if last:
        live = [r for r in live if r["decision_date"] <= last]

    buckets: dict[str, list[str]] = {
        "candidates": [r["record_id"] for r in live],
        "assessable": [r["record_id"] for r in live if r["evaluability"] == "assessable"],
        "not_assessable": [r["record_id"] for r in live if r["evaluability"] == "not_assessable"],
        "data_issue": [r["record_id"] for r in live if r["evaluability"] == "data_issue"],
        "expired": [r["record_id"] for r in live if r["evaluability"] == "expired"],
        "alerts": [r["record_id"] for r in live if r["alerted"]],
        "entered": [r["record_id"] for r in live if r["decision"] == "enter"],
        "waited": [r["record_id"] for r in live if r["decision"] == "wait"],
        "passed": [r["record_id"] for r in live if r["decision"] == "pass"],
    }
    rule_counts = {status: 0 for status in RULE_STATUSES}
    for rule in load_rules(state_dir).values():
        rule_counts[rule.status] += 1
    return {
        "output_type": "journal",
        "window": {"from": first, "to": last, "field": "decision_date", "timezone": NEW_YORK},
        "computed_at": _now().isoformat(),
        "counts": {name: len(ids) for name, ids in buckets.items()},
        "record_ids": buckets,
        "superseded": superseded,
        "invalid_records": invalid,
        "rules": rule_counts,
        "coverage_note": ("Counts cover the records saved here. Decisions that were never recorded "
                          "are outside the denominator."),
    }


def render_summary_text(summary: dict) -> str:
    c = summary["counts"]
    w = summary["window"]
    lines = [
        "Review denominators (recomputed from saved records)",
        f"Window: {w['from'] or 'start'} to {w['to'] or 'latest'} by decision_date ({w['timezone']})",
        f"Candidates {c['candidates']}: assessable {c['assessable']}, not assessable {c['not_assessable']}, "
        f"data issue {c['data_issue']}, expired {c['expired']}",
        f"Decisions: entered {c['entered']}, waited {c['waited']}, passed {c['passed']}; alerts {c['alerts']}",
        "Rule candidates: " + ", ".join(f"{k} {v}" for k, v in summary["rules"].items()),
        summary["coverage_note"],
    ]
    if summary["superseded"]:
        lines.append(f"Superseded (excluded): {len(summary['superseded'])}")
    if summary["invalid_records"]:
        lines.append(f"WARNING: {len(summary['invalid_records'])} record(s) failed the integrity check and were excluded:")
        lines += [f"  {item['path']}: {item['reason']}" for item in summary["invalid_records"]]
    return "\n".join(lines)
