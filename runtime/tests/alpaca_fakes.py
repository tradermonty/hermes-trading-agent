"""Fake Alpaca Trading API transport for the adapter tests.

``FakeAlpaca`` is a ``requests`` transport adapter. The adapter under test
mounts it beneath its own read-only guard, so every request that passes the
guard is recorded here. No test talks to a real Alpaca endpoint.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

import requests
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict

from hermes_trading_runtime.adapters.alpaca import AlpacaCredentials

CREDS = AlpacaCredentials(key_id="TESTKEYID0000000", secret_key="test-only-not-a-secret")
ACCOUNT_ID = "11111111-2222-3333-4444-555555555555"
OTHER_ACCOUNT_ID = "99999999-8888-7777-6666-555555555555"


def account(account_id: str = ACCOUNT_ID, number: str = "PA3ABCDEF123") -> dict:
    return {
        "id": account_id,
        "account_number": number,
        "status": "ACTIVE",
        "currency": "USD",
        "cash": "1000.25",
        "equity": "1500.75",
        "trading_blocked": False,
    }


POSITIONS = [
    {"symbol": "FICTA", "asset_class": "us_equity", "side": "long", "qty": "10", "currency": "USD",
     "avg_entry_price": "12.5", "market_value": "130.0"},
    {"symbol": "FICTB", "asset_class": "us_equity", "side": "long", "qty": "0.125", "currency": "USD",
     "avg_entry_price": "200", "market_value": "25.5"},
]

ORDER_PARTIAL_EXTERNAL = {
    "id": "aaaaaaaa-0000-0000-0000-000000000001",
    "client_order_id": "placed-in-alpaca-web-ui",
    "symbol": "FICTA",
    "side": "buy",
    "qty": "10",
    "filled_qty": "4",
    "status": "partially_filled",
    "submitted_at": "2026-12-01T15:00:00.000000Z",
    "legs": None,
}
ORDER_FILLED = {
    "id": "aaaaaaaa-0000-0000-0000-000000000002",
    "client_order_id": "c2",
    "symbol": "FICTB",
    "side": "buy",
    "qty": "0.125",
    "filled_qty": "0.125",
    "status": "filled",
    "submitted_at": "2026-12-02T15:00:00.000000Z",
    "legs": None,
}

ACTIVITIES = [
    {"id": "20261201000000000::a1", "activity_type": "FILL", "symbol": "FICTA", "qty": "4",
     "cum_qty": "4", "leaves_qty": "6", "side": "buy", "price": "12.5",
     "transaction_time": "2026-12-01T15:00:01Z", "order_id": ORDER_PARTIAL_EXTERNAL["id"]},
    {"id": "20261202000000000::a2", "activity_type": "DIV", "symbol": "FICTB", "net_amount": "0.10",
     "date": "2026-12-02"},
]

CALENDAR = [
    {"date": "2026-12-04", "open": "09:30", "close": "16:00"},
    {"date": "2026-12-07", "open": "09:30", "close": "16:00"},
]
CLOCK = {"timestamp": "2026-12-06T11:00:00-05:00", "is_open": False,
         "next_open": "2026-12-07T09:30:00-05:00", "next_close": "2026-12-07T16:00:00-05:00"}


# Market data (HERMES-04b). Times are fictional; FICTA/FICTB are not real symbols.
BARS = {
    "FICTA": [
        {"t": "2026-12-01T05:00:00Z", "o": 12.30, "h": 12.9, "l": 12.1, "c": 12.5, "v": 1000, "n": 40, "vw": 12.44},
        {"t": "2026-12-02T05:00:00Z", "o": 12.5, "h": 13.1, "l": 12.4, "c": 13.0, "v": 1500, "n": 55, "vw": 12.8},
    ],
    "FICTB": [
        {"t": "2026-12-01T05:00:00Z", "o": 200, "h": 205, "l": 199, "c": 204, "v": 300, "n": 12, "vw": 202.5},
    ],
}
LATEST_QUOTES = {
    "FICTA": {"t": "2026-12-06T15:59:58Z", "bp": 12.98, "bs": 3, "ap": 13.02, "as": 2, "bx": "V", "ax": "V",
              "c": ["R"], "z": "A"},
}
LATEST_BARS = {
    "FICTA": {"t": "2026-12-06T15:59:00Z", "o": 13.0, "h": 13.05, "l": 12.97, "c": 13.01, "v": 120, "n": 4,
              "vw": 13.0},
}


def bars_route(bars: dict | None = None, page_size: int | None = None):
    """A /v2/stocks/bars handler that pages like Alpaca (next_page_token)."""
    bars = BARS if bars is None else bars
    flat = [(sym, row) for sym in sorted(bars) for row in bars[sym]]

    def handler(query: dict) -> dict:
        wanted = set(query.get("symbols", "").split(","))
        rows = [(s, r) for s, r in flat if s in wanted]
        size = page_size or int(query.get("limit", "10000"))
        start = int(query.get("page_token") or 0)
        chunk = rows[start:start + size]
        out: dict = {}
        for sym, row in chunk:
            out.setdefault(sym, []).append(row)
        token = str(start + size) if start + size < len(rows) else None
        return {"bars": out, "next_page_token": token}

    return handler


def market_data_routes() -> dict:
    return {
        "/v2/stocks/bars": bars_route(),
        "/v2/stocks/quotes/latest": lambda q: {"quotes": {s: LATEST_QUOTES[s] for s in q["symbols"].split(",")
                                                          if s in LATEST_QUOTES}},
        "/v2/stocks/bars/latest": lambda q: {"bars": {s: LATEST_BARS[s] for s in q["symbols"].split(",")
                                                      if s in LATEST_BARS}},
    }


SIP_NOT_ENTITLED = (403, {"message": "subscription does not permit querying recent SIP data"})


Handler = Callable[[dict], object]


def _response(request: requests.PreparedRequest, status: int, body: object, headers: dict | None) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    resp._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    resp.headers = CaseInsensitiveDict({"Content-Type": "application/json", **(headers or {})})
    resp.url = request.url
    resp.request = request
    resp.reason = {200: "OK", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
                   429: "Too Many Requests", 500: "Internal Server Error", 503: "Service Unavailable"}.get(status, "")
    resp.encoding = "utf-8"
    return resp


class FakeAlpaca(BaseAdapter):
    """Routes by path. A route is a value, a list (consumed in order) or a callable.

    A route result is ``body`` (status 200), ``(status, body)``,
    ``(status, body, headers)`` or an exception instance to raise.
    """

    def __init__(self, routes: dict[str, object] | None = None):
        super().__init__()
        self.routes: dict[str, object] = {
            "/v2/account": account(),
            "/v2/positions": POSITIONS,
            "/v2/orders": [ORDER_PARTIAL_EXTERNAL, ORDER_FILLED],
            "/v2/account/activities": ACTIVITIES,
            "/v2/calendar": CALENDAR,
            "/v2/clock": CLOCK,
            **market_data_routes(),
        }
        self._queues: dict[str, list] = {}
        for path, route in (routes or {}).items():
            self.set(path, route)
        self.requests: list[tuple[str, str, dict]] = []

    def set(self, path: str, route: object) -> None:
        self.routes[path] = route

    def queue(self, path: str, *results: object) -> None:
        """Serve these results first, in order, then fall back to the route."""
        self._queues.setdefault(path, []).extend(results)

    def send(self, request, **kwargs):  # noqa: ANN001 - requests adapter signature
        parts = urlsplit(request.url)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        self.requests.append((request.method, parts.path, query))
        if self._queues.get(parts.path):
            result = self._queues[parts.path].pop(0)
        elif parts.path in self.routes:
            route = self.routes[parts.path]
            result = route(query) if callable(route) else route
        else:
            result = (404, {"code": 40410000, "message": "not found"})
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, tuple):
            status, body, *rest = result
            return _response(request, status, body, rest[0] if rest else None)
        if parts.path == "/v2/orders" and query.get("status") == "open" and isinstance(result, list):
            # Like Alpaca: status=open returns only orders that can still fill.
            final = {"filled", "canceled", "expired", "rejected", "replaced"}
            result = [o for o in result if not (isinstance(o, dict) and o.get("status") in final)]
        return _response(request, 200, result, None)

    def close(self) -> None:
        pass

    @property
    def methods(self) -> set[str]:
        return {m for m, _, _ in self.requests}

    def paths(self) -> list[str]:
        return [p for _, p, _ in self.requests]
