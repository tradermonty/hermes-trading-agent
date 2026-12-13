"""Weekly Trade Review: `hermes-trading review weekly --mode trade` (Practice 07A, issue #31).

Keeps three questions apart for a period of New York dates (both ends
included):

* **Decisions** - what was decided (enter, wait, pass), counted by decision
  date from the current, non-superseded records.
* **Executions** - which broker fills happened, counted once each by their
  New York transaction date, split into fills linked to a decision and fills
  nobody recorded a decision for.
* **Outcomes** - which trades closed in the period, counted by close date,
  with the R the operator recorded. Win rate and mean R use only those
  closed trades whose R is known.

Whether the plan was followed is reported only from explicit evidence the
operator wrote (``--evidence``), never inferred from profit or loss. Planned
and actual entry prices are compared only when both exist.

The same dict renders as JSON and Markdown. Given the same inputs and the
same ``--as-of`` time the output is identical. Nothing here writes a record,
the store or a broker.

The output contract (``WEEKLY_FORMAT``) is shared with the investment view
(issue #32).
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from . import goals, review, review_broker
from .review import NEW_YORK, ReviewError
from .store import Store, store_path

WEEKLY_FORMAT = "hermes-weekly-review/v1"
ADHERENCE = ("followed", "exception", "not_applicable")
EVIDENCE_FIELDS = ("record_id", "plan", "closed_on", "planned_entry", "evidence_ref", "note")
_NY = ZoneInfo(NEW_YORK)


# --- inputs ------------------------------------------------------------------


def _period(start: str, end: str) -> tuple[str, str]:
    first = review._iso_date(start, "from")
    last = review._iso_date(end, "to")
    if first > last:
        raise ReviewError(f"--from {first} is after --to {last}")
    return first, last


def _as_of(value: datetime | str | None) -> datetime:
    if value is None:
        return review._now()
    return datetime.fromisoformat(review._aware_time(value, "as_of"))


def load_evidence(path: Path) -> tuple[dict[str, dict], dict]:
    """Read the operator's evidence file: one entry per decision record.

    Each entry may say whether the plan was followed (``plan``), when the
    trade closed (``closed_on``, New York date) and the planned entry price
    (``planned_entry``). Unknown keys are refused, as in decision records.
    """
    try:
        raw = path.read_bytes()
        data = yaml.safe_load(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ReviewError(f"{path}: unreadable evidence file ({exc.__class__.__name__})") from exc
    entries = data.get("records") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ReviewError(f"{path}: expected a mapping with a `records` list")
    out: dict[str, dict] = {}
    for number, entry in enumerate(entries, start=1):
        where = f"{path.name} records[{number}]"
        if not isinstance(entry, dict):
            raise ReviewError(f"{where}: must be a mapping")
        unknown = sorted(set(entry) - set(EVIDENCE_FIELDS))
        if unknown:
            raise ReviewError(f"{where}: unknown field(s): {', '.join(unknown)}; allowed: {', '.join(EVIDENCE_FIELDS)}")
        rid = entry.get("record_id")
        if not isinstance(rid, str) or not review._RECORD_ID.match(rid):
            raise ReviewError(f"{where}: record_id must be a decision record id, got {rid!r}")
        if rid in out:
            raise ReviewError(f"{where}: {rid} appears twice")
        plan = entry.get("plan")
        if plan is not None and plan not in ADHERENCE:
            raise ReviewError(f"{where}: plan must be one of {', '.join(ADHERENCE)}, got {plan!r}")
        closed_on = review._iso_date(entry["closed_on"], f"{where} closed_on") if entry.get("closed_on") else None
        planned = entry.get("planned_entry")
        if planned is not None:
            if isinstance(planned, bool) or not isinstance(planned, (int, float, str)):
                raise ReviewError(f"{where}: planned_entry must be a number, got {planned!r}")
            try:
                planned_dec = Decimal(str(planned))
            except InvalidOperation as exc:
                raise ReviewError(f"{where}: planned_entry must be a number, got {planned!r}") from exc
            if not planned_dec.is_finite() or planned_dec <= 0:
                raise ReviewError(f"{where}: planned_entry must be a positive number, got {planned!r}")
            planned = review_broker._num(planned_dec)
        out[rid] = {
            "plan": plan,
            "closed_on": closed_on,
            "planned_entry": planned,
            "evidence_ref": review._text(entry.get("evidence_ref"), f"{where} evidence_ref", required=False),
            "note": review._text(entry.get("note"), f"{where} note", required=False),
        }
    meta = {"file": path.name, "sha256": hashlib.sha256(raw).hexdigest(), "entries": len(out)}
    return out, meta


# --- broker coverage -----------------------------------------------------------


def _broker_coverage(state_dir: Path, last: str, as_of: datetime) -> dict:
    """Whether broker data exists and whether it reaches the end of the period."""
    if not store_path(state_dir).is_file():
        return {"status": "not_connected", "latest_complete_capture_at": None,
                "note": "no broker store; fills cannot be counted"}
    with Store(state_dir) as store:
        rows = store.conn.execute(
            "SELECT finished_at, started_at FROM captures WHERE complete = 1").fetchall()
    times = []
    for row in rows:
        stamp = row["finished_at"] or row["started_at"]
        try:
            when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except (AttributeError, ValueError):
            continue
        if when <= as_of:  # a capture after the as-of time is not used for this report
            times.append(when)
    if not times:
        return {"status": "not_connected", "latest_complete_capture_at": None,
                "note": "no complete broker capture at or before the as-of time"}
    latest = max(times)
    period_end = datetime.combine(date.fromisoformat(last) + timedelta(days=1), time(0), _NY)
    status = "covers_period" if latest >= period_end else "stale"
    note = ("the latest complete capture is after the period ends, so zero fills means no fills"
            if status == "covers_period" else
            "the latest complete capture is before the period ends; later fills may be missing")
    return {"status": status, "latest_complete_capture_at": latest.isoformat(), "note": note}


# --- the review ------------------------------------------------------------------


def _in(day: str | None, first: str, last: str) -> bool:
    return day is not None and first <= day <= last


def _close_date(entry: dict, evidence: dict | None) -> tuple[str | None, str, list[str]]:
    """(close date, source, flags) for a closed record; None when not known."""
    broker = entry["broker"]
    flags: list[str] = []
    from_broker = None
    if broker["fills"] and broker["complete"] and not broker["contested_fills"] and broker["position"] == "flat":
        from_broker = review_broker._ny_date(broker["last_fill_at"])
    stated = (evidence or {}).get("closed_on")
    if from_broker and stated and from_broker != stated:
        flags.append("close_date_conflict")
        return None, "conflict", flags
    if from_broker:
        return from_broker, "broker_fills", flags
    if stated:
        return stated, "evidence_file", flags
    return None, "unknown", flags


def _ticket_entry(store: Store, record_id: str) -> str | None:
    """Planned entry from the latest version of a trade ticket linked to the record."""
    for link in store.links_of("record", record_id):
        if link["kind"] != "ticket":
            continue
        row = store.conn.execute("SELECT body FROM tickets WHERE ticket_id = ? ORDER BY version DESC LIMIT 1",
                                 (link["id"],)).fetchone()
        if row is None:
            continue
        try:
            value = json.loads(row["body"])["plan"]["entry"]["value"]
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return review_broker._num(Decimal(str(value)))
    return None


def _r_stats(closed: list[dict]) -> dict:
    known = [c for c in closed if c["result_r"] is not None]
    if not known:
        return {"status": "unavailable", "sample_size": 0, "eligible": 0, "positive": 0,
                "win_rate": None, "mean_r": None, "source": "decision record outcome.result_r",
                "note": "no trade closed in the period with a recorded R"}
    total = sum((Fraction(str(c["result_r"])) for c in known), Fraction(0))
    positive = sum(1 for c in known if c["result_r"] > 0)
    mean = total / len(known)
    return {
        "status": "computed",
        "sample_size": len(known),
        "eligible": len(known),
        "positive": positive,
        "win_rate": {"fraction": f"{positive}/{len(known)}", "value": round(positive / len(known), 6)},
        "mean_r": {"fraction": f"{mean.numerator}/{mean.denominator}" if mean.denominator != 1 else str(mean.numerator),
                   "value": round(float(mean), 6)},
        "source": "decision record outcome.result_r",
        "note": "win rate = trades with R > 0 / closed trades with known R; R = 0 counts in the denominator",
        "record_ids": [c["record_id"] for c in known],
    }


def _result_class(r: float | None) -> str:
    if r is None:
        return "r_unknown"
    return "gain" if r > 0 else "loss" if r < 0 else "flat"


def _empty_broker() -> dict:
    return {"fills": [], "contested_fills": [], "complete": True, "position": "none", "buy_vwap": None,
            "last_fill_at": None, "order_fills_not_linked": []}


def _records_only(state_dir: Path) -> dict:
    """broker_summary's shape without opening the store, for a state dir with no store."""
    base = review.summarize(state_dir)
    records = {r["record_id"]: r for r in review._all_records(state_dir)[0]}
    entries = [{"record_id": rid, "ticker": records[rid]["ticker"], "decision": records[rid]["decision"],
                "evaluability": records[rid]["evaluability"], "broker": _empty_broker(), "flags": [],
                "broker_check": "no_broker_data"} for rid in base["record_ids"]["candidates"]]
    return {"records": entries, "contested": {}, "unlinked_fills": [], "superseded": base["superseded"],
            "invalid_records": base["invalid_records"]}


def _entry_vwap(broker: dict) -> tuple[str | None, str | None]:
    """(side, VWAP) of the opening fills: the first fill's side, up to the first fill on the other side."""
    fills = broker["fills"]
    if not fills:
        return None, None
    side = "buy" if fills[0]["side"] in review_broker.BUY_SIDES else "sell"
    opening = []
    for f in fills:
        if (f["side"] in review_broker.BUY_SIDES) != (side == "buy"):
            break
        opening.append(f)
    vwap = review_broker._vwap(opening)
    return side, review_broker._num(vwap) if vwap is not None else None


def _after(stamp: str | None, when: datetime) -> bool:
    if not stamp:
        return False
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")) > when
    except ValueError:
        return False


def weekly_trade_review(state_dir: Path, start: str, end: str, *, as_of: datetime | str | None = None,
                        evidence_file: Path | None = None, record_ids: list[str] | None = None,
                        goal_ids: list[str] | None = None) -> dict:
    """Build the weekly trade review. Reads the records and the store; writes nothing.

    ``as_of`` is the report's reference time: captures finished after it do not
    count as coverage, and records or captures saved after it are counted under
    ``inputs_after_as_of`` so a later report can be told apart. They are not
    removed from the review.
    """
    first, last = _period(start, end)
    when = _as_of(as_of)
    evidence, evidence_meta = load_evidence(evidence_file) if evidence_file else ({}, None)

    has_store = store_path(state_dir).is_file()
    coverage = _broker_coverage(state_dir, last, when)
    # broker_summary opens the store, which creates one when there is none.
    full = review_broker.broker_summary(state_dir) if has_store else _records_only(state_dir)
    entries = full["records"]
    goal_defs, goal_ids = goals.resolve(state_dir, goal_ids)
    all_records = review._all_records(state_dir)[0]
    goal_of = goals.record_goals(state_dir, all_records, goal_defs)
    selected: set[str] | None = None
    scope: dict = {"kind": "all_records", "record_ids": None}
    if record_ids:
        selected = set(record_ids)
        missing = sorted(selected - {e["record_id"] for e in entries})
        if missing:
            raise ReviewError(f"--record not found among current records: {', '.join(missing)}")
        scope = {"kind": "explicit_records", "record_ids": sorted(selected)}
    if goal_ids:
        in_goals = {e["record_id"] for e in entries if goal_of.get(e["record_id"]) in goal_ids}
        selected = in_goals if selected is None else selected & in_goals
        scope = {"kind": "goal" if scope["kind"] == "all_records" else "goal_and_explicit_records",
                 "record_ids": scope["record_ids"]}
    if selected is not None:
        entries = [e for e in entries if e["record_id"] in selected]
    in_scope = {e["record_id"] for e in entries}
    records = {r["record_id"]: r for r in all_records}
    heads = review_broker._head_map(all_records)
    evidence_unknown = sorted(rid for rid in evidence if rid not in records)
    evidence_superseded = [{"record_id": rid, "current": heads[rid]}
                           for rid in sorted(evidence) if rid in records and heads[rid] != rid]

    # Decisions by decision date.
    decided = [e for e in entries if _in(records[e["record_id"]]["decision_date"], first, last)]
    by_decision = {d: sorted(e["record_id"] for e in decided if e["decision"] == d) for d in review.DECISIONS}
    by_eval = {v: sorted(e["record_id"] for e in decided if e["evaluability"] == v) for v in review.EVALUABILITY}
    superseded_in_period = sorted(rid for rid in full["superseded"]
                                  if rid in records and _in(records[rid]["decision_date"], first, last)
                                  and (selected is None or heads.get(rid) in in_scope))

    # Executions by New York transaction date, each fill once.
    linked_fills: dict[str, dict] = {}
    for e in entries:
        for f in e["broker"]["fills"]:
            if _in(review_broker._ny_date(f["transaction_time"]), first, last):
                linked_fills[f["fill"]] = {**f, "record_id": e["record_id"]}
    contested: list[str] = []
    late_captures = 0
    if has_store:
        with Store(state_dir) as store:
            lookup = review_broker._Broker(store)
            for key, owners in sorted(full["contested"].items()):
                row = lookup.fill_row(key)
                if row and _in(review_broker._ny_date(row["transaction_time"]), first, last) \
                        and set(owners) & in_scope:
                    contested.append(key)
            late_captures = sum(1 for r in store.conn.execute("SELECT finished_at, started_at FROM captures")
                                if _after(r["finished_at"] or r["started_at"], when))
    unmatched = [] if selected is not None else [
        f for f in full["unlinked_fills"] if _in(review_broker._ny_date(f["transaction_time"]), first, last)]
    by_day: dict[str, int] = {}
    for f in linked_fills.values():
        day = review_broker._ny_date(f["transaction_time"])
        by_day[day] = by_day.get(day, 0) + 1

    # Outcomes by close date.
    closed: list[dict] = []
    close_unknown: list[dict] = []
    closed_after: list[dict] = []
    open_trades: list[str] = []
    for e in entries:
        if e["decision"] != "enter":
            continue
        rec = records[e["record_id"]]
        status = rec["outcome"]["status"]
        if rec["decision_date"] > last:
            continue
        if status == "closed":
            day, source, flags = _close_date(e, evidence.get(e["record_id"]))
            row = {"record_id": e["record_id"], "ticker": rec["ticker"], "close_date": day,
                   "close_date_source": source, "result_r": rec["outcome"]["result_r"], "flags": flags}
            if day is None:
                close_unknown.append(row)
            elif _in(day, first, last):
                closed.append(row)
            elif day > last:
                closed_after.append(row)  # still open at the end of the period
        elif status in ("open", "unknown"):
            open_trades.append(e["record_id"])

    # Plan adherence and execution prices, only from explicit evidence.
    reviewed_ids = sorted({e["record_id"] for e in decided} | {c["record_id"] for c in closed})
    by_entry = {e["record_id"]: e for e in entries}
    adherence_rows = []
    price_rows = []
    data_issues = []
    store_cm = Store(state_dir) if has_store else None
    try:
        for rid in reviewed_ids:
            ev = evidence.get(rid) or {}
            entry = by_entry[rid]
            closed_row = next((c for c in closed if c["record_id"] == rid), None)
            adherence_rows.append({
                "record_id": rid, "plan": ev.get("plan") or "unassessed",
                "result": _result_class(closed_row["result_r"]) if closed_row else "not_closed",
                "evidence_ref": ev.get("evidence_ref"),
            })
            if entry["flags"] or entry["evaluability"] == "data_issue":
                data_issues.append({"record_id": rid, "evaluability": entry["evaluability"],
                                    "broker_check": entry["broker_check"], "flags": entry["flags"]})
            if entry["decision"] != "enter":
                continue
            planned = ev.get("planned_entry")
            planned_source = "evidence_file" if planned else None
            if planned is None and store_cm is not None:
                planned = _ticket_entry(store_cm, rid)
                planned_source = "linked_ticket" if planned else None
            broker = entry["broker"]
            side, actual = _entry_vwap(broker)
            missing = []
            if not planned:
                missing.append("planned entry")
            if not actual:
                missing.append("linked fills")
            if not broker["complete"]:
                missing.append("fills of the linked orders missing from the store")
            if broker["order_fills_not_linked"]:
                missing.append("some fills of the linked orders are not linked")
            if broker["contested_fills"]:
                missing.append("contested fills")
            if missing:
                price_rows.append({"record_id": rid, "status": "not_compared", "missing": missing})
                continue
            diff = Decimal(actual) - Decimal(planned)
            price_rows.append({"record_id": rid, "status": "compared", "side": side, "planned_entry": planned,
                               "planned_source": planned_source, "actual_entry_vwap": actual,
                               "difference": review_broker._num(diff),
                               "difference_bps": review_broker._num(
                                   (diff / Decimal(planned) * Decimal(10000)).quantize(Decimal("0.1")))})
    finally:
        if store_cm is not None:
            store_cm.close()
    matrix: dict[str, dict[str, int]] = {}
    for row in adherence_rows:
        matrix.setdefault(row["plan"], {}).setdefault(row["result"], 0)
        matrix[row["plan"]][row["result"]] += 1

    # Activity state: missing broker data, no journal records and confirmed zero are different.
    if full["invalid_records"] and not records:
        journal_state = "journal_records_failed_integrity"
    elif not records:
        journal_state = "no_journal_records"
    elif not decided:
        journal_state = "no_decisions_in_period"
    else:
        journal_state = "decisions_recorded"
    if linked_fills or unmatched or contested:
        execution_state = "fills_found"
    elif coverage["status"] == "not_connected":
        execution_state = "broker_not_connected"
    elif selected is not None:
        execution_state = "no_fills_for_selected_records"
    elif coverage["status"] == "covers_period":
        execution_state = "confirmed_zero_fills"
    else:
        execution_state = "no_fills_seen_but_data_stale"

    late_records = sorted(r["record_id"] for r in records.values() if _after(r["recorded_at"], when))
    questions = _questions(by_decision, adherence_rows, unmatched, close_unknown, closed, coverage, journal_state,
                           evidence_superseded)
    reviewed_or_open = set(reviewed_ids) | {c["record_id"] for c in close_unknown + closed_after} | set(open_trades)

    return {
        "format": WEEKLY_FORMAT,
        "mode": "trade",
        "output_type": "journal",
        "period": {"from": first, "to": last, "timezone": NEW_YORK, "inclusive": True},
        "as_of": when.isoformat(),
        "scope": {**_scope(scope, goal_defs, goal_ids, goal_of, reviewed_or_open, selected is not None),
                  "links_to_undefined_goals": goals.undefined_links(state_dir, all_records, goal_defs)},
        "provenance": {
            "decision_records": {"source": "<state>/reviews/records", "current": len(full["records"]),
                                 "invalid": len(full["invalid_records"])},
            "broker": {"source": "<state>/runs/store.sqlite3 (captured Alpaca fills)", **coverage},
            "evidence": evidence_meta,
        },
        "freshness": {
            "latest_record_at": max((r["recorded_at"] for r in records.values()), default=None),
            "latest_complete_capture_at": coverage["latest_complete_capture_at"],
            "broker_status": coverage["status"],
            "inputs_after_as_of": {"records": late_records, "captures": late_captures,
                                   "note": "saved after the as-of time and still included in this review"},
        },
        "activity": {"journal": journal_state, "executions": execution_state},
        "decisions": {
            "basis": "decision_date",
            "counts": {d: len(v) for d, v in by_decision.items()},
            "record_ids": by_decision,
            "tickers": {e["record_id"]: records[e["record_id"]]["ticker"] for e in decided},
            "by_goal": goals.breakdown(goal_of, (e["record_id"] for e in decided)),
            "evaluability": {v: len(ids) for v, ids in by_eval.items()},
            "superseded_excluded": superseded_in_period,
        },
        "executions": {
            "basis": "fill transaction date (New York)",
            "fills_linked": len(linked_fills),
            "fills_by_day": dict(sorted(by_day.items())),
            "fills": sorted(linked_fills.values(), key=lambda f: (f["transaction_time"], f["fill"])),
            "unmatched_fills": unmatched,
            "contested_fills": contested,
            "note": "Each fill counts once however many links reach it. Fill counts are not decision counts.",
        },
        "outcomes": {
            "basis": "close date (New York)",
            "closed_in_period": closed,
            "closed_after_period": closed_after,
            "close_date_unknown": close_unknown,
            "open_or_unknown": sorted(open_trades),
            "r_stats": _r_stats(closed),
        },
        "adherence": {
            "basis": "explicit evidence only (--evidence plan: followed | exception | not_applicable)",
            "rows": adherence_rows,
            "matrix": {k: dict(sorted(v.items())) for k, v in sorted(matrix.items())},
        },
        "execution_prices": {
            "basis": ("planned entry (evidence file or linked trade ticket) vs the volume-weighted opening fills; "
                      "compared only when every fill of the linked orders is in the store, linked and uncontested"),
            "rows": price_rows,
        },
        "data_issues": data_issues,
        "evidence_unmatched": evidence_unknown,
        "evidence_superseded": evidence_superseded,
        "invalid_records": full["invalid_records"],
        "follow_up_questions": questions,
        "human_decision_gate": ("This review reports what was recorded. You decide what to change; it places no "
                                "orders and changes no rule. Propose a rule with `hermes-trading review rules "
                                "propose`."),
    }


def _scope(scope: dict, goal_defs: dict | None, goal_ids: list[str], goal_of: dict, reviewed: set,
           filtered: bool) -> dict:
    """Goal and input scope for the review; per-goal counts plus unclassified add up to the total."""
    counts = goals.breakdown(goal_of, reviewed)
    if goal_defs is None:
        note = ("No goals file, so every record is unclassified. Use --record to review an explicit set when your "
                "records mix goals; records are never assigned to a goal by ticker.")
    elif goal_ids:
        note = ("Only records linked to the selected goals (`hermes-trading goal link`). Unclassified records and "
                "fills without a decision record are left out of this review, never assigned by ticker.")
    else:
        note = ("All records. records_by_goal counts the records reviewed or open in this period, each once, "
                "under its linked goal or as unclassified; decisions.by_goal counts the decisions dated in the "
                "period. Records are never assigned to a goal by ticker.")
    retired = [g for g in goal_ids if goal_defs and goal_defs[g]["status"] == "retired"]
    return {**scope, "goal_ids": goal_ids, "goals": goals.goal_summary(goal_defs, goal_ids or (goal_defs or {})),
            "records_by_goal": counts, "unclassified_records": counts["unclassified"],
            "retired_goals_selected": retired, "filtered": filtered, "note": note}


def _questions(by_decision: dict, adherence_rows: list[dict], unmatched: list[dict], close_unknown: list[dict],
               closed: list[dict], coverage: dict, journal_state: str, evidence_superseded: list[dict]) -> list[dict]:
    out: list[dict] = []

    def ask(qid: str, text: str, ids: list[str] | None = None) -> None:
        out.append({"id": qid, "question": text, "evidence_ids": ids or []})

    if journal_state == "no_journal_records":
        ask("start-journal", "No decision records exist yet. Which decisions from this week can you record "
                             "(`hermes-trading review quick`)?")
    if journal_state == "journal_records_failed_integrity":
        ask("journal-integrity", "Every saved record failed the integrity check. Which file was edited after it was "
                                 "saved? Save corrections as new records with `supersedes`.")
    passes, waits = by_decision["pass"], by_decision["wait"]
    if (passes or waits) and not by_decision["enter"]:
        ask("pass-only-week", f"No entries this week ({len(passes)} pass, {len(waits)} wait). Which skip reason "
                              "came up most, and would you skip the same setups again?", passes + waits)
    elif passes:
        ask("passes", f"{len(passes)} pass(es) were recorded. Did any of them meet your written entry rules?", passes)
    unassessed = [r["record_id"] for r in adherence_rows if r["plan"] == "unassessed"]
    if unassessed:
        ask("adherence", f"{len(unassessed)} decision(s) have no plan-adherence evidence. Were they followed or "
                         "exceptions?", unassessed)
    flagged = [r["record_id"] for r in adherence_rows
               if (r["plan"], r["result"]) in (("exception", "gain"), ("followed", "loss"))]
    if flagged:
        ask("process-vs-result", "Some results and plan adherence point in different directions (a profitable "
                                 "exception or a losing trade that followed the plan). What would you repeat?",
            flagged)
    if unmatched:
        ask("unmatched-fills", f"{len(unmatched)} fill(s) have no decision record. Which decisions do they belong "
                               "to?", [f["fill"] for f in unmatched])
    if close_unknown:
        ask("close-date", f"{len(close_unknown)} closed trade(s) have no known close date. When did they close?",
            [c["record_id"] for c in close_unknown])
    missing_r = [c["record_id"] for c in closed if c["result_r"] is None]
    if missing_r:
        ask("missing-r", "Closed trades without a recorded R are left out of win rate and mean R. What was the R?",
            missing_r)
    if evidence_superseded:
        ask("evidence-superseded", "Evidence entries name records that were corrected later. Move them to the "
                                   "current record ids?", [e["record_id"] for e in evidence_superseded])
    if coverage["status"] != "covers_period":
        ask("broker-coverage", f"Broker data: {coverage['note']}. Capture again before relying on fill counts?")
    return out


# --- Markdown --------------------------------------------------------------------


def _goal_lines(scope: dict) -> list[str]:
    counts = scope.get("records_by_goal")
    if not counts or not counts["by_goal"] and not scope.get("goals"):
        return []
    names = {g["goal_id"]: g["name"] + (" (retired)" if g["status"] == "retired" else "") for g in scope["goals"]}
    parts = [f"{names.get(g, g)} {n}" for g, n in counts["by_goal"].items()]
    return [f"- Records by goal: {', '.join(parts) or 'none'}; unclassified {counts['unclassified']}; "
            f"total {counts['total']}"]


def render_markdown(data: dict) -> str:
    p, d, x, o = data["period"], data["decisions"], data["executions"], data["outcomes"]
    stats = o["r_stats"]
    prov = data["provenance"]
    lines = [
        f"# Weekly Trade Review: {p['from']} to {p['to']} ({p['timezone']}, both days included)",
        "",
        f"Output type: {data['output_type']}. As of {data['as_of']}. Format {data['format']}.",
        "",
        "## Sources and freshness",
        f"- Decision records: {prov['decision_records']['current']} current, "
        f"{prov['decision_records']['invalid']} failed the integrity check",
        f"- Broker: {prov['broker']['status']}; latest complete capture "
        f"{prov['broker']['latest_complete_capture_at'] or '-'} ({prov['broker']['note']})",
        f"- Evidence file: {prov['evidence']['file'] + ' sha256 ' + prov['evidence']['sha256'][:12] if prov['evidence'] else 'none'}",
        f"- Scope: {data['scope']['kind']}; goal ids {', '.join(data['scope']['goal_ids']) or '-'}; "
        f"unclassified records {data['scope']['unclassified_records']}",
        *_goal_lines(data["scope"]),
        f"- Activity: journal {data['activity']['journal']}; executions {data['activity']['executions']}",
        "",
        "## Decisions (by decision date)",
        f"- enter {d['counts']['enter']}, wait {d['counts']['wait']}, pass {d['counts']['pass']}",
        "- Evaluability: " + ", ".join(f"{k} {v}" for k, v in d["evaluability"].items()),
        f"- Superseded records left out: {len(d['superseded_excluded'])}",
        "",
        "## Executions (by fill date)",
        f"- Fills linked to a decision: {x['fills_linked']}"
        + (" (" + ", ".join(f"{k}: {v}" for k, v in x["fills_by_day"].items()) + ")" if x["fills_by_day"] else ""),
        f"- Fills with no decision record: {len(x['unmatched_fills'])}; contested: {len(x['contested_fills'])}",
        f"- {x['note']}",
        "",
        "## Outcomes (by close date)",
        f"- Closed in the period: {len(o['closed_in_period'])}"
        + "".join(f"\n  - {c['ticker']} {c['record_id']}: "
                  f"{'%gR' % c['result_r'] if c['result_r'] is not None else 'R not recorded'}, "
                  f"closed {c['close_date']} ({c['close_date_source']})" for c in o["closed_in_period"]),
        f"- Closed after the period: {len(o['closed_after_period'])}; close date unknown: "
        f"{len(o['close_date_unknown'])}; still open or outcome unknown: {len(o['open_or_unknown'])}",
    ]
    if stats["status"] == "computed":
        lines.append(f"- Win rate {stats['win_rate']['fraction']} and mean R {stats['mean_r']['fraction']} "
                     f"from {stats['sample_size']} trade(s) ({stats['source']}). {stats['note']}")
    else:
        lines.append(f"- Win rate and mean R: unavailable ({stats['note']})")
    lines += ["", "## Plan adherence (explicit evidence only)"]
    if data["adherence"]["matrix"]:
        for plan, results in data["adherence"]["matrix"].items():
            lines.append(f"- {plan}: " + ", ".join(f"{k} {v}" for k, v in results.items()))
    else:
        lines.append("- No decisions or closed trades in the period")
    lines += ["", "## Entry price vs plan"]
    compared = [r for r in data["execution_prices"]["rows"] if "difference" in r]
    for r in compared:
        lines.append(f"- {r['record_id']}: planned {r['planned_entry']} ({r['planned_source']}), filled "
                     f"{r['actual_entry_vwap']}, difference {r['difference']} ({r['difference_bps']} bps)")
    not_compared = [r for r in data["execution_prices"]["rows"] if r.get("status") == "not_compared"]
    if not_compared:
        lines.append(f"- Not compared: {len(not_compared)} (needs both a planned entry and complete fills)")
    if not compared and not not_compared:
        lines.append("- No entries in the period")
    if data["data_issues"]:
        lines += ["", "## Data issues"]
        lines += [f"- {i['record_id']}: evaluability {i['evaluability']}; broker check {i['broker_check']}; "
                  f"flags {', '.join(i['flags']) or '-'}" for i in data["data_issues"]]
    late = data["freshness"]["inputs_after_as_of"]
    if late["records"] or late["captures"]:
        lines += ["", f"Note: {len(late['records'])} record(s) and {late['captures']} capture(s) were saved after "
                      f"the as-of time and are included."]
    # Warnings stay above the questions: the combined report reuses this body up to that heading.
    if data["evidence_unmatched"]:
        lines += ["", f"Evidence entries for unknown records: {', '.join(data['evidence_unmatched'])}"]
    if data["invalid_records"]:
        lines += ["", f"WARNING: {len(data['invalid_records'])} record(s) failed the integrity check and were left out"]
    lines += ["", "## Questions for next week"]
    lines += [f"- {q['question']}" for q in data["follow_up_questions"]] or ["- None"]
    lines += ["", "## Human decision gate", data["human_decision_gate"], ""]
    return "\n".join(lines)
