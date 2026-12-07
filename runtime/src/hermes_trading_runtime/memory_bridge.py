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
    ``filled_qty`` is never read as a new fill. A fill already used by a
    call for one thesis is never used for another.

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
    query, so this read-back is the only check. A call that trader-memory-core
    refuses (or that the bridge can tell it would refuse) is ``rejected`` and
    waits for a person as well.

``status``
    Compares, per account and symbol, the broker position of the latest
    complete capture, the thesis in memory and the attributed fills, and
    says ``matched`` only when every input is present and agrees. Every
    account with an attributable capture is covered; holdings with no
    managed thesis are listed as unmanaged, never tied to a thesis.

A fill whose broker data conflicts (same id, different content) is held at
every step until a person records which version is right (see
:func:`unsettled_conflicts`).

States (work order terms): a fill row in the store is *captured*; an op row
is *normalized* (``normalized`` while a precondition is missing, ``pending``
when it can be sent: *waiting for CTS*); ``applied`` is *reflected*;
``in_flight`` / ``unknown`` are *result unknown*. ``superseded`` marks a call
a person dropped before it was ever sent.
"""
from __future__ import annotations

import fcntl
import json
import os
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from .ingest import _instant
from .memory_client import MemoryClient, MemoryError_, ThesisNotFound
from .store import ConflictError, Store, StoreError, canonical_json, check_id, iso, sha256_bytes

# Broker order states after which no more fills arrive for that order id.
# Not here: done_for_day (a GTC order resumes the next session), stopped (a
# fill is still expected), and the open states.
FINAL_ORDER_STATES = ("filled", "canceled", "cancelled", "expired", "rejected", "replaced")
OPEN_MEMORY_STATES = ("ACTIVE", "PARTIALLY_CLOSED")
PRICE_PLACES = Decimal("0.000001")
LOCK_NAME = "memory-bridge.lock"
ACCOUNT_BINDING_NOTE = (
    "trader-memory-core has no account binding or complete export (CTS #493): which account a thesis "
    "belongs to comes from the operator's links in this store, not from memory"
)
# Event kind (``hermes-trading store event record --kind``) of an operator's decision on a
# store conflict: which version of a fill (or order parent) the broker really reported.
CONFLICT_RESOLUTION_KIND = "conflict-resolution"


class BridgeBusy(StoreError):
    """Another memory bridge command holds the lock for this state dir."""


# -- helpers -------------------------------------------------------------------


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


def _seq(when: datetime) -> str:
    """A UTC timestamp that sorts as text in time order (fixed microseconds)."""
    return iso(when).replace("Z", "")[:19] + f".{when.microsecond:06d}Z"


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


@contextmanager
def _locked_client(store: Store, client: MemoryClient) -> Iterator[None]:
    """Hold the bridge lock and let the client's child processes inherit it, for this block only."""
    with bridge_lock(store) as fd:
        inherits = hasattr(client, "inherit_fds")
        if inherits:
            client.inherit_fds = (fd,)
        try:
            yield
        finally:
            if inherits:
                client.inherit_fds = ()


# -- store rows ------------------------------------------------------------------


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
    seq: str


def _load_fills(store: Store) -> list[Fill]:
    out = []
    for row in store.conn.execute("SELECT f.*, o.parent_order_id FROM fills f LEFT JOIN orders o ON "
                                  "o.provider = f.provider AND o.environment = f.environment AND "
                                  "o.account_id = f.account_id AND o.order_id = f.order_id"):
        scope = f"{row['provider']}/{row['environment']}/{row['account_id']}"
        root = row["parent_order_id"] or row["order_id"]
        out.append(Fill(key=f"{scope}/{row['fill_id']}", scope=scope, fill_id=row["fill_id"],
                        order_id=row["order_id"], root_order=f"{scope}/{root}", symbol=row["symbol"],
                        side=row["side"].lower(), qty=Decimal(row["qty"]), price=Decimal(row["price"]),
                        time=row["transaction_time"], seq=_seq(_instant(row["transaction_time"]))))
    # Parsed instants, not raw text: "...:00.5Z" is later than "...:00Z".
    return sorted(out, key=lambda f: (f.seq, f.fill_id))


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


def unsettled_conflicts(store: Store) -> dict[tuple[str, str], str]:
    """(conflict kind, identity) → why data under it must not be used yet.

    Ingest keeps the first version of a fill (or an order's parent) in its
    row and every other version in ``conflicts``; both stay. Which one the
    broker really meant is not known until an operator records a decision
    as an event of kind :data:`CONFLICT_RESOLUTION_KIND` whose payload names
    the version to keep and every other version seen::

        {"conflict_kind": "fill", "identity": "<provider/environment/account/fill_id>",
         "keep_sha256": "<sha>", "rejected_sha256": ["<sha>", ...], "by": "<person>"}

    A decision without ``by`` does not count. The latest decision (in the
    order recorded) that names every version seen wins; a version seen later
    opens the conflict again. Rows are immutable, so a decision for a version other
    than the stored one still holds: that data has to go to memory by hand.
    """
    decisions: dict[tuple[str, str], list[dict]] = defaultdict(list)
    # rowid: the order the events were recorded in (recorded_at has one-second ties).
    for ev in store.conn.execute("SELECT payload FROM events WHERE kind = ? ORDER BY rowid",
                                 (CONFLICT_RESOLUTION_KIND,)):
        try:
            payload = json.loads(ev["payload"])
        except ValueError:
            continue
        if isinstance(payload, dict) and isinstance(payload.get("conflict_kind"), str) \
                and isinstance(payload.get("identity"), str) \
                and isinstance(payload.get("by"), str) and payload["by"].strip():
            decisions[(payload["conflict_kind"], payload["identity"])].append(payload)
    seen: dict[tuple[str, str], dict[str, set[str]]] = defaultdict(lambda: {"kept": set(), "seen": set()})
    for row in store.conn.execute("SELECT kind, identity, kept_sha256, seen_sha256 FROM conflicts"):
        versions = seen[(row["kind"], row["identity"])]
        versions["kept"].add(row["kept_sha256"])
        versions["seen"].add(row["seen_sha256"])
    out: dict[tuple[str, str], str] = {}
    for (kind, identity), versions in sorted(seen.items()):
        every = versions["kept"] | versions["seen"]
        (kept,) = versions["kept"] if len(versions["kept"]) == 1 else (None,)
        outcome = None
        for d in decisions[(kind, identity)]:
            keep = d.get("keep_sha256")
            rejected = d.get("rejected_sha256")
            if isinstance(keep, str) and isinstance(rejected, list) and keep in every \
                    and every - {keep} <= {r for r in rejected if isinstance(r, str)}:
                outcome = keep  # the latest decision that covers every version seen so far
        if outcome is not None and outcome == kept:
            continue
        if outcome is not None:
            out[(kind, identity)] = (
                f"{kind} {identity}: the recorded {CONFLICT_RESOLUTION_KIND} keeps a version seen later "
                f"({outcome}), but the stored row keeps the first one and cannot change. Held: record this "
                "in trader-memory-core by hand (CTS thesis_store.py), `memory drop` the call, and leave the "
                "link off the fill")
            continue
        out[(kind, identity)] = (
            f"{kind} {identity} has conflicting broker data (stored {kept}; also seen "
            f"{', '.join(sorted(versions['seen']))}); which one is right is not settled. Held: check the broker, "
            f"then record the decision with `hermes-trading store event record --kind {CONFLICT_RESOLUTION_KIND}` "
            '(payload {"conflict_kind", "identity", "keep_sha256", "rejected_sha256": [...], "by"}; '
            "see `store trace`)")
    return out


def _fill_conflict(conflicts: dict[tuple[str, str], str], fill: Fill) -> str | None:
    """Why *fill* rests on unsettled conflicting data: its own content, or its order's parent."""
    for ref in (("fill", fill.key), ("order_parent", f"{fill.scope}/{fill.order_id}"),
                ("order_parent", fill.root_order)):
        if ref in conflicts:
            return conflicts[ref]
    return None


def _live_ops(store: Store, where: str = "", args: tuple = ()) -> list[dict]:
    clause = " AND " + where if where else ""
    return [dict(r) for r in store.conn.execute(
        f"SELECT * FROM memory_ops WHERE state != 'superseded'{clause} ORDER BY seq_time, op_key", args)]  # noqa: S608


def _ops_by_fill(store: Store) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for op in _live_ops(store):
        for key in json.loads(op["source_fills"]):
            out[key].append(op)
    return out


def _entry_op(store: Store, thesis_id: str) -> dict | None:
    ops = _live_ops(store, "thesis_id = ? AND op_kind = 'open_position'", (thesis_id,))
    return ops[0] if ops else None


def _order_row(store: Store, order_key: str) -> dict | None:
    provider, environment, account_id, oid = order_key.split("/", 3)
    row = store.conn.execute("SELECT * FROM orders WHERE provider = ? AND environment = ? AND account_id = ? "
                             "AND order_id = ?", (provider, environment, account_id, oid)).fetchone()
    return dict(row) if row else None


def _order_fill_total(store: Store, order_key: str) -> Decimal:
    provider, environment, account_id, oid = order_key.split("/", 3)
    rows = store.conn.execute("SELECT qty FROM fills WHERE provider = ? AND environment = ? AND account_id = ? "
                              "AND order_id = ?", (provider, environment, account_id, oid)).fetchall()
    return sum((Decimal(r["qty"]) for r in rows), Decimal(0))


def _log(db, op_key: str, from_state: str | None, to_state: str, actor: str, detail: str | None, at: str) -> None:  # noqa: ANN001
    db.execute("INSERT INTO memory_op_log (op_key, at, from_state, to_state, actor, detail) VALUES (?, ?, ?, ?, ?, ?)",
               (op_key, at, from_state, to_state, actor, detail))


def _set_state(store: Store, db, op_key: str, to_state: str, *, actor: str, detail: str | None = None,  # noqa: ANN001
               hold_reason: str | None = None, hold_source: str | None = None, **extra: Any) -> None:
    row = db.execute("SELECT state, hold_reason, hold_source, detail FROM memory_ops WHERE op_key = ?",
                     (op_key,)).fetchone()
    if (not extra and row["state"] == to_state and row["hold_reason"] == hold_reason
            and row["hold_source"] == hold_source and row["detail"] == detail):
        return  # nothing changed; keep the log free of repeats
    now = iso(store.now())
    cols = ["state = ?", "updated_at = ?", "hold_reason = ?", "hold_source = ?", "detail = ?"]
    vals: list[Any] = [to_state, now, hold_reason, hold_source, detail]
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


# -- plan --------------------------------------------------------------------------


@dataclass
class Plan:
    created: list[str] = field(default_factory=list)
    already_known: int = 0
    unassigned: list[dict] = field(default_factory=list)
    held: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    promoted: list[str] = field(default_factory=list)

    def hold(self, fill: Fill, reason: str, **extra: Any) -> None:
        self.held.append({"fill": fill.key, "symbol": fill.symbol, **extra, "reason": reason})

    def to_dict(self) -> dict:
        return {"created": self.created, "already_known": self.already_known, "promoted": self.promoted,
                "unassigned_fills": self.unassigned, "held": self.held, "conflicts": self.conflicts}


def plan(store: Store) -> Plan:
    """Derive lifecycle calls from attributed fills. Repeating it adds nothing."""
    with bridge_lock(store):
        return _plan(store)


def _group_hold(store: Store, thesis_id: str, scope: str, symbol: str) -> str | None:
    """Why fills of this thesis must not be attributed automatically, judged on all linked fills now."""
    group_theses: set[str] = set()
    thesis_groups: set[tuple[str, str]] = set()
    for f in _load_fills(store):
        theses = _theses_for(store, f)
        if f.scope == scope and f.symbol == symbol:
            group_theses |= theses
        if thesis_id in theses:
            thesis_groups.add((f.scope, f.symbol))
    if len(group_theses) > 1:
        return "more than one thesis linked to this account and symbol; not attributed automatically"
    if len(thesis_groups) > 1:
        return "this thesis is linked to fills of more than one account or symbol; not attributed automatically"
    return None


def _derive_key(store: Store, base: str) -> str:
    """The op key to use for *base*: itself, or a numbered successor of a dropped (superseded) op."""
    n = 1
    while True:
        key = base if n == 1 else f"{base}#{n}"
        row = store.conn.execute("SELECT state FROM memory_ops WHERE op_key = ?", (key,)).fetchone()
        if row is None or row["state"] != "superseded":
            return key
        n += 1


def _plan(store: Store) -> Plan:
    result = Plan()
    conflicts = unsettled_conflicts(store)
    by_group: dict[tuple[str, str], list[Fill]] = defaultdict(list)
    group_theses: dict[tuple[str, str], set[str]] = defaultdict(set)
    thesis_groups: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for f in _load_fills(store):
        theses = _theses_for(store, f)
        if not theses:
            result.unassigned.append({"fill": f.key, "symbol": f.symbol, "side": f.side, "qty": _txt(f.qty),
                                      "price": _txt(f.price), "transaction_time": f.time,
                                      "reason": "no thesis link (a manual trade, or not linked yet)"})
            continue
        by_group[(f.scope, f.symbol)].append(f)
        group_theses[(f.scope, f.symbol)] |= theses
        for t in theses:
            thesis_groups[t].add((f.scope, f.symbol))

    for group, fills in sorted(by_group.items()):
        theses = group_theses[group]
        if len(theses) > 1:
            # The comparator supports one managed thesis per account and symbol, over the
            # whole history in the store (no split into consecutive theses yet).
            for f in fills:
                result.hold(f, "more than one thesis linked to this account and symbol; not attributed "
                               "automatically", theses=sorted(theses))
            continue
        (thesis_id,) = theses
        check_id(thesis_id, "thesis_id")
        if len(thesis_groups[thesis_id]) > 1:
            for f in fills:
                result.hold(f, "this thesis is linked to fills of more than one account or symbol; "
                               "not attributed automatically", thesis=thesis_id,
                            groups=sorted("/".join(g) for g in thesis_groups[thesis_id]))
            continue
        _plan_thesis(store, result, thesis_id, *group, fills, conflicts)
    _refresh_holds(store, result)
    return result


def _plan_thesis(store: Store, result: Plan, thesis_id: str, scope: str, symbol: str, fills: list[Fill],
                 conflicts: dict[tuple[str, str], str]) -> None:
    used = _ops_by_fill(store)
    usable = []
    for f in fills:
        elsewhere = [o for o in used.get(f.key, []) if o["thesis_id"] != thesis_id]
        if elsewhere:
            o = elsewhere[0]
            result.hold(f, f"already used by {o['op_key']} ({o['state']}) for thesis {o['thesis_id']}; "
                           "a fill is never sent to two theses (drop or settle that call first)", thesis=thesis_id)
        else:
            usable.append(f)
    # Long-only: a short sale, or a sell before enough shares were bought, means the fills
    # do not describe a long position trader-memory-core can hold. Nothing is sent.
    running, short = Decimal(0), None
    for f in usable:
        running += f.qty if f.side == "buy" else -f.qty
        if f.side == "sell_short" or running < 0:
            short = f
            break
    if short is not None:
        for f in usable:
            result.hold(f, f"fill {short.fill_id} makes the position short or negative; trader-memory-core "
                           "equity accounting is long-only", thesis=thesis_id)
        return
    buys = [f for f in usable if f.side == "buy"]
    sells = [f for f in usable if f.side == "sell"]
    entry = _entry_op(store, thesis_id)
    if entry is not None:
        sources = set(json.loads(entry["source_fills"]))
        root = next((f.root_order for f in buys if f.key in sources), None)
        result.already_known += 1
        for f in buys:
            if f.key in sources:
                continue
            if f.root_order == root:
                reason = (f"arrived after {entry['op_key']} was derived; trader-memory-core has no "
                          "add-to-position call, so it is not applied")
            elif root is None:
                reason = (f"{entry['op_key']} came from a fill no longer linked here; check it, and "
                          "`memory drop` it if that link was wrong")
            else:
                reason = ("a second buy order for the same thesis; trader-memory-core has no "
                          "add-to-position call, so it is not applied")
            result.hold(f, reason, thesis=thesis_id)
    elif buys:
        root = buys[0].root_order
        entry_fills = [f for f in buys if f.root_order == root]
        for f in buys:
            if f.root_order != root:
                result.hold(f, "a second buy order for the same thesis; trader-memory-core has no "
                               "add-to-position call, so it is not applied", thesis=thesis_id)
        # A fill whose broker data conflicts makes the summed quantity and price unknown.
        reason = next((r for r in (_fill_conflict(conflicts, f) for f in entry_fills) if r), None)
        for key in sorted({f"{f.scope}/{f.order_id}" for f in entry_fills}) if reason is None else []:
            order = _order_row(store, key)
            if order is None or (order["status"] or "").lower() not in FINAL_ORDER_STATES:
                reason = f"entry order {key} is not final yet ({order['status'] if order else 'not seen'})"
                break
            if _num(order["filled_qty"]) != _order_fill_total(store, key):
                reason = (f"entry order {key} reports filled_qty {order['filled_qty']} but the store has "
                          f"{_txt(_order_fill_total(store, key))} in fills (fill gap)")
                break
            linked = sum((f.qty for f in entry_fills if f"{f.scope}/{f.order_id}" == key), Decimal(0))
            if linked != _order_fill_total(store, key):
                reason = (f"only {_txt(linked)} of the {order['filled_qty']} filled in entry order {key} are linked "
                          "to this thesis; link the order, or all of its fills")
                break
        if reason:
            for f in entry_fills:
                result.hold(f, reason, thesis=thesis_id)
        else:
            qty = sum((f.qty for f in entry_fills), Decimal(0))
            vwap = (sum((f.qty * f.price for f in entry_fills), Decimal(0)) / qty).quantize(
                PRICE_PLACES, rounding=ROUND_HALF_EVEN)
            args = {"shares": _txt(qty), "price": _txt(vwap), "actual_date": entry_fills[0].time,
                    "reason": f"broker fills of order {root.rsplit('/', 1)[1]} ({len(entry_fills)} fill(s))"}
            key = _derive_key(store, f"{thesis_id}:open_position:{root}")
            try:
                with store.tx() as db:
                    created = _insert_op(store, db, op_key=key, thesis_id=thesis_id, kind="open_position",
                                         scope=scope, symbol=symbol, sources=[f.key for f in entry_fills],
                                         args=args, seq_time=entry_fills[0].seq)
            except ConflictError as exc:
                result.conflicts.append({"op": key, "error": str(exc)})
            else:
                if created:
                    result.created.append(key)
    disputed_sell = None
    for f in sells:
        conflict = _fill_conflict(conflicts, f)
        if conflict:
            result.hold(f, conflict, thesis=thesis_id)
            disputed_sell = disputed_sell or f
            continue
        if disputed_sell is not None:
            # Trims go in order: a later exit is not recorded while an earlier one is unsettled.
            result.hold(f, f"waits for the earlier sell {disputed_sell.key}, which rests on conflicting broker "
                           "data not settled", thesis=thesis_id)
            continue
        live_trim = _live_ops(store, "thesis_id = ? AND op_kind = 'trim' AND source_fills = ?",
                              (thesis_id, canonical_json([f.key])))
        key = live_trim[0]["op_key"] if live_trim else _derive_key(store, f"{thesis_id}:trim:{f.key}")
        args = {"shares_sold": _txt(f.qty), "price": _txt(f.price), "date": f.time,
                "reason": f"broker fill {f.fill_id}"}
        try:
            with store.tx() as db:
                created = _insert_op(store, db, op_key=key, thesis_id=thesis_id, kind="trim", scope=scope,
                                     symbol=symbol, sources=[f.key], args=args, seq_time=f.seq)
        except ConflictError as exc:
            result.conflicts.append({"op": key, "error": str(exc)})
            continue
        if created:
            result.created.append(key)
        else:
            result.already_known += 1


def _refresh_holds(store: Store, result: Plan) -> None:
    """Move ops between normalized and pending as their store-side preconditions change.

    A hold found by reading memory (``hold_source = 'memory'``) stays until
    the next ``apply`` reads memory again.
    """
    conflicts = unsettled_conflicts(store)
    reported = {h["fill"] for h in result.held}
    for op in _live_ops(store, "state IN ('normalized', 'pending')"):
        reason = _precondition(store, op, conflicts)
        conflict = _conflict_problem(store, op, conflicts)
        if conflict and conflict[0] not in reported:
            # A call derived before the conflict arrived: plan says so, not only apply.
            result.held.append({"fill": conflict[0], "symbol": op["symbol"], "op": op["op_key"],
                                "thesis": op["thesis_id"], "reason": conflict[1]})
            reported.add(conflict[0])
        if reason:
            with store.tx() as db:
                _set_state(store, db, op["op_key"], "normalized", actor="plan", hold_reason=reason, hold_source="plan")
        elif op["hold_source"] != "memory" and op["state"] != "pending":
            with store.tx() as db:
                _set_state(store, db, op["op_key"], "pending", actor="plan")
            result.promoted.append(op["op_key"])


def _source_fill(store: Store, op: dict, key: str) -> Fill | None:
    """The stored fill behind one source key of *op* (order and parent only), or None when it is gone."""
    scope = op["scope"]
    fill_id = key.rsplit("/", 1)[1]
    row = store.conn.execute("SELECT f.order_id, o.parent_order_id FROM fills f LEFT JOIN orders o ON "
                             "o.provider = f.provider AND o.environment = f.environment AND "
                             "o.account_id = f.account_id AND o.order_id = f.order_id WHERE "
                             "f.provider || '/' || f.environment || '/' || f.account_id = ? AND f.fill_id = ?",
                             (scope, fill_id)).fetchone()
    if row is None:
        return None
    return Fill(key=key, scope=scope, fill_id=fill_id, order_id=row["order_id"],
                root_order=f"{scope}/{row['parent_order_id'] or row['order_id']}", symbol=op["symbol"],
                side="", qty=Decimal(0), price=Decimal(0), time="", seq="")


def _conflict_problem(store: Store, op: dict, conflicts: dict[tuple[str, str], str] | None = None
                      ) -> tuple[str, str] | None:
    """(source fill, why) when a source fill of *op* rests on unsettled conflicting broker data."""
    conflicts = unsettled_conflicts(store) if conflicts is None else conflicts
    for key in json.loads(op["source_fills"]):
        fill = _source_fill(store, op, key)
        reason = _fill_conflict(conflicts, fill) if fill is not None else None
        if reason:
            return key, reason
    return None


def _attribution_problem(store: Store, op: dict) -> str | None:
    """Why the op's source fills no longer all belong to its thesis alone; None when each one does.

    Checked fill by fill: the call carries the quantity of every source fill,
    so one fill that lost its link (or gained a second thesis) makes the
    whole call wrong, even when the other fills still point at the thesis.
    """
    for key in json.loads(op["source_fills"]):
        fill = _source_fill(store, op, key)
        if fill is None:
            return (f"source fill {key} is no longer in the store; this call was derived with it. Held: check "
                    "the store, then `memory drop` this call and run `memory plan` again")
        else:
            theses = _theses_for(store, fill)
            if theses == {op["thesis_id"]}:
                continue
            problem = ("has no thesis link any more (the link was retracted)" if not theses
                       else f"is linked to {', '.join(sorted(theses))}, not to this thesis alone")
        return (f"source fill {key} {problem}; this call was derived with it and would send its quantity. "
                "Held: `memory drop` this call and run `memory plan` again to derive it from the current "
                "links (or restore the link)")
    return None


def _precondition(store: Store, op: dict, conflicts: dict[tuple[str, str], str] | None = None) -> str | None:
    problem = _attribution_problem(store, op)
    if problem:
        return problem
    group = _group_hold(store, op["thesis_id"], op["scope"], op["symbol"])
    if group:
        return group
    conflicts = unsettled_conflicts(store) if conflicts is None else conflicts
    conflict = _conflict_problem(store, op, conflicts)
    if conflict:
        return f"source fill {conflict[0]}: {conflict[1]}"
    if op["op_kind"] == "trim" and conflicts:
        for f in _load_fills(store):
            if (f.scope == op["scope"] and f.symbol == op["symbol"] and f.side == "sell"
                    and f.seq < op["seq_time"] and _fill_conflict(conflicts, f)
                    and op["thesis_id"] in _theses_for(store, f)):
                return (f"waits for the earlier sell {f.key}, which rests on conflicting broker data not "
                        "settled; trims go in order")
    for key in json.loads(op["source_fills"]):
        for other in _ops_by_fill(store).get(key, []):
            if other["thesis_id"] != op["thesis_id"]:
                return f"the fill is also used by {other['op_key']} ({other['state']}) for another thesis"
    if op["op_kind"] == "trim":
        entry = _entry_op(store, op["thesis_id"])
        if entry is None or entry["state"] != "applied":
            return "waits for the entry (open_position) to be applied"
        earlier = store.conn.execute(
            "SELECT op_key, state FROM memory_ops WHERE thesis_id = ? AND op_kind = 'trim' AND state NOT IN "
            "('applied', 'superseded') AND (seq_time < ? OR (seq_time = ? AND op_key < ?)) "
            "ORDER BY seq_time, op_key LIMIT 1",
            (op["thesis_id"], op["seq_time"], op["seq_time"], op["op_key"])).fetchone()
        if earlier is not None:
            return f"waits for {earlier['op_key']} ({earlier['state']})"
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
    after_left = _num(pos.get("shares_remaining"))  # 0 after the full exit is a value, not a missing one
    sold = _num(float(args["shares_sold"]))
    if before_left is None or after_left is None or sold is None:
        return False
    return (_num(last.get("shares_sold")) == sold and _num(last.get("price")) == _num(float(args["price"]))
            and abs((before_left - sold) - after_left) < Decimal("1e-8"))


def _reconcile(store: Store, client: MemoryClient, op: dict, *, actor: str) -> tuple[str, str]:
    """Settle an op whose call may or may not have happened, by reading the thesis back."""
    try:
        now_thesis = client.get(op["thesis_id"])
    except ThesisNotFound:
        # Most often the wrong --memory-dir; keep it in flight rather than give up on it.
        return "in_flight", "thesis not found in this memory dir; is it the one the call was sent to?"
    except MemoryError_ as exc:
        return "in_flight", f"could not read the thesis back yet: {exc}"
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
    """Settle ops left ``in_flight`` by a stopped command. Call with the bridge lock held."""
    out = []
    for op in _live_ops(store, "state = 'in_flight'"):
        state, detail = _reconcile(store, client, op, actor="recover")
        out.append({"op": op["op_key"], "state": state, "detail": detail})
    if report is not None:
        report.recovered.extend(out)
    return out


def apply(store: Store, client: MemoryClient) -> ApplyReport:
    """Send pending lifecycle calls. Never re-sends a call whose outcome is unknown."""
    report = ApplyReport()
    with _locked_client(store, client):
        recover(store, client, report)
        for r in report.recovered:
            if r["state"] == "in_flight":
                report.unknown.append({"op": r["op"], "detail": f"still in flight: {r['detail']}; point "
                                       "--memory-dir at the right directory, or check by hand and `memory resolve`"})
        blocked: set[str] = set()
        tried: set[str] = set()
        while True:
            _refresh_holds(store, Plan())
            op = None
            for candidate in _live_ops(store, "state IN ('pending', 'normalized')"):
                memory_hold = candidate["state"] == "normalized" and candidate["hold_source"] == "memory"
                if candidate["state"] == "normalized" and not memory_hold:
                    continue
                if candidate["thesis_id"] in blocked or candidate["op_key"] in tried:
                    continue
                op = candidate
                break
            if op is None:
                break
            tried.add(op["op_key"])
            if _apply_one(store, client, op, report) != "applied":
                blocked.add(op["thesis_id"])
        for op in _live_ops(store, "state = 'normalized'"):
            if not any(h["op"] == op["op_key"] for h in report.held):
                report.held.append({"op": op["op_key"], "reason": op["hold_reason"]})
    return report


def _hold_on_memory(store: Store, op: dict, reason: str, report: ApplyReport) -> str:
    with store.tx() as db:
        _set_state(store, db, op["op_key"], "normalized", actor="apply", hold_reason=reason, hold_source="memory")
    report.held.append({"op": op["op_key"], "reason": reason})
    return "normalized"


def _apply_one(store: Store, client: MemoryClient, op: dict, report: ApplyReport) -> str:
    args = json.loads(op["args"])
    try:
        before = client.get(op["thesis_id"])
    except ThesisNotFound:
        return _hold_on_memory(store, op, "thesis not found in memory (missing memory); nothing sent", report)
    except MemoryError_ as exc:
        report.held.append({"op": op["op_key"], "reason": f"could not read the thesis: {exc}"})
        return op["state"]
    ticker = str(before.get("ticker") or "").upper()
    if ticker != op["symbol"].upper():
        return _hold_on_memory(store, op, f"thesis ticker {ticker or '(none)'} is not the fill symbol "
                                          f"{op['symbol']}; check the link", report)
    # Links can change from another process (store CLI) since the last refresh; check again just before sending.
    reason = _precondition(store, op)
    if reason:
        with store.tx() as db:
            _set_state(store, db, op["op_key"], "normalized", actor="apply", hold_reason=reason, hold_source="plan")
        report.held.append({"op": op["op_key"], "reason": reason})
        return "normalized"
    outcome = _thesis_problem(op, args, before)
    if outcome:
        state, problem = outcome
        with store.tx() as db:
            _set_state(store, db, op["op_key"], state, actor="apply", detail=problem)
        (report.unknown if state == "unknown" else report.rejected).append(
            {"op": op["op_key"], "detail" if state == "unknown" else "error": problem})
        return state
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


def _thesis_problem(op: dict, args: dict, thesis: dict) -> tuple[str, str] | None:
    """(state, why) when the call must not be sent as is; None when it may be."""
    status = thesis.get("status")
    pos = thesis.get("position") or {}
    if op["op_kind"] == "open_position":
        if status != "ENTRY_READY":
            return "unknown", (f"thesis is {status}, not ENTRY_READY: the entry may already have been recorded "
                               "by hand; check, then `memory resolve`")
        manual = ("record the entry by hand with the CTS thesis_store.py open-position, then "
                  "`memory resolve --outcome applied`")
        planned = _num(pos.get("shares"))
        if planned is not None and planned != _num(float(args["shares"])):
            return "rejected", (f"thesis has an attached position of {pos.get('shares')} planned shares, the broker "
                                f"filled {args['shares']}; trader-memory-core keeps the planned shares_remaining, "
                                f"so this would be refused or wrong: {manual}")
        stop = _num((thesis.get("exit") or {}).get("stop_loss"))
        if stop is not None and stop > 0 and _num(args["price"]) < stop:
            return "rejected", (f"fill price {args['price']} is below the planned stop {stop} (gap fill); "
                                f"trader-memory-core needs an explicit --allow-gap-fill: {manual}")
        return None
    if status not in OPEN_MEMORY_STATES:
        return "unknown", f"thesis is {status}; a trim needs ACTIVE or PARTIALLY_CLOSED"
    left = _num(pos.get("shares_remaining", pos.get("shares")))
    if left is None or left < Decimal(args["shares_sold"]):
        return "unknown", f"thesis has {left} shares remaining, fewer than this fill sells ({args['shares_sold']})"
    return None


def resolve(store: Store, op_key: str, *, applied: bool, by: str, note: str | None = None) -> dict:
    """A person settles an ``unknown``, ``rejected`` or stuck ``in_flight`` op after checking memory by hand.

    It holds the bridge lock, so no call of this state dir is running meanwhile.
    """
    if not by or not by.strip():
        raise StoreError("--by is required: who checked memory")
    with bridge_lock(store), store.tx() as db:
        row = db.execute("SELECT * FROM memory_ops WHERE op_key = ?", (op_key,)).fetchone()
        if row is None:
            raise StoreError(f"no memory op {op_key}")
        if row["state"] not in ("unknown", "rejected", "in_flight"):
            raise StoreError(f"{op_key} is {row['state']}; only unknown, rejected or in-flight ops are resolved by hand")
        target = "applied" if applied else "pending"
        detail = f"resolved by hand: {'applied' if applied else 'not applied'}" + (f" ({note})" if note else "")
        _set_state(store, db, op_key, target, actor=by.strip(), detail=detail)
        return dict(db.execute("SELECT op_key, state, detail FROM memory_ops WHERE op_key = ?", (op_key,)).fetchone())


def drop(store: Store, op_key: str, *, by: str, note: str | None = None) -> dict:
    """A person drops a call that was never sent, or that was refused (a wrong link, a wrong entry order).

    The next ``plan`` may derive the same call again under a numbered key
    (``<key>#2``) if the links still say so.
    """
    if not by or not by.strip():
        raise StoreError("--by is required: who decided to drop the call")
    with bridge_lock(store), store.tx() as db:
        row = db.execute("SELECT * FROM memory_ops WHERE op_key = ?", (op_key,)).fetchone()
        if row is None:
            raise StoreError(f"no memory op {op_key}")
        never_sent = row["attempts"] == 0 and row["state"] in ("normalized", "pending")
        # rejected: trader-memory-core refused (thesis read back unchanged), or it was never sent.
        if not (never_sent or row["state"] == "rejected"):
            raise StoreError(f"{op_key} is {row['state']}; only a call never sent, or one trader-memory-core "
                             "refused, can be dropped (use `memory resolve` for the others)")
        _set_state(store, db, op_key, "superseded", actor=by.strip(),
                   detail="dropped by hand" + (f" ({note})" if note else ""))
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
    newer = store.conn.execute(
        "SELECT capture_id FROM captures WHERE provider = ? AND environment = ? AND account_id = ? AND "
        "finished_at > ? ORDER BY finished_at DESC LIMIT 1",
        (provider, environment, account_id, cap["finished_at"])).fetchone()
    if newer is not None:
        return dict(cap), None, (f"newest capture {newer['capture_id']} is not complete or not attributable; the "
                                 f"last usable positions ({cap['capture_id']}) may be out of date")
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
            with _locked_client(store, client):
                recover(store, client)
        except BridgeBusy:
            notes.append("another memory command is running; in-flight calls were not re-checked")
    groups: dict[tuple[str, str], set[str]] = defaultdict(set)
    ops_by_thesis: dict[str, list[dict]] = defaultdict(list)
    for op in _live_ops(store):
        groups[(op["scope"], op["symbol"])].add(op["thesis_id"])
        ops_by_thesis[op["thesis_id"]].append(op)
    fills = _load_fills(store)
    fill_theses = {f.key: _theses_for(store, f) for f in fills}
    unassigned_by_group: dict[tuple[str, str], int] = defaultdict(int)
    for f in fills:
        for t in fill_theses[f.key]:
            groups[(f.scope, f.symbol)].add(t)
        if not fill_theses[f.key]:
            unassigned_by_group[(f.scope, f.symbol)] += 1
    gaps = store.fill_gaps()
    conflicts = unsettled_conflicts(store)
    # Every account a usable capture read, not only those with fills or calls: an account
    # whose holdings had no fills in the window still has holdings to report.
    captured = {r[0] for r in store.conn.execute(
        "SELECT DISTINCT provider || '/' || environment || '/' || account_id FROM captures "
        "WHERE attributable = 1 AND account_id IS NOT NULL")}
    for (scope,) in store.conn.execute(
            "SELECT provider || '/' || environment || '/' || account_id FROM captures WHERE account_id IS NOT NULL "
            "GROUP BY 1 HAVING MAX(attributable) = 0 ORDER BY 1"):
        notes.append(f"{scope}: fetched, but not attributable (no capture confirmed the account at the end, or "
                     "it was a mismatch); its holdings are not reported")
    scopes = sorted({s for s, _ in groups} | {f.scope for f in fills} | captured)
    out_groups, unmanaged = [], []
    for scope in scopes:
        capture, positions, why_no_positions = _latest_positions(store, scope)
        symbols = sorted({sym for s, sym in groups if s == scope})
        if positions is None and not symbols:
            notes.append(f"{scope}: holdings not reported: {why_no_positions}")
        for symbol in symbols:
            ctx = {"fills": fills, "fill_theses": fill_theses, "ops_by_thesis": ops_by_thesis,
                   "unassigned": unassigned_by_group[(scope, symbol)], "gaps": gaps, "capture": capture,
                   "positions": positions, "why_no_positions": why_no_positions, "conflicts": conflicts}
            out_groups.append(_group_status(client, scope, symbol, sorted(groups[(scope, symbol)]), ctx))
        for symbol, qty in sorted((positions or {}).items()):
            if symbol not in symbols:
                unmanaged.append({"scope": scope, "symbol": symbol, "broker_qty": _txt(qty),
                                  "note": "held at the broker, no managed thesis (core holding, manual trade or "
                                          "not linked); kept in the report, not reconciled"})
    ops = [{"op": o["op_key"], "state": o["state"], "hold_reason": o["hold_reason"], "detail": o["detail"]}
           for rows in ops_by_thesis.values() for o in rows]
    return {"groups": out_groups, "unmanaged_holdings": unmanaged, "ops": ops,
            "unassigned_fills": sum(unassigned_by_group.values()), "notes": notes}


def _group_status(client: MemoryClient | None, scope: str, symbol: str, theses: list[str], ctx: dict) -> dict:
    reasons: list[str] = []
    differences: list[str] = []
    capture, positions = ctx["capture"], ctx["positions"]
    out: dict[str, Any] = {"scope": scope, "symbol": symbol, "theses": theses,
                           "capture_id": capture["capture_id"] if capture else None,
                           "positions_as_of": capture["finished_at"] if capture else None}
    broker_qty = None
    if positions is None:
        reasons.append(ctx["why_no_positions"] or "no positions")
    else:
        broker_qty = positions.get(symbol, Decimal(0))
        out["broker_qty"] = _txt(broker_qty)
    if len(theses) != 1:
        reasons.append("more than one thesis for this account and symbol; not reconciled automatically")
    if ctx["unassigned"]:
        reasons.append(f"{ctx['unassigned']} fill(s) of this symbol have no thesis link")
    group_gaps = [g for g in ctx["gaps"] if g["order"].startswith(scope + "/") and g["symbol"] == symbol]
    if group_gaps:
        reasons.append(f"{len(group_gaps)} order(s) with a fill gap")
    disputed = [r for r in (_fill_conflict(ctx["conflicts"], f) for f in ctx["fills"]
                            if f.scope == scope and f.symbol == symbol) if r]
    if disputed:
        reasons.append(f"{len(disputed)} fill(s) rest on conflicting broker data not settled: {disputed[0]}")
    attributed = [f for f in ctx["fills"] if f.scope == scope and f.symbol == symbol and ctx["fill_theses"][f.key]]
    net = sum((f.qty if f.side == "buy" else -f.qty for f in attributed), Decimal(0))
    out["attributed_fills_net_qty"] = _txt(net)
    memory_qty = None
    if len(theses) == 1:
        (thesis_id,) = theses
        ops = ctx["ops_by_thesis"].get(thesis_id, [])
        if any(o["scope"] != scope or o["symbol"] != symbol for o in ops):
            reasons.append("this thesis has calls for another account or symbol")
        open_ops = [f"{o['op_key']} ({o['state']})" for o in ops if o["state"] != "applied"]
        if open_ops:
            reasons.append("memory calls not applied: " + ", ".join(open_ops))
        reflected = {k for o in ops if o["state"] == "applied" for k in json.loads(o["source_fills"])}
        missing = [f.key for f in attributed if f.key not in reflected]
        if missing:
            reasons.append(f"{len(missing)} attributed fill(s) are not reflected in memory by an applied call")
        if client is None:
            reasons.append("memory not read (no --memory-dir)")
        else:
            memory_qty = _memory_side(client, thesis_id, symbol, bool(attributed), out, reasons)
    if broker_qty is not None and memory_qty is not None and broker_qty != memory_qty:
        differences.append(f"broker {_txt(broker_qty)} vs memory {_txt(memory_qty)}")
    if memory_qty is not None and memory_qty != net:
        differences.append(f"memory {_txt(memory_qty)} vs attributed fills {_txt(net)}")
    if broker_qty is not None and broker_qty != net:
        differences.append(f"broker {_txt(broker_qty)} vs attributed fills {_txt(net)}")
    out["differences"] = differences
    out["unverified_because"] = reasons
    out["status"] = "unverifiable" if reasons else ("mismatch" if differences else "matched")
    return out


def _memory_side(client: MemoryClient, thesis_id: str, symbol: str, has_fills: bool, out: dict,
                 reasons: list[str]) -> Decimal | None:
    try:
        thesis = client.get(thesis_id)
    except ThesisNotFound:
        reasons.append(f"thesis {thesis_id} not found in memory (missing memory)")
        return None
    except MemoryError_ as exc:
        reasons.append(f"memory could not be read: {exc}")
        return None
    state = thesis.get("status")
    out["memory_status"] = state
    pos = thesis.get("position") or {}
    if state in OPEN_MEMORY_STATES:
        qty = _num(pos.get("shares_remaining", pos.get("shares")))
    elif state == "CLOSED":
        qty = Decimal(0)
    else:
        qty = None
        if has_fills:
            reasons.append(f"thesis is {state} in memory although fills are linked to it")
        else:
            reasons.append(f"thesis is {state}; nothing to compare yet")
    if qty is None and state in OPEN_MEMORY_STATES:
        reasons.append("thesis has no share count")
    out["memory_qty"] = _txt(qty) if qty is not None else None
    # memory has no account binding: another open thesis on the ticker may hold the same shares.
    try:
        others = [t for t in client.list_ticker(symbol)
                  if t.get("thesis_id") != thesis_id and t.get("status") in OPEN_MEMORY_STATES]
    except MemoryError_ as exc:
        reasons.append(f"could not list other theses for {symbol}: {exc}")
    else:
        if others:
            reasons.append(f"memory has other open theses for {symbol} ({', '.join(t['thesis_id'] for t in others)}); "
                           "with no account binding they cannot be told apart")
    return qty
