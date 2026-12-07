"""Read-only HTTP transport for the Alpaca Trading API.

The SDK client's ``requests`` session is replaced by ``ReadOnlySession``.
It lets a request through only when it is a GET over HTTPS to the configured
trading host and to one of the allowlisted paths. Everything else (orders,
cancels, liquidation, account configuration, watchlists, any other path or
host) raises ``MutationRefused`` before a byte leaves the process. The check
runs twice: in ``Session.request`` and again in the mounted transport
adapter's ``send``, so a prepared request sent with ``Session.send`` is
checked too. The session refuses to mount another adapter.

Every response that passes is handed to a recorder with its raw body bytes,
so captures keep exactly what Alpaca returned.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

import requests
from requests.adapters import BaseAdapter, HTTPAdapter

# Personal Trading API paths this adapter may read (HERMES-04a scope).
ALLOWED_GET_PATHS = frozenset(
    {
        "/v2/account",
        "/v2/positions",
        "/v2/orders",
        "/v2/account/activities",
        "/v2/calendar",
        "/v2/clock",
    }
)
# One order read by its id (GET only, a lower-case or upper-case UUID, no
# further path segment). Cancel and replace use the same path with DELETE /
# PATCH, which the GET-only rule above refuses first.
ORDER_BY_ID_PATH = re.compile(r"^/v2/orders/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# (connect, read) seconds for every request.
DEFAULT_TIMEOUT = (10, 30)
# Response headers kept with a capture (no auth material is ever in them).
KEPT_HEADERS = ("Date", "X-Request-ID", "X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset", "Retry-After")


class MutationRefused(RuntimeError):
    """A request outside the read allowlist was attempted and not sent."""


# Called with (path, query as a dict of first values); raises MutationRefused
# to stop the request. The market data client uses it to insist on the feed.
QueryCheck = Callable[[str, dict], None]


@dataclass
class RecordedResponse:
    status: int
    body: bytes
    headers: dict[str, str]
    path: str
    query: str
    received_at: datetime


def check_request(method: str | None, url: str | None, host: str,
                  allowed_paths: frozenset[str] = ALLOWED_GET_PATHS,
                  query_check: QueryCheck | None = None) -> None:
    method = (method or "").upper()
    if method != "GET":
        raise MutationRefused(f"{method or '?'} refused: the Alpaca adapter is read-only (GET only)")
    parts = urlsplit(url or "")
    if parts.scheme != "https" or parts.hostname != host or parts.port not in (None, 443):
        raise MutationRefused(f"GET {parts.scheme}://{parts.netloc} refused: only https://{host} is allowed")
    if parts.username or parts.password:
        raise MutationRefused("credentials in the URL are refused")
    # A read of one order by id is allowed only where the order list is
    # (the trading allowlist), never on the market data host's paths.
    order_by_id = "/v2/orders" in allowed_paths and ORDER_BY_ID_PATH.fullmatch(parts.path)
    if parts.path not in allowed_paths and not order_by_id:
        raise MutationRefused(f"GET {parts.path} refused: not in the read allowlist")
    if query_check is not None:
        parsed = parse_qs(parts.query, keep_blank_values=True)
        repeated = sorted(k for k, v in parsed.items() if len(v) > 1)
        if repeated:
            # A repeated key could carry a second feed or adjustment past the check.
            raise MutationRefused(f"GET {parts.path} refused: repeated query key(s) {', '.join(repeated)}")
        query_check(parts.path, {k: v[0] for k, v in parsed.items()})


class _GuardedAdapter(BaseAdapter):
    def __init__(self, inner: BaseAdapter, host: str, recorder: Callable[[RecordedResponse], None],
                 clock: Callable[[], datetime], allowed_paths: frozenset[str], query_check: QueryCheck | None):
        super().__init__()
        self._allowed = allowed_paths
        self._query_check = query_check
        self._clock = clock
        self._inner = inner
        self._host = host
        self._recorder = recorder

    def send(self, request, **kwargs):  # noqa: ANN001 - requests adapter signature
        check_request(request.method, request.url, self._host, self._allowed, self._query_check)
        response = self._inner.send(request, **kwargs)
        body = response.content  # read once; requests caches it for the caller
        parts = urlsplit(request.url)
        self._recorder(
            RecordedResponse(
                status=response.status_code,
                body=body or b"",
                headers={k: response.headers[k] for k in KEPT_HEADERS if k in response.headers},
                path=parts.path,
                query=parts.query,
                received_at=self._clock(),
            )
        )
        return response

    def close(self) -> None:
        self._inner.close()


class ReadOnlySession(requests.Session):
    """A ``requests`` session that can only perform allowlisted GETs."""

    def __init__(
        self,
        host: str,
        recorder: Callable[[RecordedResponse], None],
        inner: BaseAdapter | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        *,
        allowed_paths: frozenset[str] = ALLOWED_GET_PATHS,
        query_check: QueryCheck | None = None,
    ):
        super().__init__()
        self._host = host
        self._allowed = allowed_paths
        self._query_check = query_check
        self.adapters.clear()
        guarded = _GuardedAdapter(inner or HTTPAdapter(), host, recorder, clock, allowed_paths, query_check)
        super().mount("https://", guarded)
        super().mount("http://", guarded)  # so plain http reaches the guard and is refused
        self._sealed = True

    def mount(self, prefix, adapter):  # noqa: ANN001 - requests signature
        if getattr(self, "_sealed", False):
            raise MutationRefused("the read-only session does not accept another transport adapter")
        super().mount(prefix, adapter)

    def request(self, method, url, *args, **kwargs):  # noqa: ANN001 - requests signature
        # The query check runs in send(), once requests has built the final URL.
        check_request(method, url, self._host, self._allowed)
        # The SDK passes no timeout; a stalled connection must end as a
        # network error (and be retried), not hang a scheduled run.
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = DEFAULT_TIMEOUT
        return super().request(method, url, *args, **kwargs)

    def send(self, request, **kwargs):  # noqa: ANN001 - requests signature
        check_request(request.method, request.url, self._host, self._allowed, self._query_check)
        return super().send(request, **kwargs)
