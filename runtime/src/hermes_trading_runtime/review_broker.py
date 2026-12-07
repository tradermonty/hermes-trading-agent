"""Decision records next to captured broker fills (HERMES-06b).

Builds on the manual review (HERMES-06a, ``review``) and the run/ticket/broker
store (HERMES-05a, ``store``):

* An operator links a decision record to a broker order, a fill or a saved
  trade ticket. The link lives in the store's ``links`` table (kind
  ``record``); nothing is linked automatically.
* ``broker_summary`` recomputes the review denominators from the records and
  sets the linked fills next to each decision. A fill reached through several
  links (order, fill, ticket) counts once; a fill two records claim is
  reported as contested and counted for neither. Passes, waits, unassessable
  and expired records stay in the denominators. Broker fills nobody recorded
  a decision for are listed outside the denominator.
* What was known at decision time is copied from the write-once record and
  never replaced by later broker data; disagreements become flags.
* ``export_handoffs`` writes input files for the claude-trading-skills (CTS)
  trade-performance-coach, the decision-replay capture and a draft of rule
  experiment observations. Hermes runs none of them.
* ``export_share_candidates`` writes a local file of cases with account ids,
  credentials, personal paths and account-size amounts removed. The common
  case schema (CTS #713) is not available yet, so the file uses an internal
  format and says so. Nothing is posted anywhere.

Nothing here writes a record, a rule state, trader memory, the store's
observations or a broker.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import review
from .boundary import BROKER_SECRET_ENV_NAMES
from .review import NEW_YORK, ReviewError
from .store import Store, StoreError

RECORD_LINK_KINDS = ("order", "fill", "ticket")
BUY_SIDES = ("buy",)
SELL_SIDES = ("sell", "sell_short")
SHARE_FORMAT = "hermes-internal-decision-case/v1"
SHARE_CASE_FIELDS = (
    "case_id", "ticker", "setup", "decision_date", "decision", "evaluability", "alerted", "rationale",
    "skip_reason", "evidence_as_of", "outcome", "next_hypothesis", "broker",
)
REPLAY_REASON_MAX = 200  # CTS decision_replay.py MAX_REASON_CHARS
# review.ROOT_CAUSES -> trade-performance-coach postmortem.root_cause
COACH_ROOT_CAUSE = {
    "thesis": "thesis_quality",
    "execution": "execution",
    "environment": "market_environment",
    "randomness": "randomness",
    "undetermined": "unknown",
}


def _ny_date(instant: str) -> str:
    return datetime.fromisoformat(instant.replace("Z", "+00:00")).astimezone(ZoneInfo(NEW_YORK)).date().isoformat()


def _num(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _vwap(rows: list[dict]) -> Decimal | None:
    qty = sum((Decimal(r["qty"]) for r in rows), Decimal(0))
    if not qty:
        return None
    return sum((Decimal(r["qty"]) * Decimal(r["price"]) for r in rows), Decimal(0)) / qty


# --- linking -------------------------------------------------------------------


def link_record(state_dir: Path, record_id: str, kind: str, ident: str, *, linked_by: str,
                note: str | None = None) -> dict:
    """Link a current decision record to a broker order, a fill or a trade ticket."""
    if kind not in RECORD_LINK_KINDS:
        raise ReviewError(f"a record links to one of {', '.join(RECORD_LINK_KINDS)}; got {kind!r}")
    if not isinstance(linked_by, str) or not linked_by.strip():
        raise ReviewError("linked_by is required: who says this record and this broker item belong together")
    review.load_record(state_dir, record_id)  # exists and is intact
    by = review._superseded_by(state_dir).get(record_id)
    if by:
        raise ReviewError(f"{record_id} is superseded by {by}; link the current record")
    with Store(state_dir) as store:
        return store.link(("record", record_id), (kind, ident), created_by=linked_by.strip(), note=note)


def unlink(state_dir: Path, link_id: str, *, by: str, note: str | None = None) -> dict:
    with Store(state_dir) as store:
        row = store.conn.execute("SELECT a_kind, b_kind FROM links WHERE link_id = ?", (link_id,)).fetchone()
        if row is None or "record" not in (row["a_kind"], row["b_kind"]):
            raise StoreError(f"no record link {link_id}")
        return store.retract_link(link_id, retracted_by=by, note=note)


# --- reading the store --------------------------------------------------------------


def _head_map(records: list[dict]) -> dict[str, str]:
    """Each record id -> the live record at the end of its supersedes chain."""
    successor = {}
    for record in records:
        if record.get("supersedes"):
            successor.setdefault(record["supersedes"], record["record_id"])
    heads = {}
    for record in records:
        rid = record["record_id"]
        seen = {rid}
        while rid in successor and successor[rid] not in seen:
            rid = successor[rid]
            seen.add(rid)
        heads[record["record_id"]] = rid
    return heads


DECISION_TIME_FIELDS = ("ticker", "setup", "decision_date", "decision", "evidence_as_of", "evidence_ref",
                        "rationale", "skip_reason")


def _chains(records: list[dict], heads: dict[str, str]) -> dict[str, list[str]]:
    """Live record id -> its supersedes chain, oldest first."""
    by_id = {r["record_id"]: r for r in records}
    out: dict[str, list[str]] = {}
    for head in set(heads.values()):
        chain = [head]
        while True:
            prev = by_id[chain[0]].get("supersedes")
            if not prev or prev not in by_id or prev in chain:
                break
            chain.insert(0, prev)
        out[head] = chain
    return out


class _Broker:
    """Read-only lookups of fills behind links."""

    def __init__(self, store: Store):
        self.store = store
        self.db = store.conn

    def fill_row(self, key: str) -> dict | None:
        provider, environment, account_id, fid = key.split("/", 3)
        row = self.db.execute(
            "SELECT * FROM fills WHERE provider = ? AND environment = ? AND account_id = ? AND fill_id = ?",
            (provider, environment, account_id, fid)).fetchone()
        return dict(row) if row else None

    def order_fills(self, order_key: str) -> list[str]:
        provider, environment, account_id, oid = order_key.split("/", 3)
        rows = self.db.execute(
            "SELECT f.fill_id FROM fills f WHERE f.provider = ? AND f.environment = ? AND f.account_id = ? AND "
            "(f.order_id = ? OR f.order_id IN (SELECT o.order_id FROM orders o WHERE o.provider = f.provider AND "
            "o.environment = f.environment AND o.account_id = f.account_id AND o.parent_order_id = ?))",
            (provider, environment, account_id, oid, oid)).fetchall()
        return [f"{provider}/{environment}/{account_id}/{r['fill_id']}" for r in rows]

    def fills_of(self, kind: str, key: str) -> list[str]:
        if kind == "fill":
            return [key]
        if kind == "order":
            return self.order_fills(key)
        if kind == "ticket":
            out: list[str] = []
            for link in self.store.links_of("ticket", key):
                if link["kind"] in ("order", "fill"):
                    out += self.fills_of(link["kind"], link["id"])
            return out
        return []

    def orders_of(self, kind: str, key: str) -> set[str]:
        """Order keys a link reaches: the order and its bracket legs, a fill's order, a ticket's orders."""
        if kind == "order":
            provider, environment, account_id, oid = key.split("/", 3)
            legs = self.db.execute(
                "SELECT order_id FROM orders WHERE provider = ? AND environment = ? AND account_id = ? "
                "AND parent_order_id = ?", (provider, environment, account_id, oid)).fetchall()
            return {key} | {f"{provider}/{environment}/{account_id}/{r['order_id']}" for r in legs}
        if kind == "fill":
            row = self.fill_row(key)
            if row is None:
                return set()
            return {f"{row['provider']}/{row['environment']}/{row['account_id']}/{row['order_id']}"}
        if kind == "ticket":
            out: set[str] = set()
            for link in self.store.links_of("ticket", key):
                if link["kind"] in ("order", "fill"):
                    out |= self.orders_of(link["kind"], link["id"])
            return out
        return set()

    def order_symbol(self, order_key: str) -> str | None:
        provider, environment, account_id, oid = order_key.split("/", 3)
        row = self.db.execute(
            "SELECT symbol FROM orders WHERE provider = ? AND environment = ? AND account_id = ? AND order_id = ?",
            (provider, environment, account_id, oid)).fetchone()
        return row["symbol"] if row else None

    def gap_orders(self) -> set[str]:
        return {gap["order"] for gap in self.store.fill_gaps()}

    def all_fills(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM fills ORDER BY transaction_time, fill_id")]


def _fill_view(row: dict) -> dict:
    scope = f"{row['provider']}/{row['environment']}/{row['account_id']}"
    return {
        "fill": f"{scope}/{row['fill_id']}",
        "order": f"{scope}/{row['order_id']}",
        "symbol": row["symbol"],
        "side": row["side"],
        "qty": row["qty"],
        "price": row["price"],
        "transaction_time": row["transaction_time"],
        "first_capture_id": row["first_capture_id"],
    }


def _broker_block(fills: list[dict], contested: list[str], gaps: set[str], orders_reached: set[str],
                  symbols: set[str]) -> dict:
    buys = [f for f in fills if f["side"] in BUY_SIDES]
    sells = [f for f in fills if f["side"] in SELL_SIDES]
    buy_qty = sum((Decimal(f["qty"]) for f in buys), Decimal(0))
    sell_qty = sum((Decimal(f["qty"]) for f in sells), Decimal(0))
    net = buy_qty - sell_qty
    if not fills:
        position = "none"
    elif net > 0:
        position = "open"
    elif net == 0:
        position = "flat"
    else:
        position = "net_short"
    # Linked orders with no fills in the store are checked too: an order that
    # reports filled_qty > 0 and has no fill here is a gap, not "no data".
    orders = sorted({f["order"] for f in fills} | orders_reached)
    order_gaps = sorted(o for o in orders if o in gaps)
    buy_vwap, sell_vwap = _vwap(buys), _vwap(sells)
    return {
        "fills": fills,
        "contested_fills": contested,
        "buy_qty": _num(buy_qty),
        "sell_qty": _num(sell_qty),
        "net_qty": _num(net),
        "buy_vwap": _num(buy_vwap) if buy_vwap is not None else None,
        "sell_vwap": _num(sell_vwap) if sell_vwap is not None else None,
        "position": position,
        "first_fill_at": fills[0]["transaction_time"] if fills else None,
        "last_fill_at": fills[-1]["transaction_time"] if fills else None,
        "captures": sorted({f["first_capture_id"] for f in fills}),
        "symbols": sorted(symbols | {f["symbol"] for f in fills}),
        "orders": orders,
        "orders_with_fill_gaps": order_gaps,
        "complete": not order_gaps,
    }


def _flags(record: dict, broker: dict, corrected: bool) -> list[str]:
    flags = []
    any_fills = bool(broker["fills"] or broker["contested_fills"])
    outcome = record["outcome"]["status"]
    if corrected:
        flags.append("decision_fields_corrected")
    if broker["contested_fills"]:
        flags.append("contested_fills")
    if not broker["complete"]:
        flags.append("fills_incomplete")
    ticker = record["ticker"].strip().upper()
    if any((s or "").strip().upper() != ticker for s in broker["symbols"]):
        flags.append("symbol_mismatch")
    if record["decision"] == "enter" and not any_fills:
        flags.append("entered_without_fills")
    if record["decision"] != "enter" and any_fills:
        flags.append("fills_without_entry_decision")
    if broker["fills"]:
        if _ny_date(broker["first_fill_at"]) < record["decision_date"]:
            flags.append("fill_before_decision_date")
        if broker["complete"] and not broker["contested_fills"]:
            if outcome == "closed" and broker["position"] != "flat":
                flags.append("outcome_closed_but_position_open")
            if outcome == "open" and broker["position"] == "flat":
                flags.append("outcome_open_but_position_flat")
    return flags


def _check(record: dict, broker: dict, flags: list[str]) -> str:
    """consistent only when every linked fill is known, uncontested and agrees with the record."""
    if not broker["complete"]:
        return "incomplete"
    if not broker["fills"] and not broker["contested_fills"]:
        return "inconsistent" if "entered_without_fills" in flags else "no_broker_data"
    return "consistent" if not flags else "inconsistent"


def broker_summary(state_dir: Path, start: str | None = None, end: str | None = None) -> dict:
    """Review denominators with the linked broker fills, recomputed on every call."""
    base = review.summarize(state_dir, start=start, end=end)
    records, _invalid = review._all_records(state_dir)
    heads = _head_map(records)
    by_id = {r["record_id"]: r for r in records}
    in_window = set(base["record_ids"]["candidates"])

    claims: dict[str, set[str]] = {}
    via: dict[str, dict[str, set[str]]] = {}
    reached: dict[str, set[str]] = {}
    order_symbols: dict[str, set[str]] = {}
    unlinked: list[dict] = []
    with Store(state_dir) as store:
        broker = _Broker(store)
        gaps = broker.gap_orders()
        for record in records:
            head = heads[record["record_id"]]
            for link in store.links_of("record", record["record_id"]):
                for key in broker.fills_of(link["kind"], link["id"]):
                    claims.setdefault(key, set()).add(head)
                    via.setdefault(head, {}).setdefault(key, set()).add(link["kind"])
                for order_key in broker.orders_of(link["kind"], link["id"]):
                    reached.setdefault(head, set()).add(order_key)
                    symbol = broker.order_symbol(order_key)
                    if symbol:
                        order_symbols.setdefault(head, set()).add(symbol)
        rows = {key: broker.fill_row(key) for key in claims}
        # Fills of the orders a record reaches that the record does not claim.
        unclaimed: dict[str, list[str]] = {}
        for head, order_keys in reached.items():
            for order_key in order_keys:
                for key in broker.order_fills(order_key):
                    if head not in claims.get(key, set()):
                        unclaimed.setdefault(head, []).append(key)
        first, last = base["window"]["from"], base["window"]["to"]
        for row in broker.all_fills():
            view = _fill_view(row)
            if view["fill"] in claims:
                continue
            day = _ny_date(row["transaction_time"])
            if (first and day < first) or (last and day > last):
                continue
            unlinked.append(view)

    contested = {key: sorted(owners) for key, owners in claims.items() if len(owners) > 1}
    chains = _chains(records, heads)
    out_records = []
    for rid in base["record_ids"]["candidates"]:
        record = by_id[rid]
        root = by_id[chains[rid][0]]
        corrected = any(root.get(f) != record.get(f) for f in DECISION_TIME_FIELDS)
        mine = sorted((k for k, owners in claims.items() if rid in owners), key=lambda k: (rows[k]["transaction_time"], k))
        fills = [_fill_view(rows[k]) for k in mine if k not in contested]
        broker_block = _broker_block(fills, [k for k in mine if k in contested], gaps, reached.get(rid, set()),
                                     order_symbols.get(rid, set()))
        broker_block["order_fills_not_linked"] = sorted(set(unclaimed.get(rid, [])))
        flags = _flags(record, broker_block, corrected)
        if broker_block["order_fills_not_linked"]:
            flags.append("fills_partially_linked")
        root_missing = bool(root.get("supersedes"))  # its predecessor is gone or failed the integrity check
        if root_missing:
            flags.append("decision_root_unavailable")
        out_records.append({
            "record_id": rid,
            "ticker": record["ticker"],
            "setup": record["setup"],
            "decision": record["decision"],
            "evaluability": record["evaluability"],
            "outcome": record["outcome"],
            # From the first record of the supersedes chain, written at decision
            # time; corrections and later broker data are shown beside it.
            "at_decision": {
                "record_id": root["record_id"],
                # False when the chain's first record is missing or failed its integrity check:
                # these fields may then come from a correction.
                "verified": not root_missing,
                **{f: root.get(f) for f in DECISION_TIME_FIELDS},
                "recorded_at": root["recorded_at"],
                "record_sha256": review.sha256_file(review._record_path(state_dir, root["record_id"])),
            },
            "corrections": chains[rid][1:],
            "broker": broker_block,
            "linked_via": {k: sorted(v) for k, v in sorted(via.get(rid, {}).items())},
            "flags": flags,
            "broker_check": _check(record, broker_block, flags),
        })

    def ids(pred) -> list[str]:  # noqa: ANN001
        return [r["record_id"] for r in out_records if pred(r)]

    def has_fills(r: dict) -> bool:
        # Contested fills count for neither record; they have their own count.
        return bool(r["broker"]["fills"])

    extra = {
        "records_with_fills": ids(has_fills),
        "entered_with_fills": ids(lambda r: r["decision"] == "enter" and has_fills(r)),
        "entered_without_fills": ids(lambda r: r["decision"] == "enter" and not has_fills(r)
                                     and not r["broker"]["contested_fills"]),
        "not_entered_with_fills": ids(lambda r: r["decision"] != "enter" and has_fills(r)),
        "broker_consistent": ids(lambda r: r["broker_check"] == "consistent"),
        "broker_incomplete": ids(lambda r: r["broker_check"] == "incomplete"),
        "broker_inconsistent": ids(lambda r: r["broker_check"] == "inconsistent"),
    }
    counts = dict(base["counts"])
    counts.update({name: len(v) for name, v in extra.items()})
    counts.update({
        "fills_counted": len({k for k, owners in claims.items() if owners & in_window and k not in contested}),
        "contested_fills": len([k for k, owners in contested.items() if set(owners) & in_window]),
        "unlinked_fills_in_window": len(unlinked),
    })
    return {
        **base,
        "label": "Decision records with the broker fills an operator linked; recomputed on every call",
        "counts": counts,
        "record_ids": {**base["record_ids"], **extra},
        "records": out_records,
        "contested": {k: v for k, v in sorted(contested.items()) if set(v) & in_window},
        "unlinked_fills": unlinked,
        "broker_note": (
            "Fills are counted once however many links reach them; a fill two records claim is contested and "
            "counted for neither record. Broker fills with no linked record are outside the denominator: save "
            "a decision record (manual trades too) and link it to bring them in. Decision-time fields come "
            "from the record and are never replaced by later broker data. 'consistent' needs every fill of "
            "the linked orders in the store."),
    }


def render_broker_summary_text(summary: dict) -> str:
    c = summary["counts"]
    lines = [review.render_summary_text(summary), "",
             "Broker fills linked to decision records",
             f"Fills counted once: {c['fills_counted']}; contested: {c['contested_fills']}; "
             f"broker fills with no record in the window: {c['unlinked_fills_in_window']}",
             f"Records with fills {c['records_with_fills']}: entered with fills {c['entered_with_fills']}, "
             f"entered without fills {c['entered_without_fills']}, not entered but with fills "
             f"{c['not_entered_with_fills']}",
             f"Broker check: consistent {c['broker_consistent']}, incomplete {c['broker_incomplete']}, "
             f"inconsistent {c['broker_inconsistent']}"]
    for r in summary["records"]:
        flags = ", ".join(r["flags"]) or "-"
        lines.append(f"  {r['record_id']} {r['ticker']} {r['decision']}: {r['broker_check']} "
                     f"(position {r['broker']['position']}; flags {flags})")
    lines.append(summary["broker_note"])
    return "\n".join(lines)


# --- hand-offs ------------------------------------------------------------------------


def _new_dir(parent: Path, prefix: str) -> Path:
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp = review._new_id(prefix)
    folder = parent / stamp
    folder.mkdir(mode=0o700)
    return folder


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    review._write_new(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _latest_reviews(state_dir: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    folder = state_dir / "reviews" / "reviews"
    for path in sorted(folder.glob("rev-*.json")) if folder.is_dir() else []:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and isinstance(data.get("record_id"), str):
            out[data["record_id"]] = data  # sorted by id, which starts with the time: last wins
    return out


def _one_line(text: str | None) -> str:
    line = " ".join((text or "").split())
    return line[:REPLAY_REASON_MAX] or "not recorded"


def _coach_input(entry: dict, record: dict, rev: dict | None) -> dict:
    result_r = record["outcome"]["result_r"]
    data: dict[str, Any] = {
        "review_type": "single_trade",
        "trade_id": entry["record_id"],
        "ticker": record["ticker"],
        "outcome": "win" if result_r > 0 else "loss" if result_r < 0 else "breakeven",
        "planned": {"thesis": record["rationale"]},
    }
    broker = entry["broker"]
    if entry["broker_check"] == "consistent" and broker["buy_vwap"] and broker["sell_vwap"]:
        # The first fill opens the trade: a sell first is a short, entered at the sell price.
        short = broker["fills"][0]["side"] in SELL_SIDES
        entry_px, exit_px = (broker["sell_vwap"], broker["buy_vwap"]) if short else (broker["buy_vwap"],
                                                                                     broker["sell_vwap"])
        data["actual"] = {"entry": float(entry_px), "exit": float(exit_px)}
    if rev:
        data["postmortem"] = {"root_cause": COACH_ROOT_CAUSE.get(rev.get("root_cause"), "unknown"),
                              "notes": [rev["lesson"]] if rev.get("lesson") else []}
    if record["outcome"].get("notes"):
        data["journal"] = {"reflection": record["outcome"]["notes"]}
    return data


def _replay_open(decision_date: str, now: datetime) -> bool:
    """CTS decision_replay.py capture accepts decisions only from the decision date
    until the next weekday starts (New York): a guard against hindsight."""
    day = date.fromisoformat(decision_date)
    nxt = day + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return day <= now.astimezone(ZoneInfo(NEW_YORK)).date() < nxt


def export_handoffs(state_dir: Path, out_dir: Path, start: str | None = None, end: str | None = None,
                    *, now: datetime | None = None) -> dict:
    """Write CTS input files to a new folder under *out_dir*. Runs nothing."""
    now = now or review._now()
    summary = broker_summary(state_dir, start=start, end=end)
    all_records = review._all_records(state_dir)[0]
    records = {r["record_id"]: r for r in all_records}
    heads = _head_map(all_records)
    # A review of an earlier record in the chain still belongs to the current one.
    reviews: dict[str, dict] = {}
    for rid, rev in _latest_reviews(state_dir).items():
        head = heads.get(rid, rid)
        if head not in reviews or str(rev.get("review_id", "")) > str(reviews[head].get("review_id", "")):
            reviews[head] = rev
    folder = _new_dir(Path(out_dir), "handoff")
    files: list[dict] = []
    skipped: list[dict] = []

    for entry in summary["records"]:
        record = records[entry["record_id"]]
        if record["decision"] != "enter" or record["outcome"]["status"] != "closed" \
                or record["outcome"]["result_r"] is None:
            continue
        path = folder / "coach" / f"{entry['record_id']}.json"
        _write_json(path, _coach_input(entry, record, reviews.get(entry["record_id"])))
        files.append({"kind": "coach_input", "path": str(path), "record_id": entry["record_id"]})

    by_date: dict[str, dict[str, dict]] = {}
    for entry in summary["records"]:
        record = records[entry["record_id"]]
        if "vcp" not in record["setup"].lower():
            continue
        day = by_date.setdefault(record["decision_date"], {})
        if record["ticker"] in day:
            skipped.append({"record_id": entry["record_id"],
                            "reason": f"second {record['ticker']} decision on {record['decision_date']}; "
                                      "decision replay takes one decision per symbol"})
            continue
        day[record["ticker"]] = {"symbol": record["ticker"], "decision": record["decision"],
                                 "reason": _one_line(record["skip_reason"] or record["rationale"])}
    for day, rows in sorted(by_date.items()):
        if not _replay_open(day, now):
            skipped.append({"decision_date": day, "symbols": sorted(rows),
                            "reason": "decision_replay.py capture accepts decisions only until the next weekday "
                                      "after the decision date (New York); this date has passed"})
            continue
        path = folder / "replay" / f"decisions-{day}.json"
        _write_json(path, list(rows.values()))
        files.append({"kind": "replay_decisions", "path": str(path), "decision_date": day})

    # Every current record, whatever --from/--to say: the rule's own window decides.
    live = [records[rid] for rid in review.summarize(state_dir)["record_ids"]["candidates"]]
    for rule in review.load_rules(state_dir).values():
        if rule.status != "trial":
            continue
        if not rule.source_review:
            skipped.append({"rule_id": rule.rule_id,
                            "reason": "proposed without a review, so it has no experiment window; start one with "
                                      "review_rule_experiment.py start and record occasions there"})
            continue
        source = (state_dir / "reviews" / "reviews" / f"{rule.source_review}.json")
        try:
            window = json.loads(source.read_text(encoding="utf-8"))["next_experiment"]["window"]
            first_day, last_day = str(window["start"]), str(window["end"])
        except (OSError, ValueError, KeyError, TypeError):
            skipped.append({"rule_id": rule.rule_id, "reason": "source review unreadable; no window"})
            continue
        rows = [{"occasion_id": r["record_id"], "date": r["decision_date"], "decision": r["decision"],
                 "assessment": None, "session": None, "evidence_ref": r["record_id"]}
                for r in live if first_day <= r["decision_date"] <= last_day]
        path = folder / "experiments" / f"{rule.rule_id}.observations.draft.json"
        _write_json(path, {
            "draft": True,
            "rule_id": rule.rule_id,
            "rule_text": rule.text,
            "window": window,
            "note": ("Draft only. Fill assessment (followed, exception, not_applicable, unassessed) and session "
                     "for each occasion yourself, drop occasions the rule does not cover, then pass the "
                     "observations list to review_rule_experiment.py review. CTS refuses a null assessment, and "
                     "rows outside the plan's own start_date..end_date (set by review_rule_experiment.py start "
                     "on the day you run it), so align the plan with this window or drop those rows."),
            "observations": rows,
        })
        files.append({"kind": "rule_experiment_draft", "path": str(path), "rule_id": rule.rule_id})

    manifest = {
        "folder": str(folder),
        "created_at": review._now().isoformat(),
        "output_type": "journal",
        "delivery": "handoff_only",
        "window": summary["window"],
        "files": files,
        "skipped": skipped,
        "invalid_records": summary["invalid_records"],
        "handoffs": [
            {"skill": "trade-performance-coach", "delivery": "handoff_only",
             "command": "python3 skills/trade-performance-coach/scripts/review_trade_performance.py "
                        "--input <coach/RECORD.json> --output-dir <dir>"},
            {"skill": "stockbee-setup-fluency-trainer", "delivery": "handoff_only",
             "command": "python3 skills/stockbee-setup-fluency-trainer/scripts/decision_replay.py capture "
                        "--screener-json <vcp-screener report for that date> --decisions "
                        "<replay/decisions-DATE.json> --market-gate <gate>",
             "requirements": ("Run capture on the decision date or before the next weekday starts (New York); "
                              "the file lists only the symbols you recorded, and capture needs one row for "
                              "every candidate in the screener report, so add the rest first.")},
            {"skill": "pre-trade-discipline-gate", "delivery": "handoff_only",
             "command": "python3 skills/pre-trade-discipline-gate/scripts/review_rule_experiment.py review "
                        "--plan <plan.json> --observations <your completed observations list>"},
        ],
        "learning_note": ("Hermes runs none of these. Bring a coach or replay finding back as a rule candidate "
                          "(`hermes-trading review rules propose`, starts as proposed); only a person moves it "
                          "to trial, adopted or rejected."),
    }
    _write_json(folder / "manifest.json", manifest)
    return manifest


# --- share candidates -------------------------------------------------------------------

_REDACTIONS = (
    (re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"), "[id]"),
    (re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}"), "[email]"),
    (re.compile(r"(?:(?<=\s)|^)(?:[A-Za-z]:\\|\\\\)\S+"), "[path]"),
    (re.compile(r"(?:(?<=\s)|^|(?<=[(\"']))(?:~|/(?:Users|home|private|var|tmp|mnt|Volumes|root|opt|srv))/\S*"),
     "[path]"),
    (re.compile(r"\b(?:PK|AK|CK|SK)[A-Z0-9]{12,}\b"), "[credential]"),
    (re.compile(r"\b[A-Z]{2}\d[A-Z0-9]{6,}\b"), "[account]"),
    (re.compile(r"\b[A-Za-z0-9_\-+/=]{32,}\b"), "[token]"),
    # Long digit runs: numeric account numbers and similar identifiers.
    (re.compile(r"(?<![\d.,])\d{8,}(?![\d.,])"), "[number]"),
    # Account-size amounts: a currency sign or code with 1,000 and up, or with a
    # k / m / bn suffix, and numbers of that size followed by a currency word.
    (re.compile(
        r"(?i)(?:[A-Z]{0,2}[$\u20ac\u00a3\u00a5]|\b(?:USD|EUR|GBP|JPY|CAD|AUD)\b)\s?"
        r"(?:\d{1,3}(?:[,.\s]\d{3}(?!\d))+(?:[.,]\d+)?|\d{4,}(?:[.,]\d+)?|\d+(?:[.,]\d+)?\s?(?:k|m|mm|bn|b|million|billion)\b)"
        r"|\b(?:\d{1,3}(?:,\d{3})+|\d{4,})(?:\.\d+)?\s?(?:USD|EUR|GBP|JPY|dollars?|yen)\b"
        r"|\b\d+(?:\.\d+)?\s?(?:k|m|million|billion)\s?(?:USD|dollars?)\b"),
     "[amount]"),
)


# Known values this long (account ids and numbers, secrets, paths) are matched
# anywhere, also inside a longer word; shorter ones (an alias, the user name)
# only as whole words, so ordinary words that contain them survive.
SUBSTRING_MIN = 8
GENERIC_ALIAS_WORDS = frozenset({"paper", "live", "main", "test", "default", "primary", "account", "trading",
                                 "broker", "alpaca", "personal"})


def _value_pattern(value: str) -> re.Pattern:
    if len(value) >= SUBSTRING_MIN:
        return re.compile(re.escape(value), re.IGNORECASE)
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(value) + r"(?![A-Za-z0-9])", re.IGNORECASE)


def redact_text(text: str | None, known: set[str]) -> str | None:
    if text is None:
        return None
    for value in sorted(known, key=len, reverse=True):
        text = _value_pattern(value).sub("[redacted]", text)
    for pattern, label in _REDACTIONS:
        text = pattern.sub(label, text)
    return text


def _known_sensitive(state_dir: Path, env: Mapping[str, str]) -> set[str]:
    values = {str(state_dir), str(Path.home())}
    if len(Path.home().name) >= 3:
        values.add(Path.home().name)  # the OS user name, also outside a path
    for name in BROKER_SECRET_ENV_NAMES:
        if len(env.get(name, "")) >= 8:
            values.add(env[name])
    with Store(state_dir) as store:
        for table, cols in (("captures", ("account_id", "account_alias")), ("fills", ("account_id",)),
                            ("orders", ("account_id",))):
            for col in cols:
                for row in store.conn.execute(f"SELECT DISTINCT {col} FROM {table}"):  # noqa: S608
                    value = str(row[0] or "")
                    # A few generic alias words ("paper") would erase that word everywhere;
                    # every other alias is redacted as a whole word.
                    if len(value) >= 4 and value.lower() not in GENERIC_ALIAS_WORDS:
                        values.add(value)
        # Account numbers are only in the capture manifests kept as originals.
        for row in store.conn.execute("SELECT stored_path FROM originals WHERE name = 'manifest.json'"):
            try:
                stored = Path(row[0])
                stored = stored if stored.is_absolute() else store.state_dir / stored
                manifest = json.loads(stored.read_text(encoding="utf-8"))
                number = manifest["account"]["account_number"]
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if isinstance(number, str) and len(number) >= 4:
                values.add(number)
    return {v for v in values if v and v != "/"}


def export_share_candidates(state_dir: Path, out_path: Path, start: str | None = None, end: str | None = None,
                            env: Mapping[str, str] | None = None) -> dict:
    """Write de-identified decision cases to *out_path* (new file, 0600). Posts nothing."""
    env = os.environ if env is None else env
    summary = broker_summary(state_dir, start=start, end=end)
    records = {r["record_id"]: r for r in review._all_records(state_dir)[0]}
    known = _known_sensitive(state_dir, env)
    cases = []
    for entry in summary["records"]:
        record = records[entry["record_id"]]
        outcome = record["outcome"]
        cases.append({
            "case_id": "case-" + hashlib.sha256(entry["record_id"].encode()).hexdigest()[:12],
            "ticker": redact_text(record["ticker"], known),
            "setup": redact_text(record["setup"], known),
            "decision_date": record["decision_date"],
            "decision": record["decision"],
            "evaluability": record["evaluability"],
            "alerted": record["alerted"],
            "rationale": redact_text(record["rationale"], known),
            "skip_reason": redact_text(record["skip_reason"], known),
            "evidence_as_of": record.get("evidence_as_of"),
            "outcome": {"status": outcome["status"], "result_r": outcome["result_r"],
                        "notes": redact_text(outcome.get("notes"), known)},
            "next_hypothesis": redact_text(record.get("next_hypothesis"), known),
            # Whether broker fills back the decision; no quantities, prices or accounts.
            "broker": {"fills_linked": bool(entry["broker"]["fills"]), "check": entry["broker_check"],
                       "flags": entry["flags"]},
        })
    data = {
        "format": SHARE_FORMAT,
        "formal_case_schema": None,
        "compatibility_note": ("Internal Hermes format. The common decision case schema (CTS #713) is not "
                               "available yet; this file does not claim to follow it."),
        "created_at": review._now().isoformat(),
        "window": summary["window"],
        "posted": False,
        "review_before_sharing": True,
        "removed": ("Left out: record ids, source and evidence references, account ids, aliases, quantities, "
                    "prices and fills. Free text is redacted by pattern (known account values, broker secrets, "
                    "ids, tokens, e-mail, personal paths, long numbers, currency amounts of 1,000 and up). "
                    "Patterns can miss things: read every case before sharing."),
        "invalid_records": len(summary["invalid_records"]),
        "cases": cases,
    }
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    # Check the free text the operator wrote, where a value can hide; keys and
    # fixed notes are this module's own words.
    free = json.dumps([[c["ticker"], c["setup"], c["rationale"], c["skip_reason"], c["outcome"]["notes"],
                        c["next_hypothesis"]] for c in cases], ensure_ascii=False)
    # Long values are checked over the whole file, short ones over the free text.
    leaked = sorted(v for v in known if _value_pattern(v).search(text if len(v) >= SUBSTRING_MIN else free)) + sorted(
        rid for rid in records if rid in text)
    if leaked:
        raise ReviewError(f"refusing to write {out_path}: {len(leaked)} sensitive value(s) survived redaction")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    return {"path": str(out_path), "cases": len(cases), "format": SHARE_FORMAT, "posted": False,
            "invalid_records": summary["invalid_records"]}


def default_export_dir(state_dir: Path) -> Path:
    return state_dir / "reviews" / "exports"


def default_share_path(state_dir: Path) -> Path:
    return default_export_dir(state_dir) / f"{review._new_id('share')}.json"


__all__ = [
    "RECORD_LINK_KINDS", "SHARE_CASE_FIELDS", "SHARE_FORMAT", "broker_summary", "default_export_dir",
    "default_share_path", "export_handoffs", "export_share_candidates", "link_record", "redact_text",
    "render_broker_summary_text", "unlink",
]
