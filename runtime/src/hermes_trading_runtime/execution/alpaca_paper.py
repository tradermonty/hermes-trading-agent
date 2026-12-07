"""Alpaca Paper order access for the execution component (HERMES-09b).

``AlpacaPaperBroker`` implements ``PaperBroker`` against the Alpaca Paper
Trading API with plain ``requests``. Its session is sealed like the observe
adapter's (``adapters/alpaca/transport.py``), with a different allowlist:

* host ``paper-api.alpaca.markets`` over HTTPS only. The live host is not
  reachable from this class; there is no setting that changes the host.
* ``POST /v2/orders``, ``GET /v2/orders``, ``GET /v2/orders/<uuid>``,
  ``GET /v2/orders:by_client_order_id`` and ``DELETE /v2/orders/<uuid>``.
  Nothing else: no replace, no cancel-all, no positions close, no account
  configuration.

The POST is made once and never retried here. A timeout, a connection error
or any answer other than 2xx and 401/403 raises ``SubmitOutcomeUnknown``:
the order may exist. 401/403 raise ``OrderRejected``. A 2xx answer whose
``client_order_id`` is not the one sent is also unknown, not success.

Reads and cancels are single attempts too; the lifecycle decides what to do
next. No call here concludes that an order was not sent.

Nothing in the test suite reaches Alpaca: tests mount a fake transport.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import requests
from requests.adapters import BaseAdapter, HTTPAdapter

from ..adapters.alpaca.client import AlpacaCredentials, load_credentials
from .broker import (
    BrokerOrder,
    BrokerOrderInvalid,
    BrokerUnavailable,
    CancelAnswer,
    OrderNotFound,
    OrderRejected,
    OrderRequest,
    SubmitOutcomeUnknown,
    parse_order,
)

PAPER_HOST = "paper-api.alpaca.markets"
PAPER_BASE_URL = f"https://{PAPER_HOST}"
# (connect, read) seconds. A POST that times out is SUBMIT_UNKNOWN.
DEFAULT_TIMEOUT = (10, 30)
LIST_PAGE_LIMIT = 500
MAX_LIST_PAGES = 20
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_ORDER_PATH = re.compile(r"/v2/orders/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
REJECT_STATUSES = (401, 403)


class OrderRequestRefused(RuntimeError):
    """A request outside the execution allowlist was attempted and not sent."""


def check_order_request(method: str | None, url: str | None, *, final: bool = True) -> None:
    """``final=False`` is the early check in ``Session.request``, before requests adds ``params``."""
    method = (method or "").upper()
    parts = urlsplit(url or "")
    if parts.scheme != "https" or parts.hostname != PAPER_HOST or parts.port not in (None, 443):
        raise OrderRequestRefused(f"{method} {parts.scheme}://{parts.netloc} refused: only {PAPER_BASE_URL} is allowed")
    if parts.username or parts.password:
        raise OrderRequestRefused("credentials in the URL are refused")
    path = parts.path
    query = parse_qs(parts.query, keep_blank_values=True)
    if method == "POST" and path == "/v2/orders" and not parts.query:
        return
    if method == "GET" and path == "/v2/orders":
        return
    if method == "GET" and path == "/v2/orders:by_client_order_id" and not final:
        return
    if method == "GET" and path == "/v2/orders:by_client_order_id" and set(query) == {"client_order_id"} \
            and len(query["client_order_id"]) == 1:
        return
    if method in ("GET", "DELETE") and _ORDER_PATH.fullmatch(path) and not parts.query:
        return
    raise OrderRequestRefused(f"{method} {path} refused: not in the execution allowlist")


class _GuardedAdapter(BaseAdapter):
    def __init__(self, inner: BaseAdapter):
        super().__init__()
        self._inner = inner

    def send(self, request, **kwargs):  # noqa: ANN001 - requests adapter signature
        check_order_request(request.method, request.url)
        return self._inner.send(request, **kwargs)

    def close(self) -> None:
        self._inner.close()


class PaperOrderSession(requests.Session):
    """A session that can only reach the Alpaca Paper order endpoints."""

    def __init__(self, inner: BaseAdapter | None = None):
        super().__init__()
        self.adapters.clear()
        guarded = _GuardedAdapter(inner or HTTPAdapter(max_retries=0))
        super().mount("https://", guarded)
        super().mount("http://", guarded)  # plain http reaches the guard and is refused
        self.trust_env = False  # no proxy or netrc credentials from the environment
        self._sealed = True

    def mount(self, prefix, adapter):  # noqa: ANN001 - requests signature
        if getattr(self, "_sealed", False):
            raise OrderRequestRefused("the order session does not accept another transport adapter")
        super().mount(prefix, adapter)

    def request(self, method, url, *args, **kwargs):  # noqa: ANN001 - requests signature
        check_order_request(method, url, final=False)
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = DEFAULT_TIMEOUT
        kwargs["allow_redirects"] = False
        return super().request(method, url, *args, **kwargs)

    def send(self, request, **kwargs):  # noqa: ANN001 - requests signature
        check_order_request(request.method, request.url)
        return super().send(request, **kwargs)


def _short(body: bytes, limit: int = 200) -> str:
    return body.decode("utf-8", errors="replace").strip().replace("\n", " ")[:limit]


def _iso(when: datetime) -> str:
    if when.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_ts(text: object) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else None


class AlpacaPaperBroker:
    """``PaperBroker`` for Alpaca Paper. Public methods are the allowlist."""

    def __init__(self, credentials: AlpacaCredentials, *, transport: BaseAdapter | None = None,
                 timeout: tuple[float, float] = DEFAULT_TIMEOUT):
        if not isinstance(credentials, AlpacaCredentials):
            raise TypeError("credentials must be AlpacaCredentials")
        self._session = PaperOrderSession(transport)
        self._session.headers.update(
            {"APCA-API-KEY-ID": credentials.key_id, "APCA-API-SECRET-KEY": credentials.secret_key}
        )
        self._timeout = timeout

    @classmethod
    def from_credentials_file(cls, path: Path, **kwargs) -> AlpacaPaperBroker:
        return cls(load_credentials(path), **kwargs)

    def __repr__(self) -> str:
        return f"AlpacaPaperBroker({PAPER_BASE_URL})"

    # -- submit ----------------------------------------------------------------

    def submit_order(self, order: OrderRequest) -> str:
        body = {
            "symbol": order.symbol,
            "qty": str(order.quantity),
            "side": order.side,
            "type": order.order_type,
            "time_in_force": order.time_in_force,
            "limit_price": format(order.limit_price, "f"),
            "client_order_id": order.client_order_id,
        }
        try:
            response = self._session.post(f"{PAPER_BASE_URL}/v2/orders", json=body, timeout=self._timeout)
        except OrderRequestRefused:
            raise
        except requests.RequestException as exc:
            raise SubmitOutcomeUnknown(f"POST /v2/orders: {type(exc).__name__}; the order may exist") from None
        status = response.status_code
        if status in REJECT_STATUSES:
            raise OrderRejected(status, _short(response.content))
        if not 200 <= status < 300:
            raise SubmitOutcomeUnknown(f"POST /v2/orders: HTTP {status}: {_short(response.content)}; the order may exist")
        try:
            placed = parse_order(json.loads(response.content, parse_float=Decimal))
        except (ValueError, BrokerOrderInvalid) as exc:
            raise SubmitOutcomeUnknown(f"POST /v2/orders: HTTP {status} with an unreadable order ({exc})") from None
        if placed.client_order_id != order.client_order_id:
            raise SubmitOutcomeUnknown(
                f"POST /v2/orders answered with client_order_id {placed.client_order_id!r}, not {order.client_order_id!r}"
            )
        return placed.broker_order_id

    # -- reads -------------------------------------------------------------------

    def _get(self, path: str, params: dict | None = None) -> object:
        try:
            response = self._session.get(f"{PAPER_BASE_URL}{path}", params=params, timeout=self._timeout)
        except OrderRequestRefused:
            raise
        except requests.RequestException as exc:
            raise BrokerUnavailable("network", f"GET {path}: {type(exc).__name__}") from None
        status = response.status_code
        if status == 404:
            raise OrderNotFound(f"GET {path}: 404")
        if status in REJECT_STATUSES:
            raise BrokerUnavailable("auth_failed", f"GET {path}: {_short(response.content)}", status)
        if not 200 <= status < 300:
            raise BrokerUnavailable("http_error", f"GET {path}: HTTP {status}: {_short(response.content)}", status)
        try:
            return json.loads(response.content, parse_float=Decimal)
        except ValueError:
            raise BrokerUnavailable("invalid_response", f"GET {path}: body is not JSON", status) from None

    def _order(self, data: object, path: str) -> BrokerOrder:
        try:
            return parse_order(data)
        except BrokerOrderInvalid as exc:
            raise BrokerUnavailable("invalid_response", f"GET {path}: {exc}") from None

    def get_order(self, broker_order_id: str) -> BrokerOrder:
        if not isinstance(broker_order_id, str) or not _UUID.fullmatch(broker_order_id):
            raise ValueError(f"not an Alpaca order id: {broker_order_id!r}")
        path = f"/v2/orders/{broker_order_id}"
        return self._order(self._get(path), path)

    def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder:
        if not isinstance(client_order_id, str) or not client_order_id:
            raise ValueError("client_order_id is required")
        path = "/v2/orders:by_client_order_id"
        return self._order(self._get(path, {"client_order_id": client_order_id}), path)

    def list_orders(self, *, after: datetime, until: datetime) -> list[BrokerOrder]:
        """Every order submitted in (after, until], all statuses, or ``BrokerUnavailable``.

        Pages forward by ``submitted_at``. A listing that cannot be shown to
        be complete raises instead of returning a partial list.
        """
        path = "/v2/orders"
        seen: dict[str, BrokerOrder] = {}
        cursor = after
        for _ in range(MAX_LIST_PAGES):
            params = {"status": "all", "after": _iso(cursor), "until": _iso(until), "direction": "asc",
                      "limit": str(LIST_PAGE_LIMIT), "nested": "false"}
            try:
                data = self._get(path, params)
            except OrderNotFound:
                raise BrokerUnavailable("http_error", f"GET {path}: 404") from None
            if not isinstance(data, list):
                raise BrokerUnavailable("invalid_response", f"GET {path}: not a list")
            for item in data:
                placed = self._order(item, path)
                seen[placed.broker_order_id] = placed
            if len(data) < LIST_PAGE_LIMIT:
                return list(seen.values())
            last = _parse_ts(data[-1].get("submitted_at")) if isinstance(data[-1], dict) else None
            if last is None:
                raise BrokerUnavailable("incomplete_listing", f"GET {path}: a full page without submitted_at")
            # ``after`` is exclusive; step back so orders sharing the last timestamp are not skipped.
            nxt = last - timedelta(microseconds=1)
            if nxt <= cursor:
                raise BrokerUnavailable("incomplete_listing", f"GET {path}: more than {LIST_PAGE_LIMIT} orders share one time")
            cursor = nxt
        raise BrokerUnavailable("incomplete_listing", f"GET {path}: more than {MAX_LIST_PAGES} pages")

    # -- cancel ------------------------------------------------------------------

    def cancel_order(self, broker_order_id: str) -> CancelAnswer:
        if not isinstance(broker_order_id, str) or not _UUID.fullmatch(broker_order_id):
            raise ValueError(f"not an Alpaca order id: {broker_order_id!r}")
        path = f"/v2/orders/{broker_order_id}"
        try:
            response = self._session.delete(f"{PAPER_BASE_URL}{path}", timeout=self._timeout)
        except OrderRequestRefused:
            raise
        except requests.RequestException as exc:
            raise BrokerUnavailable("network", f"DELETE {path}: {type(exc).__name__}; the cancel may have arrived") from None
        status = response.status_code
        detail = _short(response.content)
        if status in (200, 204):
            return CancelAnswer("accepted", status, detail)
        if status == 422:
            return CancelAnswer("not_cancelable", status, detail)
        if status == 404:
            return CancelAnswer("not_found", status, detail)
        if status in REJECT_STATUSES:
            raise BrokerUnavailable("auth_failed", f"DELETE {path}: {detail}", status)
        raise BrokerUnavailable("http_error", f"DELETE {path}: HTTP {status}: {detail}", status)

