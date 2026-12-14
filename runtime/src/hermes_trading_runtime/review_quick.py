"""Guided decision journaling: `hermes-trading review quick` (Practice 04, issue #28).

Asks for one decision record field by field, shows the finished record and
saves it only after the operator confirms. Passes and waits are recorded the
same way as entries, so the review denominators are not limited to trades
that were taken.

The questions only collect input. Every check that decides whether a record
can be saved is :func:`review.validate_record`, and saving goes through the
write-once :func:`review.save_record`, exactly as `review record --file`.
Nothing is written until the operator types ``s`` at the confirmation step;
cancelling, end of input or Ctrl-C leaves the state directory untouched.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from . import review
from .review import ReviewError

Ask = Callable[[str], str]
Say = Callable[[str], None]

CLEAR = "-"


class Cancelled(Exception):
    """The operator stopped before saving; nothing was written."""


@dataclass(frozen=True)
class Step:
    key: str          # dotted path into the draft, e.g. "outcome.status"
    label: str
    kind: str         # text | choice | date | time | bool | number
    required: bool = False
    hint: str = ""

    def applies(self, draft: dict) -> bool:
        decision = draft.get("decision")
        if self.key == "skip_reason":
            return decision in ("wait", "pass")
        if self.key == "outcome.result_r":
            return _get(draft, "outcome.status") == "closed"
        return True

    def choices(self, draft: dict) -> tuple[str, ...]:
        if self.key == "decision":
            return review.DECISIONS
        if self.key == "evaluability":
            return review.EVALUABILITY
        if self.key == "outcome.status":
            # A pass or a wait never becomes a trade result; a later entry is a new record.
            if draft.get("decision") == "enter":
                return ("unknown", "open", "closed")
            return ("unknown", "not_taken")
        return ()


STEPS: tuple[Step, ...] = (
    Step("decision", "Decision", "choice", required=True,
         hint="enter = took the trade, wait = not yet, pass = decided not to take it"),
    Step("ticker", "Ticker", "text", required=True),
    Step("setup", "Setup", "text", required=True, hint="e.g. breakout, pullback"),
    Step("decision_date", "Decision date (YYYY-MM-DD, New York)", "date", required=True),
    Step("rationale", "Why (rationale)", "text", required=True),
    Step("skip_reason", "Reason for not entering", "text", required=True),
    Step("evaluability", "Can this decision be assessed later", "choice", required=True,
         hint="assessable | not_assessable | data_issue | expired"),
    Step("alerted", "Was there an alert (y/n)", "bool", required=True),
    Step("evidence_as_of", "Evidence observed at (ISO time with UTC offset)", "time",
         hint="e.g. 2026-12-04T09:45:00-05:00"),
    Step("evidence_ref", "Evidence reference (file, note or link)", "text"),
    Step("outcome.status", "Outcome so far", "choice", required=True,
         hint="keep unknown when you do not know yet"),
    Step("outcome.result_r", "Result in R (blank if not known)", "number"),
    Step("outcome.notes", "Outcome notes", "text"),
    Step("next_hypothesis", "What to test next", "text"),
)
_BY_KEY = {step.key: step for step in STEPS}


# --- draft access ------------------------------------------------------------


def _get(draft: dict, key: str) -> Any:
    if "." in key:
        head, tail = key.split(".", 1)
        return (draft.get(head) or {}).get(tail)
    return draft.get(key)


def _set(draft: dict, key: str, value: Any) -> None:
    if "." in key:
        head, tail = key.split(".", 1)
        draft.setdefault(head, {})
        draft[head][tail] = value
    else:
        draft[key] = value


def _show(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "y" if value else "n"
    return str(value)


# --- one field ---------------------------------------------------------------


def _parse(step: Step, raw: str, draft: dict) -> Any:
    """Turn the typed text into the field value, or raise ReviewError."""
    if step.kind == "choice":
        choices = step.choices(draft)
        if raw not in choices:
            raise ReviewError(f"choose one of {', '.join(choices)}")
        ticket_decision = draft.get("_ticket_decision")
        if step.key == "decision" and ticket_decision and raw != ticket_decision:
            raise ReviewError(f"the ticket records {ticket_decision}; to record a different decision, "
                              "run `review quick` without --from-ticket")
        return raw
    if step.kind == "bool":
        lowered = raw.lower()
        if lowered in ("y", "yes", "true"):
            return True
        if lowered in ("n", "no", "false"):
            return False
        raise ReviewError("answer y or n")
    if step.kind == "date":
        return review._iso_date(raw, step.key)
    if step.kind == "time":
        return review._aware_time(raw, step.key)
    if step.kind == "number":
        # Plain decimal only: float() would also take "1_0", "1e3" or full-width digits.
        if not _NUMBER.match(raw):
            raise ReviewError(f"{raw!r} is not a number like 2, -1 or 0.5")
        number = float(raw)
        if not math.isfinite(number):
            raise ReviewError(f"{raw!r} is not a finite number")
        return number
    return raw


_NUMBER = re.compile(r"^[+-]?\d+(\.\d+)?$", re.ASCII)
_DIGITS = re.compile(r"^\d+$", re.ASCII)


def _default(step: Step, draft: dict) -> Any:
    value = _get(draft, step.key)
    if step.kind == "text" and value is not None and not isinstance(value, str):
        return None  # e.g. `ticker: NO` in a ticket loads as a boolean; ask instead
    if step.kind == "bool" and not isinstance(value, bool):
        return False if step.key == "alerted" else None
    if step.kind == "choice" and value is not None and value not in step.choices(draft):
        # e.g. not_taken left over after the decision changed to enter. An
        # outcome falls back to unknown, never to a guessed result.
        return "unknown" if step.key == "outcome.status" else None
    return value


def ask_step(step: Step, draft: dict, ask: Ask, say: Say) -> None:
    """Ask one field until the answer is usable, then store it in *draft*."""
    while True:
        default = _default(step, draft)
        choices = step.choices(draft)
        parts = [step.label]
        if choices:
            parts.append(f"({' / '.join(choices)})")
        if default is not None:
            parts.append(f"[{_show(default)}]")
        elif not step.required:
            parts.append("[blank to skip]")
        prompt = " ".join(parts) + ": "
        if step.hint:
            say(f"  {step.hint}")
        raw = ask(prompt).strip()
        if not raw:
            if default is not None:
                _set(draft, step.key, default)
                return
            if step.required:
                say(f"  {step.label} is required.")
                continue
            _set(draft, step.key, None)
            return
        if raw == CLEAR and not step.required:
            _set(draft, step.key, None)
            return
        try:
            value = _parse(step, raw, draft)
        except ReviewError as exc:
            say(f"  {exc}")
            continue
        _set(draft, step.key, value)
        return


# --- whole record ------------------------------------------------------------


def _record_input(draft: dict) -> dict:
    """The draft as `validate_record` input, without fields that do not apply."""
    data = {name: draft.get(name) for name in review.RECORD_FIELDS}
    data["outcome"] = dict(draft.get("outcome") or {"status": "unknown"})
    if not _BY_KEY["skip_reason"].applies(draft):
        data["skip_reason"] = None
    if not _BY_KEY["outcome.result_r"].applies(draft):
        data["outcome"]["result_r"] = None
    return data


def _drop_inapplicable(draft: dict, say: Say) -> None:
    """Clear typed values that no longer apply after an edit, and say so."""
    if not _BY_KEY["skip_reason"].applies(draft) and draft.get("skip_reason"):
        say(f"  Dropped the reason for not entering ({draft['skip_reason']!r}): the decision is now enter.")
        draft["skip_reason"] = None
    outcome = draft.get("outcome") or {}
    if not _BY_KEY["outcome.result_r"].applies(draft) and outcome.get("result_r") is not None:
        say(f"  Dropped result {outcome['result_r']}R: it is kept only for a closed trade.")
        outcome["result_r"] = None


_ERROR_FIELD = re.compile(r"^([a-z_]+(?:\.[a-z_]+)?)\b")


def _field_from_error(message: str) -> Step | None:
    match = _ERROR_FIELD.match(message)
    return _BY_KEY.get(match.group(1)) if match else None


def render_preview(record: dict) -> str:
    """The record about to be saved, numbered so a field can be picked to edit."""
    lines = ["", "Decision record to save:"]
    for number, step in enumerate(STEPS, start=1):
        if step.key == "skip_reason" and record["decision"] == "enter":
            continue
        if step.key == "outcome.result_r" and record["outcome"]["status"] != "closed":
            continue
        value = _get(record, step.key)
        lines.append(f"  {number:>2}. {step.label}: {_show(value) or '-'}")
    source = record["source"] + (f" ({record['source_ref']})" if record.get("source_ref") else "")
    lines.append(f"      Source: {source}")
    if record["outcome"]["status"] == "unknown":
        lines.append("      Outcome stays unknown until you record a correction with `supersedes`.")
    lines.append("")
    return "\n".join(lines)


def _pick_step(answer: str, draft: dict, ask: Ask, say: Say) -> Step | None:
    target = answer.split(None, 1)[1].strip() if " " in answer else ""
    target = target or ask("Field number or name to edit: ").strip()
    step = None
    if _DIGITS.match(target) and 1 <= int(target) <= len(STEPS):
        step = STEPS[int(target) - 1]
    else:
        step = _BY_KEY.get(target)
    if step is None or not step.applies(draft):
        say(f"  no editable field {target!r}")
        return None
    return step


def run_quick(draft: dict, ask: Ask, say: Say) -> dict | None:
    """Walk the operator through one record.

    Returns the validated record when the operator confirms, or ``None`` when
    they cancel. Raises :class:`Cancelled` on end of input or Ctrl-C. Never
    writes anything itself.
    """
    try:
        for step in STEPS:
            if step.applies(draft):
                ask_step(step, draft, ask, say)
        while True:
            _drop_inapplicable(draft, say)
            try:
                record = review.validate_record(_record_input(draft))
            except ReviewError as exc:
                # An edit can make another field wrong or missing (a changed
                # decision needs a reason to skip, or no longer fits the
                # outcome). validate_record names the field; ask it again.
                say(f"  Not ready to save: {exc}")
                step = _field_from_error(str(exc))
                if step is None or not step.applies(draft):
                    step = None
                    while step is None:
                        step = _pick_step("e", draft, ask, say)
                ask_step(step, draft, ask, say)
                continue
            say(render_preview(record))
            answer = ask("[s]ave, [e]dit a field, or [c]ancel: ").strip().lower()
            if answer in ("s", "save"):
                return record
            if answer in ("c", "cancel", "q", "quit", "exit"):
                return None
            if answer in ("e", "edit") or answer.startswith(("e ", "edit ")):
                step = _pick_step(answer, draft, ask, say)
                if step is not None:
                    ask_step(step, draft, ask, say)
                continue
            say("  type s, e or c")
    except (EOFError, KeyboardInterrupt) as exc:
        raise Cancelled("input ended before the record was saved") from exc


def today_in_new_york(now: datetime | None = None) -> date:
    now = now or review._now()
    return now.astimezone(ZoneInfo(review.NEW_YORK)).date()


def new_draft(*, today: date, ticket_draft: dict | None = None) -> dict:
    """A blank draft, or the draft `review template --from-ticket` would print."""
    draft = ticket_draft if ticket_draft is not None else review.template()
    draft.setdefault("outcome", {"status": "unknown", "result_r": None, "notes": None})
    if ticket_draft is not None:
        # The ticket fixes the decision; a different decision is a manual record.
        draft["_ticket_decision"] = draft.get("decision")
    elif not draft.get("decision_date"):
        # Only a new manual record defaults to today. A ticket whose decision
        # time cannot be read leaves the date for the operator to type.
        draft["decision_date"] = today.isoformat()
    if not draft["outcome"].get("status"):
        draft["outcome"]["status"] = "unknown"
    return draft
