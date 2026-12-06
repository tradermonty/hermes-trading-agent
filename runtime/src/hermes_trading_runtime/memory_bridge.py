"""Broker fills → trader-memory-core lifecycle, without double counting (HERMES-05b).

Three steps, each safe to repeat:

``plan``
    Reads the fills already in the store (HERMES-05a) and the operator's
    links. A fill counts for a thesis only when the operator linked the
    fill, its order, its bracket parent, or a ticket linked to that order,
    to the thesis. Nothing is guessed from the symbol. Each attributed fill
    becomes, at most once, one lifecycle call in the ``memory_ops`` outbox:

    * the first buy order of a thesis → one ``open-position`` with the
      summed quantity and volume-weighted price of that order's fills, once
      the broker reports the order final and the known fills add up to its
      ``filled_qty``;
    * each sell fill → one ``trim`` (a partial exit; the trim that sells the
      rest closes the thesis inside trader-memory-core).

    Fills are keyed by the broker's activity id, so a cumulative
    ``filled_qty`` is never read as a new fill.

``apply``
    Sends ``pending`` calls in order, one thesis at a time. Before each call
    the thesis is read and kept with the op, and the op is committed as
    ``in_flight``. Afterwards the op becomes ``applied``. If the process
    stops in between, the next ``apply`` (or ``status``) re-reads the thesis:

    * unchanged since the copy taken before the call → the call did not
      happen; the op goes back to ``pending``;
    * changed by exactly the expected entry → ``applied``;
    * anything else → ``unknown``, and nothing is sent again until a person
      runs ``memory resolve``.

    The pinned trader-memory-core has no event id or "was this applied"
    query, so this read-back is the only check. A call that is refused with
    the thesis unchanged is ``rejected`` and waits for a person as well.

``status``
    Compares, per account and symbol, the broker position of the latest
    complete capture, the thesis in memory and the attributed fills, and
    says ``matched`` only when every input is present and agrees.

States (work order terms): a fill row in the store is *captured*; an op row
is *normalized* (``normalized`` while a precondition is missing, ``pending``
when it can be sent: *waiting for CTS*); ``applied`` is *reflected*;
``in_flight`` / ``unknown`` are *result unknown*.
"""
from __future__ import annotations

import fcntl
import json
import os
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any

from .memory_client import MemoryClient, MemoryError_, ThesisNotFound
from .store import ConflictError, Store, StoreError, canonical_json, check_id, iso, sha256_bytes

# Broker order states after which no more fills arrive.
FINAL_ORDER_STATES = ("filled", "canceled", "cancelled", "expired", "done_for_day", "rejected", "replaced", "stopped")
OPEN_STATES = ("normalized", "pending")
ATTENTION_STATES = ("in_flight", "unknown", "rejected")
PRICE_PLACES = Decimal("0.000001")
LOCK_NAME = "memory-bridge.lock"
ACCOUNT_BINDING_NOTE = (
    "trader-memory-core has no account binding or complete export (CTS #493): which account a thesis "
    "belongs to comes from the operator's links in this store, not from memory"
)


class BridgeBusy(StoreError):
    """Another memory bridge command holds the lock for this state dir."""


# -- helpers -------------------------------------------------------------------


def _dec(text: str) -> Decimal:
    return Decimal(text)


def _txt(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return "0" if text in ("-0", "") else text


def _num(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return None


def thesis_sha(thesis: dict) -> str:
    return sha256_bytes(canonical_json(thesis).encode())


@contextmanager
def bridge_lock(store: Store) -> Iterator[int]:
    """One memory bridge command at a time per state dir (non-blocking).

    Yields the lock's file descriptor. The CTS client passes it on to the
    lifecycle process, so the lock stays held until that process ends even
    if this one is killed: a later command cannot read the thesis back while
    an orphaned call may still write it.
    """
    path = store.path.parent / LOCK_NAME
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BridgeBusy("another `hermes-trading memory` command is running for this state dir") from None
        yield fd
    finally:
        os.close(fd)


def _hand_lock_to(client: MemoryClient, fd: int) -> None:
    if hasattr(client, "inherit_fds"):
        client.inherit_fds = (fd,)


# -- attribution -----------------------------------------------------------------


@dataclass
class Fill:
    key: str
    scope: str
    fill_id: str
    order_id: str
    root_order: str
    symbol: str
    side: str
    qty: Decimal
    price: Decimal
    time: str


@dataclass
class Plan:
    created: list[str] = field(default_factory=list)
    already_known: int = 0
    unassigned: list[dict] = field(default_factory=list)
    held: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    promoted: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"created": self.created, "already_known": self.already_known, "promoted": self.promoted,
                "unassigned_fills": self.unassigned, "held": self.held, "conflicts": self.conflicts}


def _load_fills(store: Store) -> list[Fill]:
    out = []
    for row in store.conn.execute("SELECT f.*, o.parent_order_id FROM fills f LEFT JOIN orders o ON "
                                  "o.provider = f.provider AND o.environment = f.environment AND "
                                  "o.account_id = f.account_id AND o.order_id = f.order_id "
                                  "ORDER BY f.transaction_time, f.fill_id"):
        scope = f"{row['provider']}/{row['environment']}/{row['account_id']}"
        root = row["parent_order_id"] or row["order_id"]
        out.append(Fill(key=f"{scope}/{row['fill_id']}", scope=scope, fill_id=row["fill_id"],
                        order_id=row["order_id"], root_order=f"{scope}/{root}", symbol=row["symbol"],
                        side=row["side"].lower(), qty=_dec(row["qty"]), price=_dec(row["price"]),
                        time=row["transaction_time"]))
    return out


def _theses_for(store: Store, fill: Fill) -> set[str]:
    """Theses the operator linked to this fill, its order, its parent, or a ticket of that order."""
    found: set[str] = set()
    orders = {f"{fill.scope}/{fill.order_id}", fill.root_order}
    refs = [("fill", fill.key)] + [("order", o) for o in orders]
    for kind, key in refs:
        for link in store.links_of(kind, key):
            if link["kind"] == "thesis":
                found.add(link["id"])
            elif link["kind"] == "ticket" and kind == "order":
                found.update(x["id"] for x in store.links_of("ticket", link["id"]) if x["kind"] == "thesis")
    return found


def _order_row(store: Store, order_key: str) -> dict | None:
    provider, environment, account_id, oid = order_key.split("/", 3)
    row = store.conn.execute("SELECT * FROM orders WHERE provider = ? AND environment = ? AND account_id = ? "
                             "AND order_id = ?", (provider, environment, account_id, oid)).fetchone()
    return dict(row) if row else None


def _order_fill_total(store: Store, order_key: str) -> Decimal:
    provider, environment, account_id, oid = order_key.split("/", 3)
    rows = store.conn.execute("SELECT qty FROM fills WHERE provider = ? AND environment = ? AND account_id = ? "
                              "AND order_id = ?", (provider, environment, account_id, oid)).fetchall()
    return sum((_dec(r["qty"]) for r in rows), Decimal(0))


def _log(db, op_key: str, from_state: str | None, to_state: str, actor: str, detail: str | None, at: str) -> None:  # noqa: ANN001
    db.execute("INSERT INTO memory_op_log (op_key, at, from_state, to_state, actor, detail) VALUES (?, ?, ?, ?, ?, ?)",
               (op_key, at, from_state, to_state, actor, detail))


def _set_state(store: Store, db, op_key: str, to_state: str, *, actor: str, detail: str | None = None,  # noqa: ANN001
               hold_reason: str | None = None, **extra: Any) -> None:
    row = db.execute("SELECT state FROM memory_ops WHERE op_key = ?", (op_key,)).fetchone()
    now = iso(store.now())
    cols = ["state = ?", "updated_at = ?", "hold_reason = ?", "detail = ?"]
    vals: list[Any] = [to_state, now, hold_reason, detail]
    for name, value in extra.items():
        cols.append(f"{name} = ?")
        vals.append(value)
    db.execute(f"UPDATE memory_ops SET {', '.join(cols)} WHERE op_key = ?", (*vals, op_key))  # noqa: S608
    _log(db, op_key, row["state"], to_state, actor, detail or hold_reason, now)


def _insert_op(store: Store, db, *, op_key: str, thesis_id: str, kind: str, scope: str, symbol: str,  # noqa: ANN001
               sources: list[str], args: dict, seq_time: str) -> bool:
    body = canonical_json(args)
    digest = sha256_bytes(body.encode())
    row = db.execute("SELECT args_sha256, source_fills FROM memory_ops WHERE op_key = ?", (op_key,)).fetchone()
    if row is not None:
        if row["args_sha256"] != digest or row["source_fills"] != canonical_json(sources):
            raise ConflictError(f"memory op {op_key} was derived before with different content")
        return False
    now = iso(store.now())
    db.execute("INSERT INTO memory_ops (op_key, thesis_id, op_kind, scope, symbol, source_fills, args, args_sha256, "
               "seq_time, state, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'normalized', ?, ?)",
               (op_key, thesis_id, kind, scope, symbol, canonical_json(sources), body, digest, seq_time, now, now))
    _log(db, op_key, None, "normalized", "plan", None, now)
    return True


def plan(store: Store) -> Plan:
    """Derive lifecycle calls from attributed fills. Repeating it adds nothing."""
    with bridge_lock(store):
        return _plan(store)


def _plan(store: Store) -> Plan:
    result = Plan()
    fills = _load_fills(store)
    by_group: dict[tuple[str, str], list[tuple[Fill, set[str]]]] = defaultdict(list)
    for f in fills:
        theses = _theses_for(store, f)
        if not theses:
            result.unassigned.append({"fill": f.key, "symbol": f.symbol, "side": f.side, "qty": _txt(f.qty),
                                      "price": _txt(f.price), "transaction_time": f.time,
                                      "reason": "no thesis link (a manual trade, or not linked yet)"})
            continue
        by_group[(f.scope, f.symbol)].append((f, theses))

    for (scope, symbol), items in sorted(by_group.items()):
        theses = set().union(*(t for _, t in items))
        if len(theses) > 1:
            # The comparator supports one managed thesis per account and symbol.
            for f, _ in items:
                result.held.append({"fill": f.key, "symbol": symbol, "theses": sorted(theses),
                                    "reason": "more than one thesis linked to this account and symbol; "
                                              "not attributed automatically"})
            continue
        (thesis_id,) = theses
        check_id(thesis_id, "thesis_id")
        _plan_thesis(store, result, thesis_id, scope, symbol, [f for f, _ in items])
    _refresh_holds(store, result)
    return result


def _plan_thesis(store: Store, result: Plan, thesis_id: str, scope: str, symbol: str, fills: list[Fill]) -> None:
    buys = [f for f in fills if f.side == "buy"]
    sells = [f for f in fills if f.side in ("sell", "sell_short")]
    entry_key = f"{thesis_id}:open_position"
    existing_entry = store.conn.execute("SELECT source_fills FROM memory_ops WHERE op_key = ?", (entry_key,)).fetchone()
    entry_root = None
    if existing_entry is not None:
        first = json.loads(existing_entry["source_fills"])[0]
        entry_root = next((f.root_order for f in buys if f.key == first), None)
    elif buys:
        entry_root = buys[0].root_order
    if entry_root is not None:
        entry_fills = [f for f in buys if f.root_order == entry_root]
        for f in buys:
            if f.root_order != entry_root:
                result.held.append({"fill": f.key, "symbol": symbol, "thesis": thesis_id,
                                    "reason": "a second buy order for the same thesis; trader-memory-core has "
                                              "no add-to-position call, so it is not applied"})
        if existing_entry is not None:
            result.already_known += 1
        else:
            order_keys = sorted({f"{f.scope}/{f.order_id}" for f in entry_fills})
            reason = None
            for key in order_keys:
                order = _order_row(store, key)
                if order is None or (order["status"] or "").lower() not in FINAL_ORDER_STATES:
                    reason = f"entry order {key} is not final yet ({order['status'] if order else 'not seen'})"
                    break
                if _num(order["filled_qty"]) != _order_fill_total(store, key):
                    reason = (f"entry order {key} reports filled_qty {order['filled_qty']} but the store has "
                              f"{_txt(_order_fill_total(store, key))} in fills (fill gap)")
                    break
            if reason:
                for f in entry_fills:
                    result.held.append({"fill": f.key, "symbol": symbol, "thesis": thesis_id, "reason": reason})
            else:
                qty = sum((f.qty for f in entry_fills), Decimal(0))
                vwap = (sum((f.qty * f.price for f in entry_fills), Decimal(0)) / qty).quantize(
                    PRICE_PLACES, rounding=ROUND_HALF_EVEN)
                args = {"shares": _txt(qty), "price": _txt(vwap), "actual_date": entry_fills[0].time,
                        "reason": f"broker fills of order {entry_root.rsplit('/', 1)[1]} ({len(entry_fills)} fill(s))"}
                with store.tx() as db:
                    _insert_op(store, db, op_key=entry_key, thesis_id=thesis_id, kind="open_position", scope=scope,
                               symbol=symbol, sources=[f.key for f in entry_fills], args=args,
                               seq_time=entry_fills[0].time)
                result.created.append(entry_key)
    for f in sells:
        if f.side == "sell_short":
            result.held.append({"fill": f.key, "symbol": symbol, "thesis": thesis_id,
                                "reason": "short sale; trader-memory-core equity accounting is long-only"})
            continue
        key = f"{thesis_id}:trim:{f.key}"
        args = {"shares_sold": _txt(f.qty), "price": _txt(f.price), "date": f.time,
                "reason": f"broker fill {f.fill_id}"}
        try:
            with store.tx() as db:
                created = _insert_op(store, db, op_key=key, thesis_id=thesis_id, kind="trim", scope=scope,
                                     symbol=symbol, sources=[f.key], args=args, seq_time=f.time)
        except ConflictError as exc:
            result.conflicts.append({"op": key, "error": str(exc)})
            continue
        if created:
            result.created.append(key)
        else:
            result.already_known += 1


def _refresh_holds(store: Store, result: Plan) -> None:
    """Move ops between normalized and pending as their preconditions change."""
    rows = store.conn.execute("SELECT * FROM memory_ops WHERE state IN ('normalized', 'pending') "
                              "ORDER BY thesis_id, seq_time, op_key").fetchall()
    for row in rows:
        reason = _precondition(store, dict(row))
        target = "normalized" if reason else "pending"
        if target != row["state"] or (reason or None) != row["hold_reason"]:
            with store.tx() as db:
                _set_state(store, db, row["op_key"], target, actor="plan", hold_reason=reason)
            if target == "pending":
                result.promoted.append(row["op_key"])


def _still_attributed(store: Store, op: dict) -> bool:
    scope = op["scope"]
    for key in json.loads(op["source_fills"]):
        fill_id = key.rsplit("/", 1)[1]
        row = store.conn.execute("SELECT f.order_id, o.parent_order_id FROM fills f LEFT JOIN orders o ON "
                                 "o.provider = f.provider AND o.environment = f.environment AND "
                                 "o.account_id = f.account_id AND o.order_id = f.order_id WHERE "
                                 "f.provider || '/' || f.environment || '/' || f.account_id = ? AND f.fill_id = ?",
                                 (scope, fill_id)).fetchone()
        if row is None:
            return False
        fill = Fill(key=key, scope=scope, fill_id=fill_id, order_id=row["order_id"],
                    root_order=f"{scope}/{row['parent_order_id'] or row['order_id']}", symbol=op["symbol"],
                    side="", qty=Decimal(0), price=Decimal(0), time="")
        if _theses_for(store, fill) != {op["thesis_id"]}:
            return False
    return True


def _precondition(store: Store, op: dict) -> str | None:
    if not _still_attributed(store, op):
        return "the fill is no longer linked to this thesis alone (a link was retracted or another was added)"
    earlier = store.conn.execute(
        "SELECT op_key, state FROM memory_ops WHERE thesis_id = ? AND (seq_time < ? OR (seq_time = ? AND op_key < ?)) "
        "AND state != 'applied' ORDER BY seq_time, op_key LIMIT 1",
        (op["thesis_id"], op["seq_time"], op["seq_time"], op["op_key"])).fetchone()
    if earlier is not None:
        return f"waits for {earlier['op_key']} ({earlier['state']})"
    if op["op_kind"] == "trim":
        entry = store.conn.execute("SELECT state FROM memory_ops WHERE op_key = ?",
                                   (f"{op['thesis_id']}:open_position",)).fetchone()
        if entry is None or entry["state"] != "applied":
            return "waits for the entry (open_position) to be applied"
    return None


# -- apply ---------------------------------------------------------------------


@dataclass
class ApplyReport:
    recovered: list[dict] = field(default_factory=list)
    applied: list[str] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)
    unknown: list[dict] = field(default_factory=list)
    held: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"recovered": self.recovered, "applied": self.applied, "rejected": self.rejected,
                "unknown": self.unknown, "held": self.held}


def _expected_effect(op: dict, before: dict, after: dict) -> bool:
    """True when *after* is *before* plus exactly this op's ledger entry."""
    args = json.loads(op["args"])
    history_before = before.get("status_history") or []
    history_after = after.get("status_history") or []
    if len(history_after) != len(history_before) + 1 or history_after[:-1] != history_before:
        return False
    last = history_after[-1]
    pos = after.get("position") or {}
    if op["op_kind"] == "open_position":
        return (after.get("status") == "ACTIVE" and last.get("status") == "ACTIVE"
                and _num((after.get("entry") or {}).get("actual_price")) == _num(float(args["price"]))
                and _num(pos.get("shares")) == _num(float(args["shares"])))
    before_left = _num((before.get("position") or {}).get("shares_remaining"))
    sold = _num(float(args["shares_sold"]))
    return (_num(last.get("shares_sold")) == sold and _num(last.get("price")) == _num(float(args["price"]))
            and before_left is not None and sold is not None
            and abs((before_left - sold) - (_num(pos.get("shares_remaining")) or Decimal("NaN"))) < Decimal("1e-8"))


def _reconcile(store: Store, client: MemoryClient, op: dict, *, actor: str) -> tuple[str, str]:
    """Settle an op whose call may or may not have happened, by reading the thesis back."""
    try:
        now_thesis = client.get(op["thesis_id"])
    except ThesisNotFound:
        state, detail = "unknown", "thesis is no longer in memory; check by hand"
    except MemoryError_ as exc:
        return "in_flight", f"could not read the thesis back yet: {exc}"
    else:
        before = json.loads(op["pre_thesis"]) if op["pre_thesis"] else None
        if before is None:
            state, detail = "unknown", "no copy of the thesis from before the call"
        elif thesis_sha(now_thesis) == op["pre_thesis_sha256"]:
            state, detail = "pending", "read back: thesis unchanged, so the call did not take effect"
        elif _expected_effect(op, before, now_thesis):
            state, detail = "applied", "read back: thesis shows exactly this call's entry"
        else:
            state, detail = "unknown", ("read back: thesis changed, but not exactly as this call would; "
                                        "check by hand, then run `memory resolve`")
    with store.tx() as db:
        _set_state(store, db, op["op_key"], state, actor=actor, detail=detail)
    return state, detail


def recover(store: Store, client: MemoryClient, report: ApplyReport | None = None) -> list[dict]:
    """Settle ops left ``in_flight`` by a stopped command."""
    out = []
    for row in store.conn.execute("SELECT * FROM memory_ops WHERE state = 'in_flight' ORDER BY seq_time, op_key").fetchall():
        state, detail = _reconcile(store, client, dict(row), actor="recover")
        out.append({"op": row["op_key"], "state": state, "detail": detail})
    if report is not None:
        report.recovered.extend(out)
    return out


def apply(store: Store, client: MemoryClient) -> ApplyReport:
    """Send pending lifecycle calls. Never re-sends a call whose outcome is unknown."""
    report = ApplyReport()
    with bridge_lock(store) as fd:
        _hand_lock_to(client, fd)
        recover(store, client, report)
        blocked: set[str] = set()
        while True:
            _refresh_holds(store, Plan())
            row = None
            for candidate in store.conn.execute(
                "SELECT * FROM memory_ops WHERE state = 'pending' ORDER BY seq_time, op_key"
            ).fetchall():
                if candidate["thesis_id"] not in blocked:
                    row = candidate
                    break
            if row is None:
                break
            if _apply_one(store, client, dict(row), report) != "applied":
                blocked.add(row["thesis_id"])
        for row in store.conn.execute("SELECT op_key, hold_reason FROM memory_ops WHERE state = 'normalized' "
                                      "ORDER BY seq_time, op_key"):
            report.held.append({"op": row["op_key"], "reason": row["hold_reason"]})
    return report


def _apply_one(store: Store, client: MemoryClient, op: dict, report: ApplyReport) -> str:
    args = json.loads(op["args"])
    try:
        before = client.get(op["thesis_id"])
    except ThesisNotFound:
        with store.tx() as db:
            _set_state(store, db, op["op_key"], "normalized", actor="apply",
                       hold_reason="thesis not found in memory (missing memory); nothing sent")
        report.held.append({"op": op["op_key"], "reason": "thesis not found in memory"})
        return "normalized"
    except MemoryError_ as exc:
        report.held.append({"op": op["op_key"], "reason": f"could not read the thesis: {exc}"})
        return "pending"
    ticker = str(before.get("ticker") or "").upper()
    if ticker != op["symbol"].upper():
        reason = f"thesis ticker {ticker or '(none)'} is not the fill symbol {op['symbol']}; check the link"
        with store.tx() as db:
            _set_state(store, db, op["op_key"], "normalized", actor="apply", hold_reason=reason)
        report.held.append({"op": op["op_key"], "reason": reason})
        return "normalized"
    problem = _thesis_problem(op, args, before)
    if problem:
        with store.tx() as db:
            _set_state(store, db, op["op_key"], "unknown", actor="apply", detail=problem)
        report.unknown.append({"op": op["op_key"], "detail": problem})
        return "unknown"
    with store.tx() as db:
        _set_state(store, db, op["op_key"], "in_flight", actor="apply", detail="sending",
                   pre_thesis=canonical_json(before), pre_thesis_sha256=thesis_sha(before),
                   attempts=op["attempts"] + 1)
    op = dict(store.conn.execute("SELECT * FROM memory_ops WHERE op_key = ?", (op["op_key"],)).fetchone())
    try:
        if op["op_kind"] == "open_position":
            client.open_position(op["thesis_id"], shares=args["shares"], price=args["price"],
                                 actual_date=args["actual_date"], reason=args["reason"])
        else:
            client.trim(op["thesis_id"], shares_sold=args["shares_sold"], price=args["price"], date=args["date"],
                        reason=args["reason"])
    except MemoryError_ as exc:
        state, detail = _reconcile(store, client, op, actor="apply")
        if state == "pending":
            # Unchanged after a refusal: trader-memory-core said no. A person decides what next.
            with store.tx() as db:
                _set_state(store, db, op["op_key"], "rejected", actor="apply",
                           detail=f"trader-memory-core refused, thesis unchanged: {exc}")
            report.rejected.append({"op": op["op_key"], "error": str(exc)})
            return "rejected"
        if state == "applied":
            report.applied.append(op["op_key"])
        else:
            report.unknown.append({"op": op["op_key"], "detail": f"{detail} (call error: {exc})"})
        return state
    with store.tx() as db:
        _set_state(store, db, op["op_key"], "applied", actor="apply", detail="trader-memory-core reported success")
    report.applied.append(op["op_key"])
    return "applied"


def _thesis_problem(op: dict, args: dict, thesis: dict) -> str | None:
    status = thesis.get("status")
    if op["op_kind"] == "open_position":
        if status != "ENTRY_READY":
            return (f"thesis is {status}, not ENTRY_READY: the entry may already have been recorded by hand; "
                    "check, then `memory resolve`")
        return None
    if status not in ("ACTIVE", "PARTIALLY_CLOSED"):
        return f"thesis is {status}; a trim needs ACTIVE or PARTIALLY_CLOSED"
    pos = thesis.get("position") or {}
    left = _num(pos.get("shares_remaining", pos.get("shares")))
    if left is None or left < _dec(args["shares_sold"]):
        return f"thesis has {left} shares remaining, fewer than this fill sells ({args['shares_sold']})"
    return None


def resolve(store: Store, op_key: str, *, applied: bool, by: str, note: str | None = None) -> dict:
    """A person settles an ``unknown`` or ``rejected`` op after checking memory by hand."""
    if not by or not by.strip():
        raise StoreError("--by is required: who checked memory")
    with bridge_lock(store), store.tx() as db:
        row = db.execute("SELECT * FROM memory_ops WHERE op_key = ?", (op_key,)).fetchone()
        if row is None:
            raise StoreError(f"no memory op {op_key}")
        if row["state"] not in ("unknown", "rejected"):
            raise StoreError(f"{op_key} is {row['state']}; only unknown or rejected ops are resolved by hand")
        target = "applied" if applied else "pending"
        detail = f"resolved by hand: {'applied' if applied else 'not applied'}" + (f" ({note})" if note else "")
        _set_state(store, db, op_key, target, actor=by.strip(), detail=detail)
        return dict(db.execute("SELECT op_key, state, detail FROM memory_ops WHERE op_key = ?", (op_key,)).fetchone())


# -- status ----------------------------------------------------------------------


def _latest_positions(store: Store, scope: str) -> tuple[dict | None, dict[str, Decimal] | None, str | None]:
    """Positions of the newest complete, attributable capture of *scope*."""
    provider, environment, account_id = scope.split("/", 2)
    cap = store.conn.execute(
        "SELECT * FROM captures WHERE provider = ? AND environment = ? AND account_id = ? AND complete = 1 "
        "AND attributable = 1 ORDER BY finished_at DESC, capture_id DESC LIMIT 1",
        (provider, environment, account_id)).fetchone()
    if cap is None:
        return None, None, "no complete, attributable capture of this account"
    checks = {o["name"]: o for o in store.verify_originals("alpaca_capture", cap["capture_id"])}
    manifest_entry = checks.get("manifest.json")
    if manifest_entry is None or manifest_entry["check"] != "ok":
        return dict(cap), None, f"capture {cap['capture_id']}: stored manifest missing or changed"
    manifest = json.loads((store.state_dir / manifest_entry["path"]).read_text(encoding="utf-8"))
    pages = [f["path"] for f in manifest.get("files") or [] if f.get("operation") == "positions"]
    if not pages:
        return dict(cap), None, f"capture {cap['capture_id']} did not read positions"
    held: dict[str, Decimal] = defaultdict(Decimal)
    for name in pages:
        entry = checks.get(name)
        if entry is None or entry["check"] != "ok":
            return dict(cap), None, f"capture {cap['capture_id']}: stored {name} missing or changed"
        rows = json.loads((store.state_dir / entry["path"]).read_text(encoding="utf-8"), parse_float=Decimal)
        for pos in rows if isinstance(rows, list) else []:
            qty = _num(pos.get("qty"))
            if not isinstance(pos.get("symbol"), str) or qty is None:
                return dict(cap), None, f"capture {cap['capture_id']}: unreadable position row in {name}"
            held[pos["symbol"]] += qty
    return dict(cap), dict(held), None


def status(store: Store, client: MemoryClient | None) -> dict:
    """Per account and symbol: broker vs memory vs attributed fills. ``matched`` only when complete."""
    notes = [ACCOUNT_BINDING_NOTE]
    if client is not None:
        try:
            with bridge_lock(store) as fd:
                _hand_lock_to(client, fd)
                recover(store, client)
        except BridgeBusy:
            notes.append("another memory command is running; in-flight calls were not re-checked")
    groups: dict[tuple[str, str], set[str]] = defaultdict(set)
    ops_by_thesis: dict[str, list[dict]] = defaultdict(list)
    for row in store.conn.execute("SELECT * FROM memory_ops ORDER BY thesis_id, seq_time, op_key"):
        groups[(row["scope"], row["symbol"])].add(row["thesis_id"])
        ops_by_thesis[row["thesis_id"]].append(dict(row))
    fills = _load_fills(store)
    fill_theses = {f.key: _theses_for(store, f) for f in fills}
    for f in fills:
        for t in fill_theses[f.key]:
            groups[(f.scope, f.symbol)].add(t)
    unassigned_by_group: dict[tuple[str, str], int] = defaultdict(int)
    for f in fills:
        if not fill_theses[f.key]:
            unassigned_by_group[(f.scope, f.symbol)] += 1
    gaps = store.fill_gaps()
    scopes = sorted({s for s, _ in groups} | {f.scope for f in fills})
    out_groups, unmanaged = [], []
    for scope in scopes:
        capture, positions, why_no_positions = _latest_positions(store, scope)
        symbols = sorted({sym for s, sym in groups if s == scope})
        for symbol in symbols:
            out_groups.append(_group_status(store, client, scope, symbol, sorted(groups[(scope, symbol)]), fills,
                                            fill_theses, ops_by_thesis, unassigned_by_group[(scope, symbol)], gaps,
                                            capture, positions, why_no_positions))
        for symbol, qty in sorted((positions or {}).items()):
            if symbol not in symbols:
                unmanaged.append({"scope": scope, "symbol": symbol, "broker_qty": _txt(qty),
                                  "note": "held at the broker, no managed thesis (core holding, manual trade or "
                                          "not linked); kept in the report, not reconciled"})
    ops = [{"op": o["op_key"], "state": o["state"], "hold_reason": o["hold_reason"], "detail": o["detail"]}
           for rows in ops_by_thesis.values() for o in rows]
    return {"groups": out_groups, "unmanaged_holdings": unmanaged, "ops": ops,
            "unassigned_fills": sum(unassigned_by_group.values()), "notes": notes}


def _group_status(store: Store, client: MemoryClient | None, scope: str, symbol: str, theses: list[str],  # noqa: PLR0913
                  fills: list[Fill], fill_theses: dict, ops_by_thesis: dict, unassigned: int, gaps: list[dict],
                  capture: dict | None, positions: dict | None, why_no_positions: str | None) -> dict:
    reasons: list[str] = []
    differences: list[str] = []
    out: dict[str, Any] = {"scope": scope, "symbol": symbol, "theses": theses,
                           "capture_id": capture["capture_id"] if capture else None}
    broker_qty = None
    if positions is None:
        reasons.append(why_no_positions or "no positions")
    else:
        broker_qty = positions.get(symbol, Decimal(0))
        out["broker_qty"] = _txt(broker_qty)
    if len(theses) != 1:
        reasons.append("more than one thesis for this account and symbol; not reconciled automatically")
    if unassigned:
        reasons.append(f"{unassigned} fill(s) of this symbol have no thesis link")
    group_gaps = [g for g in gaps if g["order"].startswith(scope + "/") and g["symbol"] == symbol]
    if group_gaps:
        reasons.append(f"{len(group_gaps)} order(s) with a fill gap")
    net = Decimal(0)
    for f in fills:
        if f.scope == scope and f.symbol == symbol and fill_theses[f.key]:
            net += f.qty if f.side == "buy" else -f.qty
    out["attributed_fills_net_qty"] = _txt(net)
    memory_qty = None
    if len(theses) == 1:
        (thesis_id,) = theses
        open_ops = [o["op_key"] + f" ({o['state']})" for o in ops_by_thesis.get(thesis_id, []) if o["state"] != "applied"]
        if open_ops:
            reasons.append("memory calls not applied: " + ", ".join(open_ops))
        if client is None:
            reasons.append("memory not read (no --memory-dir)")
        else:
            try:
                thesis = client.get(thesis_id)
            except ThesisNotFound:
                reasons.append(f"thesis {thesis_id} not found in memory (missing memory)")
            except MemoryError_ as exc:
                reasons.append(f"memory could not be read: {exc}")
            else:
                pos = thesis.get("position") or {}
                memory_qty = _num(pos.get("shares_remaining", pos.get("shares"))) if thesis.get("status") in (
                    "ACTIVE", "PARTIALLY_CLOSED") else Decimal(0)
                out["memory_status"] = thesis.get("status")
                out["memory_qty"] = _txt(memory_qty) if memory_qty is not None else None
                if memory_qty is None:
                    reasons.append("thesis has no share count")
    if broker_qty is not None and memory_qty is not None and broker_qty != memory_qty:
        differences.append(f"broker {_txt(broker_qty)} vs memory {_txt(memory_qty)}")
    if memory_qty is not None and memory_qty != net:
        differences.append(f"memory {_txt(memory_qty)} vs attributed fills {_txt(net)}")
    if broker_qty is not None and broker_qty != net:
        differences.append(f"broker {_txt(broker_qty)} vs attributed fills {_txt(net)}")
    out["differences"] = differences
    out["unverified_because"] = reasons
    if reasons:
        out["status"] = "unverifiable"
    elif differences:
        out["status"] = "mismatch"
    else:
        out["status"] = "matched"
    return out
