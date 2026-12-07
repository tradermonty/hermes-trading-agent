"""The broker contract the execution component uses (HERMES-09b).

``PaperBroker`` is what the lifecycle code calls: submit one order, look an
order up by broker id or by ``client_order_id``, list orders in a window,
and request a cancel. ``AlpacaPaperBroker`` (``alpaca_paper``) implements it
for Alpaca Paper; tests use a fake.

The exceptions carry the only conclusions the lifecycle may draw:

* ``SubmitOutcomeUnknown``: the POST may or may not have created an order
  (timeout, connection reset, 5xx, unexpected answer). Never resent.
* ``OrderRejected``: the broker answered the POST with a status that means
  no order was created (401/403). Nothing else is read as a rejection.
* ``OrderNotFound``: a lookup answered 404. One 404 never proves that an
  order was not sent: the order may still be in flight, or the lookup may
  have reached a lagging replica.
* ``BrokerUnavailable``: a read or cancel failed without an answer about the
  order. Nothing is concluded from it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Protocol


# Alpaca order statuses, mapped to the ledger status they settle an intent in.
# Statuses not listed here are not guessed: the lifecycle records them and
# leaves the intent where it is.
OPEN_STATUSES = frozenset(
    {"new", "accepted", "pending_new", "accepted_for_bidding", "calculated", "held", "done_for_day",
     "pending_cancel", "stopped", "suspended"}
)
BROKER_TO_LEDGER = {
    **{s: "SUBMITTED" for s in OPEN_STATUSES},
    "partially_filled": "PARTIALLY_FILLED",
    "filled": "FILLED",
    "canceled": "CANCELED",
    "expired": "EXPIRED",
    "rejected": "REJECTED",
}
# A broker status this component never asks for (it never replaces orders).
UNEXPECTED_STATUSES = frozenset({"replaced", "pending_replace"})


class BrokerError(Exception):
    """Base class for broker answers the lifecycle handles."""


class SubmitOutcomeUnknown(BrokerError):
    """The order may or may not exist at the broker."""


class OrderRejected(BrokerError):
    """The broker refused the POST; no order was created."""

    def __init__(self, status: int, detail: str):
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


class OrderNotFound(BrokerError):
    """A lookup answered 404. Not proof that nothing was sent."""


class BrokerUnavailable(BrokerError):
    """No usable answer (network, timeout, 5xx, 401/403, bad body)."""

    def __init__(self, kind: str, detail: str, status: int | None = None):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.status = status


class BrokerOrderInvalid(BrokerError):
    """An order payload lacks a field the lifecycle needs."""


@dataclass(frozen=True)
class OrderRequest:
    client_order_id: str
    symbol: str
    side: str
    quantity: int
    limit_price: Decimal
    order_type: str = "limit"
    time_in_force: str = "day"


@dataclass(frozen=True)
class BrokerOrder:
    broker_order_id: str
    client_order_id: str
    symbol: str
    side: str
    order_type: str
    time_in_force: str
    quantity: Decimal
    limit_price: Decimal | None
    status: str
    filled_qty: Decimal
    filled_avg_price: Decimal | None
    updated_at: str | None
    raw: dict = field(repr=False, compare=False, default_factory=dict)


@dataclass(frozen=True)
class CancelAnswer:
    """``accepted`` (204), ``not_cancelable`` (422) or ``not_found`` (404)."""

    outcome: str
    http_status: int
    detail: str = ""


class PaperBroker(Protocol):
    def submit_order(self, order: OrderRequest) -> str: ...

    def get_order(self, broker_order_id: str) -> BrokerOrder: ...

    def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder: ...

    def list_orders(self, *, after: datetime, until: datetime) -> list[BrokerOrder]: ...

    def cancel_order(self, broker_order_id: str) -> CancelAnswer: ...


def _decimal(value: object, name: str, *, optional: bool = False) -> Decimal | None:
    if value is None:
        if optional:
            return None
        raise BrokerOrderInvalid(f"order has no {name}")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise BrokerOrderInvalid(f"order {name} {value!r} is not a number") from None
    if not number.is_finite():
        raise BrokerOrderInvalid(f"order {name} {value!r} is not finite")
    return number


def parse_order(data: object) -> BrokerOrder:
    """Read an Alpaca order object. Missing identity or quantity fields are errors."""
    if not isinstance(data, dict):
        raise BrokerOrderInvalid("order payload is not an object")
    for name in ("id", "client_order_id", "symbol", "side", "status"):
        if not isinstance(data.get(name), str) or not data[name]:
            raise BrokerOrderInvalid(f"order has no {name}")
    return BrokerOrder(
        broker_order_id=data["id"],
        client_order_id=data["client_order_id"],
        symbol=data["symbol"],
        side=data["side"],
        order_type=str(data.get("type") or data.get("order_type") or ""),
        time_in_force=str(data.get("time_in_force") or ""),
        quantity=_decimal(data.get("qty"), "qty"),
        limit_price=_decimal(data.get("limit_price"), "limit_price", optional=True),
        status=data["status"],
        filled_qty=_decimal(data.get("filled_qty", "0"), "filled_qty"),
        filled_avg_price=_decimal(data.get("filled_avg_price"), "filled_avg_price", optional=True),
        updated_at=data.get("updated_at") if isinstance(data.get("updated_at"), str) else None,
        raw=data,
    )
