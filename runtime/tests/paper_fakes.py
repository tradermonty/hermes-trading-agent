"""Test-only fake brokers for HERMES-09b. Nothing here reaches Alpaca.

* ``order_fixture`` loads an Alpaca order payload from
  ``fixtures/execution/`` (shapes follow the Alpaca Trading API order
  object; values are invented) and lets a test override fields.
* ``FakeTransport`` is a ``requests`` transport adapter for
  ``AlpacaPaperBroker``: each (method, path) has a queue of answers, where an
  answer is ``(status, body)`` or an exception to raise (for timeouts).
* ``FakePaperBroker`` is an in-memory ``PaperBroker`` for the lifecycle
  tests, with switches for the failure cases (accept then time out, lagging
  404s, lost cancel answers).
"""
from __future__ import annotations

import copy
import json
from collections import defaultdict, deque
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import requests
from requests.adapters import BaseAdapter

from hermes_trading_runtime.execution.broker import (
    BrokerOrder,
    BrokerUnavailable,
    CancelAnswer,
    OrderNotFound,
    SubmitOutcomeUnknown,
    parse_order,
)

FIXTURES = Path(__file__).parent / "fixtures" / "execution"
ORDER_ID = "61e69015-8549-4bfd-b9c3-01e75843f47d"


def order_fixture(name: str = "order_new", **overrides) -> dict:
    data = json.loads((FIXTURES / f"{name}.json").read_text())
    data.update(overrides)
    return data


def _response(request: requests.PreparedRequest, status: int, body: object) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = body if isinstance(body, bytes) else json.dumps(body).encode()  # noqa: SLF001
    response.headers["Content-Type"] = "application/json"
    response.request = request
    response.url = request.url
    return response


class FakeTransport(BaseAdapter):
    def __init__(self):
        super().__init__()
        self.answers: dict[tuple[str, str], deque] = defaultdict(deque)
        self.requests: list[requests.PreparedRequest] = []

    def queue(self, method: str, path: str, *answers: object) -> None:
        self.answers[(method, path)].extend(answers)

    def send(self, request, **kwargs):  # noqa: ANN001 - requests adapter signature
        self.requests.append(request)
        parts = urlsplit(request.url)
        queue = self.answers.get((request.method, parts.path))
        if not queue:
            raise AssertionError(f"unexpected {request.method} {parts.path}")
        answer = queue.popleft()
        if isinstance(answer, BaseException):
            raise answer
        status, body = answer
        return _response(request, status, body)

    def close(self) -> None:
        pass

    def calls(self) -> list[tuple[str, str, dict]]:
        out = []
        for r in self.requests:
            parts = urlsplit(r.url)
            out.append((r.method, parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}))
        return out


class FakePaperBroker:
    """In-memory broker. Orders are Alpaca-shaped dicts keyed by broker id."""

    def __init__(self):
        self.orders: dict[str, dict] = {}
        self.submitted: list = []
        self.next_id = 0
        # submit behaviour: "accept", "accept_then_timeout", "timeout_before_accept"
        self.submit_mode = "accept"
        self.lookup_404s = 0  # answer 404 this many times to by-client-id lookups even if the order exists
        self.lookup_down = False
        self.listing_down = False
        self.cancel_mode = "accept"  # accept | lost | not_cancelable
        self.cancels: list[str] = []
        self.calls: list[str] = []

    # helpers for tests
    def add_order(self, payload: dict) -> str:
        self.orders[payload["id"]] = copy.deepcopy(payload)
        return payload["id"]

    def set_state(self, broker_id: str, **fields) -> None:
        self.orders[broker_id].update(fields)

    # PaperBroker
    def submit_order(self, order) -> str:  # noqa: ANN001
        self.calls.append("submit")
        self.submitted.append(order)
        if self.submit_mode == "timeout_before_accept":
            raise SubmitOutcomeUnknown("POST /v2/orders: ReadTimeout; the order may exist")
        self.next_id += 1
        broker_id = f"00000000-0000-4000-8000-{self.next_id:012d}"
        self.orders[broker_id] = order_fixture(
            id=broker_id, client_order_id=order.client_order_id, symbol=order.symbol, side=order.side,
            qty=str(order.quantity), limit_price=format(order.limit_price, "f"), type=order.order_type,
            time_in_force=order.time_in_force,
        )
        if self.submit_mode == "accept_then_timeout":
            raise SubmitOutcomeUnknown("POST /v2/orders: ReadTimeout; the order may exist")
        return broker_id

    def get_order(self, broker_order_id: str) -> BrokerOrder:
        self.calls.append(f"get:{broker_order_id}")
        if self.lookup_down:
            raise BrokerUnavailable("network", "ConnectionError")
        if broker_order_id not in self.orders:
            raise OrderNotFound("404")
        return parse_order(self.orders[broker_order_id])

    def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder:
        self.calls.append(f"by_client:{client_order_id}")
        if self.lookup_down:
            raise BrokerUnavailable("network", "ConnectionError")
        if self.lookup_404s > 0:
            self.lookup_404s -= 1
            raise OrderNotFound("404")
        for payload in self.orders.values():
            if payload["client_order_id"] == client_order_id:
                return parse_order(payload)
        raise OrderNotFound("404")

    def list_orders(self, *, after: datetime, until: datetime) -> list[BrokerOrder]:
        self.calls.append("list")
        if self.listing_down:
            raise BrokerUnavailable("incomplete_listing", "more than 20 pages")
        out = []
        for payload in self.orders.values():
            submitted = datetime.fromisoformat(payload["submitted_at"].replace("Z", "+00:00"))
            if after < submitted <= until:
                out.append(parse_order(payload))
        return out

    def cancel_order(self, broker_order_id: str) -> CancelAnswer:
        self.calls.append(f"cancel:{broker_order_id}")
        self.cancels.append(broker_order_id)
        if self.cancel_mode == "lost":
            raise BrokerUnavailable("network", "ReadTimeout; the cancel may have arrived")
        if broker_order_id not in self.orders:
            return CancelAnswer("not_found", 404)
        if self.cancel_mode == "not_cancelable":
            return CancelAnswer("not_cancelable", 422, "order is not cancelable")
        self.orders[broker_order_id]["status"] = "pending_cancel"
        return CancelAnswer("accepted", 204)


def fill(payload: dict, qty: str, avg: str = "100.08") -> dict:
    """The payload after ``qty`` shares filled in total."""
    done = Decimal(qty) == Decimal(payload["qty"])
    return {**payload, "filled_qty": qty, "filled_avg_price": avg,
            "status": "filled" if done else "partially_filled"}
