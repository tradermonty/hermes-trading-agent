"""Prepare an entry intent, then send it once.

``prepare_entry`` checks the request, and in the same write transaction
reserves its notional and commits the intent with its ``client_order_id``.
It sends nothing.

``send_prepared`` re-runs every check with fresh inputs, commits the move to
``SUBMITTING``, and only then calls the sender, exactly once. Any exception
from the sender, or an answer without a broker order id, leaves the intent
``SUBMIT_UNKNOWN``: the order may or may not exist at the broker. It is never
sent again under the same or a new ``client_order_id``; ``lifecycle``
resolves it from broker state. A ``client_order_id`` alone does not make a
send exactly-once. Only ``OrderRejected`` (the broker answered 401/403, so
no order exists) settles the intent as ``REJECTED`` at send time.

The sender is any object with ``submit_order(OrderRequest) -> str``:
``AlpacaPaperBroker`` for Alpaca Paper, or a fake in tests.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Protocol

from .broker import OrderRejected, OrderRequest
from .gate import EntryContext, EntryRequest, ExecutionAuthorization, evaluate_entry
from .ledger import ExecutionLedger, market_date, parse_iso
from .policy import ExecutionPolicy


class EntryRefused(Exception):
    """The entry was refused; the reasons say why. Nothing was sent."""

    def __init__(self, reasons: list[str]):
        super().__init__("; ".join(reasons))
        self.reasons = list(reasons)


class OrderSender(Protocol):
    def submit_order(self, order: OrderRequest) -> str: ...


def _same_terms(row: dict, req: EntryRequest) -> bool:
    return (
        row["strategy"] == req.strategy
        and row["symbol"] == req.symbol
        and row["side"] == req.side
        and row["quantity"] == str(req.quantity)
        and isinstance(req.limit_price, Decimal)
        and Decimal(row["limit_price"]) == req.limit_price
    )


def prepare_entry(ledger: ExecutionLedger, policy: ExecutionPolicy, req: EntryRequest, ctx: EntryContext, *,
                  now: datetime) -> dict:
    """Check, reserve and persist one entry intent. Returns the intent with ``notes``."""
    refused: list[str] | None = None
    with ledger.tx() as db:
        existing = ledger.by_request(req.request_id) if isinstance(req.request_id, str) else None
        if existing is not None:
            if _same_terms(existing, req):
                return {**existing, "notes": []}
            refused = [f"request_id {req.request_id!r} was already used with other terms (intent {existing['intent_id']})"]
        else:
            result = evaluate_entry(policy, req, ctx, ledger.view(now), now)
            if result.ok:
                row = ledger.insert_intent(db, policy, req, now, result.notes)
                return {**row, "notes": result.notes}
            refused = result.reasons
        ledger.record_refusal(db, req, refused, now)
    raise EntryRefused(refused)


def _request_of(row: dict) -> EntryRequest:
    quantity = int(row["quantity"])
    price = Decimal(row["limit_price"])
    return EntryRequest(
        request_id=row["request_id"],
        strategy=row["strategy"],
        symbol=row["symbol"],
        side=row["side"],
        quantity=quantity,
        limit_price=price,
        research_ticket_id=row["research_ticket_id"],
        authorization=ExecutionAuthorization(
            authorized_by=row["authorized_by"],
            authorized_at=parse_iso(row["authorized_at"]),
            request_id=row["request_id"],
            symbol=row["symbol"],
            side=row["side"],
            quantity=quantity,
            limit_price=price,
        ),
    )


def send_prepared(ledger: ExecutionLedger, policy: ExecutionPolicy, intent_id: str, sender: OrderSender,
                  ctx: EntryContext, *, now: datetime) -> dict:
    """Re-check, mark SUBMITTING (committed), then send once. Returns the intent."""
    refused: list[str] | None = None
    with ledger.tx() as db:
        row = ledger.intent(intent_id)
        if row is None:
            refused = [f"no intent {intent_id}"]
        elif row.get("purpose", "entry") != "entry":
            refused = [f"intent {intent_id} is an exit; it is sent by exits.send_prepared_exit"]
        elif row["status"] != "PREPARED":
            refused = [f"intent {intent_id} is {row['status']}; only PREPARED intents are sent, and nothing is resent"]
        elif row["market_date"] != market_date(now):
            refused = [
                f"intent {intent_id} was prepared for {row['market_date']} (New York); a day order is sent the same "
                "day only. Abandon it and prepare a new one"
            ]
        elif row["policy_sha256"] != policy.sha256:
            refused = ["the execution policy changed since this intent was prepared; abandon it and prepare a new one"]
        else:
            result = evaluate_entry(policy, _request_of(row), ctx, ledger.view(now, exclude=intent_id), now)
            if result.ok:
                ledger.move(db, intent_id, "SUBMITTING", now, "submitting", {"notes": result.notes})
            else:
                refused = result.reasons
                ledger.note(db, intent_id, now, "recheck_refused", {"reasons": refused})
    if refused is not None:
        raise EntryRefused(refused)
    return send_once(ledger, intent_id, row, sender, now=now)


def send_once(ledger: ExecutionLedger, intent_id: str, row: dict, sender: OrderSender, *, now: datetime) -> dict:
    """Send an intent already committed as SUBMITTING, exactly once. Shared by entries and exits."""
    order = OrderRequest(
        client_order_id=row["client_order_id"],
        symbol=row["symbol"],
        side=row["side"],
        quantity=int(row["quantity"]),
        limit_price=Decimal(row["limit_price"]),
        order_type=row["order_type"],
        time_in_force=row["time_in_force"],
    )
    try:
        broker_order_id = sender.submit_order(order)
    except OrderRejected as exc:
        # The broker answered that it created no order (401/403). Nothing is resent.
        with ledger.tx() as db:
            ledger.move(db, intent_id, "REJECTED", now, "send_rejected", {"http_status": exc.status, "detail": exc.detail})
        return ledger.intent(intent_id)
    except Exception as exc:  # noqa: BLE001 - any other failure leaves the outcome unknown
        with ledger.tx() as db:
            ledger.move(db, intent_id, "SUBMIT_UNKNOWN", now, "send_failed", f"{type(exc).__name__}: {exc}")
        return ledger.intent(intent_id)
    with ledger.tx() as db:
        if isinstance(broker_order_id, str) and broker_order_id:
            ledger.move(db, intent_id, "SUBMITTED", now, "submitted", {"broker_order_id": broker_order_id},
                        broker_order_id=broker_order_id)
        else:
            ledger.move(db, intent_id, "SUBMIT_UNKNOWN", now, "no_broker_order_id", f"sender returned {broker_order_id!r}")
    return ledger.intent(intent_id)
