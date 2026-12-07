"""Order lifecycle after the send (HERMES-09b): reconcile, cancel, resolve.

Everything here reads broker state over REST and writes what it learns to
the ledger. Nothing here sends an order, and nothing resends one.

``reconcile_intents``
    For every intent the broker may still change (SUBMITTING, SUBMITTED,
    SUBMIT_UNKNOWN, PARTIALLY_FILLED), look the order up (by broker id when
    known, otherwise by ``client_order_id``) and settle the intent from the
    answer. Then list the account's orders over the window and report broker
    orders the ledger does not know. Run it after a disconnect, after a
    restart, or on a schedule; it does not depend on a stream.

    * A broker order whose terms differ from the intent (symbol, side,
      quantity, limit, type, time in force, client order id, broker id),
      a fill that goes down or above the quantity, or a status this
      component never asks for (``replaced``) moves the intent to CONFLICT.
      CONFLICT keeps the reservation and blocks the symbol until a person
      looks at it.
    * A 404 is recorded as an observation and changes nothing. A failed
      lookup is recorded and changes nothing.

``cancel_intent``
    An operator's cancel of a SUBMITTED or PARTIALLY_FILLED order. The
    request is committed to the ledger before the DELETE. The answer is
    recorded; the status changes only when a later reconcile sees the
    broker's state (``canceled``, or ``filled`` if the fill won the race).

``resolve_not_found``
    The only way to NOT_FOUND. An operator decides, and the evidence must
    all hold at that moment: the intent is at least four days old and its
    New York day has ended (a day order sent after the close works in the
    next session, which a long weekend can push three days out), the lookup
    by ``client_order_id`` answers 404, and a complete order listing over
    the window does not contain it. A 404 alone is never enough.

``resolve_conflict``
    The only way out of CONFLICT: an operator, a reason, and a fresh broker
    read showing the order in a final state. If the order matches the
    intent again the intent takes that state; otherwise OPERATOR_CLOSED.

Every reconcile also looks up, by ``client_order_id``, each intent settled
without a broker order id after it may have reached the broker (REJECTED by
a 401/403, NOT_FOUND), however old, and reports any order the broker holds
for it. The listing reports the same for ABANDONED intents.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from .broker import (
    BROKER_TO_LEDGER,
    UNEXPECTED_STATUSES,
    BrokerOrder,
    BrokerUnavailable,
    CancelAnswer,
    OrderNotFound,
    PaperBroker,
)
from .ledger import CONFLICT_EXIT_KIND, TRANSITIONS, UNSETTLED, ExecutionLedger, LedgerError, market_date, parse_iso
from .policy import ExecutionPolicy

CLIENT_ORDER_PREFIX = "hte-"
# How far before the earliest intent the order listing starts.
LISTING_MARGIN = timedelta(minutes=5)
# The order listing always reaches at least this far back, so terminal intents
# settled without a broker order id (REJECTED at send, NOT_FOUND, ABANDONED)
# are checked against what the broker actually holds.
DEFAULT_LOOKBACK = timedelta(days=1)
# An unknown submission is not settled as NOT_FOUND before this age. A day
# order sent outside regular hours works in the next session, which can be
# more than three calendar days away (a long weekend); four days covers it
# without a market calendar.
MIN_NOT_FOUND_AGE = timedelta(days=4)
# Terminal intents that never got a broker order id: the broker should not hold them.
_NO_ORDER_EXPECTED = ("NOT_FOUND", "ABANDONED", "REJECTED")
# Of those, the ones that went to the broker: each reconcile looks them up directly.
_RECHECKED = ("NOT_FOUND", "REJECTED")
_FINAL_BROKER_STATUSES = frozenset({"filled", "canceled", "expired", "rejected", "replaced"})


class LifecycleError(Exception):
    """The request was refused; the ledger records why when it can."""


@dataclass(frozen=True)
class IntentOutcome:
    intent_id: str
    before: str
    after: str
    action: str  # updated | unchanged | conflict | not_found | lookup_failed | unexpected_status
    detail: str = ""


@dataclass
class ReconcileReport:
    checked_at: datetime
    outcomes: list[IntentOutcome] = field(default_factory=list)
    # Broker orders with this component's client-order-id prefix that no intent knows.
    unledgered_orders: list[BrokerOrder] = field(default_factory=list)
    # Open broker orders placed outside this component (another client order id).
    foreign_open_orders: list[BrokerOrder] = field(default_factory=list)
    # Orders of intents an operator settled as NOT_FOUND that the broker now shows.
    resurfaced_orders: list[BrokerOrder] = field(default_factory=list)
    listing_error: str | None = None
    # Direct lookups of REJECTED-at-send / NOT_FOUND intents that failed.
    recheck_errors: list[str] = field(default_factory=list)

    @property
    def unresolved(self) -> list[IntentOutcome]:
        return [o for o in self.outcomes if o.after in ("SUBMITTING", "SUBMIT_UNKNOWN", "CONFLICT")]

    @property
    def orders_clean(self) -> bool:
        """Every order is accounted for. Order level only: positions are not attributed here."""
        return (
            self.listing_error is None
            and not self.recheck_errors
            and not self.unledgered_orders
            and not self.foreign_open_orders
            and not self.resurfaced_orders
            and not self.unresolved
            and not [o for o in self.outcomes if o.action in ("lookup_failed", "not_found", "unexpected_status")]
        )


def _require_operator(policy: ExecutionPolicy, by: str) -> None:
    if not isinstance(by, str) or by not in policy.authorized_operators:
        raise LifecycleError(f"{by!r} is not an authorized operator in the execution policy")


def _plain(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _mismatches(intent: dict, order: BrokerOrder) -> list[str]:
    found = []
    expected = {
        "client_order_id": (intent["client_order_id"], order.client_order_id),
        "symbol": (intent["symbol"], order.symbol),
        "side": (intent["side"], order.side),
        "order_type": (intent["order_type"], order.order_type),
        "time_in_force": (intent["time_in_force"], order.time_in_force),
    }
    for name, (want, got) in expected.items():
        if want != got:
            found.append(f"{name}: ledger {want!r}, broker {got!r}")
    if Decimal(intent["quantity"]) != order.quantity:
        found.append(f"quantity: ledger {intent['quantity']}, broker {_plain(order.quantity)}")
    if order.limit_price is None or Decimal(intent["limit_price"]) != order.limit_price:
        found.append(f"limit_price: ledger {intent['limit_price']}, broker {_plain(order.limit_price)}")
    if intent["broker_order_id"] and intent["broker_order_id"] != order.broker_order_id:
        found.append(f"broker_order_id: ledger {intent['broker_order_id']}, broker {order.broker_order_id}")
    return found


def _target(intent: dict, order: BrokerOrder) -> tuple[str, list[str]]:
    """The ledger status the broker answer settles the intent in, and why if CONFLICT."""
    problems = _mismatches(intent, order)
    quantity = Decimal(intent["quantity"])
    before = Decimal(intent["filled_qty"] or "0")
    if order.filled_qty < before:
        problems.append(f"filled_qty went down from {_plain(before)} to {_plain(order.filled_qty)}")
    if order.filled_qty < 0 or order.filled_qty > quantity:
        problems.append(f"filled_qty {_plain(order.filled_qty)} is outside 0..{_plain(quantity)}")
    if order.status in UNEXPECTED_STATUSES:
        problems.append(f"broker status {order.status!r}: this component never replaces orders")
    if problems:
        return "CONFLICT", problems
    target = BROKER_TO_LEDGER[order.status]
    if target == "SUBMITTED" and order.filled_qty > 0:
        target = "PARTIALLY_FILLED"  # e.g. pending_cancel or done_for_day after a partial fill
    if target == "FILLED" and order.filled_qty != quantity:
        return "CONFLICT", [f"broker says filled with filled_qty {_plain(order.filled_qty)} of {_plain(quantity)}"]
    if target == "PARTIALLY_FILLED" and order.filled_qty == 0:
        return "CONFLICT", ["broker says partially_filled with filled_qty 0"]
    if target == "REJECTED" and order.filled_qty > 0:
        return "CONFLICT", [f"broker says rejected with filled_qty {_plain(order.filled_qty)}"]
    return target, []


def apply_broker_order(ledger: ExecutionLedger, intent_id: str, order: BrokerOrder, *, now: datetime) -> IntentOutcome:
    """Settle one intent from one broker order answer (inside its own transaction)."""
    with ledger.tx() as db:
        intent = ledger.intent(intent_id)
        if intent is None:
            raise LedgerError(f"no intent {intent_id}")
        before = intent["status"]
        if before not in UNSETTLED:
            raise LifecycleError(f"intent {intent_id} is {before}; the broker no longer changes it here")
        if order.status not in BROKER_TO_LEDGER and order.status not in UNEXPECTED_STATUSES:
            ledger.note(db, intent_id, now, "unexpected_broker_status",
                        {"broker_status": order.status, "broker_order_id": order.broker_order_id})
            return IntentOutcome(intent_id, before, before, "unexpected_status", order.status)
        target, problems = _target(intent, order)
        if target != before and (before, target) not in TRANSITIONS:
            problems = [f"broker status {order.status!r} cannot follow ledger status {before}"]
            target = "CONFLICT"
        fields = {
            "broker_status": order.status,
            "filled_qty": _plain(order.filled_qty),
            "filled_avg_price": _plain(order.filled_avg_price),
            "broker_updated_at": order.updated_at,
        }
        unchanged = (target == before and intent["broker_order_id"] and _same_fields(intent, fields))
        if unchanged:
            return IntentOutcome(intent_id, before, before, "unchanged", order.status)
        detail = {"broker_status": order.status, "filled_qty": fields["filled_qty"],
                  "filled_avg_price": fields["filled_avg_price"], "broker_order_id": order.broker_order_id}
        if problems:
            detail["conflict"] = problems
        # A CONFLICT never writes another order's id into the intent.
        broker_id = order.broker_order_id if target != "CONFLICT" else None
        if target == "CONFLICT":
            fields = {"broker_status": order.status}
        ledger.record_broker(db, intent_id, now, to=target, kind="conflict" if problems else "broker_state",
                             detail=detail, broker_order_id=broker_id, fields=fields)
    action = "conflict" if target == "CONFLICT" else "updated"
    return IntentOutcome(intent_id, before, target, action, "; ".join(problems) or order.status)


def _same_fields(intent: dict, fields: dict[str, str | None]) -> bool:
    """Compare broker fields as numbers where they are numbers ("0" == "0.0")."""
    for key, value in fields.items():
        old = intent[key]
        if key in ("filled_qty", "filled_avg_price") and old is not None and value is not None:
            if Decimal(old) != Decimal(value):
                return False
        elif old != value:
            return False
    return True


def _lookup(broker: PaperBroker, intent: dict) -> BrokerOrder:
    if intent["broker_order_id"]:
        return broker.get_order(intent["broker_order_id"])
    return broker.get_order_by_client_id(intent["client_order_id"])


def reconcile_intents(ledger: ExecutionLedger, broker: PaperBroker, *, now: datetime,
                      since: datetime | None = None) -> ReconcileReport:
    """Settle every unsettled intent from broker REST state, then look for unknown orders."""
    report = ReconcileReport(checked_at=now)
    rows = [r for r in ledger.intents() if r["status"] in UNSETTLED]
    for row in rows:
        intent_id = row["intent_id"]
        via = "broker_order_id" if row["broker_order_id"] else "client_order_id"
        try:
            order = _lookup(broker, row)
        except OrderNotFound as exc:
            kind = "lookup_not_found" if row["broker_order_id"] else "not_found_observation"
            with ledger.tx() as db:
                ledger.note(db, intent_id, now, kind, {"via": via, "detail": str(exc)})
            report.outcomes.append(IntentOutcome(intent_id, row["status"], row["status"], "not_found", f"404 via {via}"))
            continue
        except BrokerUnavailable as exc:
            with ledger.tx() as db:
                ledger.note(db, intent_id, now, "lookup_failed", {"via": via, "kind": exc.kind, "detail": exc.detail})
            report.outcomes.append(IntentOutcome(intent_id, row["status"], row["status"], "lookup_failed", exc.kind))
            continue
        report.outcomes.append(apply_broker_order(ledger, intent_id, order, now=now))

    all_rows = ledger.intents()
    # Intents settled without a broker order id are looked up directly on every
    # reconcile: the listing window may no longer reach back to them.
    for row in all_rows:
        if row["status"] not in _RECHECKED or row["broker_order_id"]:
            continue
        try:
            order = broker.get_order_by_client_id(row["client_order_id"])
        except OrderNotFound:
            continue
        except BrokerUnavailable as exc:
            report.recheck_errors.append(f"{row['intent_id']}: {exc.kind}")
            continue
        report.resurfaced_orders.append(order)
    starts = [parse_iso(r["created_at"]) for r in rows] + [now - DEFAULT_LOOKBACK]
    after = min(starts) - LISTING_MARGIN
    if since is not None:
        after = min(after, since)
    try:
        listed = broker.list_orders(after=after, until=now)
    except BrokerUnavailable as exc:
        report.listing_error = f"{exc.kind}: {exc.detail}"
        return report
    by_client = {r["client_order_id"]: r for r in all_rows}
    for order in listed:
        known = by_client.get(order.client_order_id)
        if known is None:
            if order.client_order_id.startswith(CLIENT_ORDER_PREFIX):
                report.unledgered_orders.append(order)
            elif order.status in BROKER_TO_LEDGER and BROKER_TO_LEDGER[order.status] in ("SUBMITTED", "PARTIALLY_FILLED"):
                report.foreign_open_orders.append(order)
        elif (known["status"] in _NO_ORDER_EXPECTED and not known["broker_order_id"]
              and order.broker_order_id not in {o.broker_order_id for o in report.resurfaced_orders}):
            # REJECTED at send (a 401/403), NOT_FOUND or ABANDONED, yet the broker holds the order.
            report.resurfaced_orders.append(order)
    return report


def cancel_intent(ledger: ExecutionLedger, broker: PaperBroker, policy: ExecutionPolicy, intent_id: str, *,
                  by: str, now: datetime) -> CancelAnswer | None:
    """Ask the broker to cancel. Returns its answer, or None when the answer was lost."""
    _require_operator(policy, by)
    with ledger.tx() as db:
        intent = ledger.intent(intent_id)
        if intent is None:
            raise LifecycleError(f"no intent {intent_id}")
        if intent["status"] not in ("SUBMITTED", "PARTIALLY_FILLED") or not intent["broker_order_id"]:
            raise LifecycleError(
                f"intent {intent_id} is {intent['status']}; only SUBMITTED or PARTIALLY_FILLED orders with a broker "
                "order id are cancelled. Reconcile an unknown submission first"
            )
        ledger.note(db, intent_id, now, "cancel_requested", {"by": by, "broker_order_id": intent["broker_order_id"]})
    try:
        answer = broker.cancel_order(intent["broker_order_id"])
    except BrokerUnavailable as exc:
        with ledger.tx() as db:
            ledger.note(db, intent_id, now, "cancel_unknown", {"kind": exc.kind, "detail": exc.detail})
        return None
    with ledger.tx() as db:
        ledger.note(db, intent_id, now, f"cancel_{answer.outcome}", {"http_status": answer.http_status,
                                                                      "detail": answer.detail})
    return answer


def resolve_not_found(ledger: ExecutionLedger, broker: PaperBroker, policy: ExecutionPolicy, intent_id: str, *,
                      by: str, reason: str, now: datetime) -> dict:
    """Settle an unknown submission as NOT_FOUND, only with all the evidence. Returns the intent."""
    _require_operator(policy, by)
    if not isinstance(reason, str) or not reason.strip():
        raise LifecycleError("a reason is required")
    intent = ledger.intent(intent_id)
    if intent is None:
        raise LifecycleError(f"no intent {intent_id}")
    if intent["status"] not in ("SUBMITTING", "SUBMIT_UNKNOWN") or intent["broker_order_id"]:
        raise LifecycleError(f"intent {intent_id} is {intent['status']}; only an unknown submission can be NOT_FOUND")
    refused: list[str] = []
    created = parse_iso(intent["created_at"])
    if market_date(now) <= intent["market_date"] or now - created < MIN_NOT_FOUND_AGE:
        refused.append(
            f"the intent was created {created.isoformat()}; NOT_FOUND needs {MIN_NOT_FOUND_AGE.days} days, so a day "
            "order sent after the close cannot still be waiting for its session"
        )
    lookup = "not run"
    if not refused:
        try:
            order = broker.get_order_by_client_id(intent["client_order_id"])
        except OrderNotFound:
            lookup = "404"
        except BrokerUnavailable as exc:
            refused.append(f"lookup by client_order_id failed ({exc.kind}); nothing is concluded")
        else:
            outcome = apply_broker_order(ledger, intent_id, order, now=now)
            raise LifecycleError(f"the broker has the order ({order.status}); intent is now {outcome.after}")
    window = (parse_iso(intent["created_at"]) - LISTING_MARGIN, now)
    listed_count = None
    if not refused:
        try:
            listed = broker.list_orders(after=window[0], until=window[1])
        except BrokerUnavailable as exc:
            refused.append(f"order listing failed ({exc.kind}); without a complete listing nothing is concluded")
        else:
            listed_count = len(listed)
            match = [o for o in listed if o.client_order_id == intent["client_order_id"]]
            if match:
                outcome = apply_broker_order(ledger, intent_id, match[0], now=now)
                raise LifecycleError(f"the order listing has the order ({match[0].status}); intent is now {outcome.after}")
    evidence = {"by": by, "reason": reason, "lookup_by_client_order_id": lookup, "listed_orders": listed_count,
                "listing_window": [window[0].isoformat(), window[1].isoformat()]}
    with ledger.tx() as db:
        if refused:
            ledger.note(db, intent_id, now, "not_found_refused", {**evidence, "refused": refused})
        else:
            ledger.move(db, intent_id, "NOT_FOUND", now, "resolved_not_found", evidence)
    if refused:
        raise LifecycleError("; ".join(refused))
    return ledger.intent(intent_id)


def resolve_conflict(ledger: ExecutionLedger, broker: PaperBroker, policy: ExecutionPolicy, intent_id: str, *,
                     by: str, reason: str, now: datetime) -> dict:
    """Settle a CONFLICT once the broker shows the order in a final state. Returns the intent.

    The operator has dealt with the order at the broker (for example
    cancelled it by hand). A fresh read must show the order final:
    ``filled``, ``canceled``, ``expired``, ``rejected`` or ``replaced``.

    * If every check that ``reconcile_intents`` applies now passes (terms,
      fills, status), the intent takes that state with the broker's fill
      figures and order id.
    * Otherwise it becomes OPERATOR_CLOSED: the ledger no longer describes
      the order, and any shares it bought are the operator's to manage. The
      broker's answer and the remaining problems are in the event.

    Both release the reservation. A working order, a 404 or a failed read is
    refused and recorded.
    """
    _require_operator(policy, by)
    if not isinstance(reason, str) or not reason.strip():
        raise LifecycleError("a reason is required")
    intent = ledger.intent(intent_id)
    if intent is None:
        raise LifecycleError(f"no intent {intent_id}")
    if intent["status"] != "CONFLICT":
        raise LifecycleError(f"intent {intent_id} is {intent['status']}, not CONFLICT")
    refused = None
    order = None
    try:
        order = _lookup(broker, intent)
    except OrderNotFound:
        refused = "the broker answers 404; a conflict is not settled without the order"
    except BrokerUnavailable as exc:
        refused = f"the broker read failed ({exc.kind}); nothing is concluded"
    if order is not None and order.status not in _FINAL_BROKER_STATUSES:
        refused = f"the broker order is {order.status}; it must be final ({', '.join(sorted(_FINAL_BROKER_STATUSES))})"
    detail = {"by": by, "reason": reason}
    if order is not None:
        detail.update({"broker_status": order.status, "broker_order_id": order.broker_order_id,
                       "filled_qty": _plain(order.filled_qty), "filled_avg_price": _plain(order.filled_avg_price)})
    with ledger.tx() as db:
        if refused:
            ledger.note(db, intent_id, now, "conflict_resolution_refused", {**detail, "refused": refused})
        else:
            target, problems = (("CONFLICT", ["replaced"]) if order.status in UNEXPECTED_STATUSES
                                else _target(intent, order))
            if not problems and target in ("FILLED", "CANCELED", "EXPIRED", "REJECTED"):
                ledger.record_broker(
                    db, intent_id, now, to=target, kind=CONFLICT_EXIT_KIND, detail=detail,
                    broker_order_id=order.broker_order_id,
                    fields={"broker_status": order.status, "filled_qty": _plain(order.filled_qty),
                            "filled_avg_price": _plain(order.filled_avg_price), "broker_updated_at": order.updated_at},
                )
            else:
                ledger.record_broker(
                    db, intent_id, now, to="OPERATOR_CLOSED", kind=CONFLICT_EXIT_KIND,
                    detail={**detail, "still_conflicting": problems or [f"broker status {order.status}"]},
                    broker_order_id=None, fields={"broker_status": order.status, "broker_updated_at": order.updated_at},
                )
    if refused:
        raise LifecycleError(refused)
    return ledger.intent(intent_id)
