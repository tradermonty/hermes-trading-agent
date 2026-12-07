"""Thin read-only wrapper around the official ``alpaca-py`` TradingClient.

``AlpacaObserver`` exposes only the read operations in
``OBSERVE_OPERATIONS``. The SDK client is private: its ``requests`` session is
replaced by ``ReadOnlySession`` so even a call through the private client
cannot send anything but an allowlisted GET. The SDK's own 429 retry is
switched off; retries happen here, for reads only, with an injectable sleep.

Personal Trading API only. Account Activities have no method on the SDK's
TradingClient, so they use the SDK's generic GET (still through the guard).
This is not the Broker API.
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import requests

from ...broker_config import BrokerSettings
from .transport import MutationRefused, ReadOnlySession, RecordedResponse

OBSERVE_OPERATIONS = ("account", "positions", "orders", "activities", "calendar", "clock")

KEY_ID_NAMES = ("APCA_API_KEY_ID", "ALPACA_API_KEY")
SECRET_NAMES = ("APCA_API_SECRET_KEY", "ALPACA_SECRET_KEY")
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")

RETRYABLE_STATUS = {429: "rate_limited", 500: "server_error", 502: "server_error", 503: "server_error", 504: "server_error"}
AUTH_STATUS = (401, 403)
MAX_RETRY_WAIT = 60.0


class AdapterUnavailable(RuntimeError):
    """The adapter cannot run here (alpaca-py missing or incompatible)."""


class CredentialsError(ValueError):
    """The credentials file is unusable. Messages never contain values."""


@dataclass(frozen=True)
class AlpacaCredentials:
    key_id: str = field(repr=False)
    secret_key: str = field(repr=False)

    def __repr__(self) -> str:
        return "AlpacaCredentials(<hidden>)"


def load_credentials(path: Path) -> AlpacaCredentials:
    """Read a key pair from a dotenv file owned by the broker adapter's user.

    Accepts ``APCA_API_KEY_ID`` / ``APCA_API_SECRET_KEY`` or
    ``ALPACA_API_KEY`` / ``ALPACA_SECRET_KEY``. Raises ``PermissionError`` /
    ``FileNotFoundError`` unchanged so callers can report "not readable by
    this user" (the research side) separately from a broken file.
    """
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _ENV_LINE.match(line)
        if not match or line.lstrip().startswith("#"):
            continue
        name, value = match.group(1), match.group(2)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        elif " #" in value or "\t#" in value:
            value = re.split(r"\s#", value, maxsplit=1)[0].rstrip()  # unquoted inline comment
        if name in KEY_ID_NAMES + SECRET_NAMES and value:
            if name in values and values[name] != value:
                raise CredentialsError(f"{path}: {name} is assigned twice with different values")
            values[name] = value
    key_ids = {values[n] for n in KEY_ID_NAMES if n in values}
    secrets_ = {values[n] for n in SECRET_NAMES if n in values}
    if len(key_ids) > 1 or len(secrets_) > 1:
        raise CredentialsError(f"{path}: the APCA_* and ALPACA_* names hold different keys; keep one pair")
    if not key_ids or not secrets_:
        raise CredentialsError(f"{path}: needs a key id ({' or '.join(KEY_ID_NAMES)}) and a secret ({' or '.join(SECRET_NAMES)})")
    return AlpacaCredentials(key_id=key_ids.pop(), secret_key=secrets_.pop())


@dataclass
class Page:
    """One successful GET: raw bytes plus the body parsed with Decimal numbers."""

    path: str
    query: str
    status: int
    body: bytes
    data: object
    headers: dict[str, str]
    received_at: datetime
    attempts: int


class FetchError(Exception):
    def __init__(self, kind: str, detail: str, *, status: int | None = None, attempts: int = 1):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.status = status
        self.attempts = attempts

    def to_dict(self) -> dict:
        return {"kind": self.kind, "http_status": self.status, "detail": self.detail, "attempts": self.attempts}


def _import_trading_client():
    from alpaca.common.exceptions import APIError
    from alpaca.trading.client import TradingClient

    return TradingClient, APIError


def alpaca_py_version() -> str | None:
    try:
        from importlib.metadata import PackageNotFoundError, version

        return version("alpaca-py")
    except (ImportError, PackageNotFoundError):
        return None


def _short(body: bytes, limit: int = 200) -> str:
    text = body.decode("utf-8", errors="replace").strip().replace("\n", " ")
    return text[:limit]


def _retry_wait(retry_after: str | None, attempt: int) -> float:
    if retry_after:
        try:
            return min(max(float(retry_after), 0.0), MAX_RETRY_WAIT)
        except ValueError:
            pass
    return min(float(2 ** (attempt - 1)), 30.0)


class _GuardedReader:
    """Retries and response parsing shared by the read-only clients.

    Subclasses set ``_client`` (an SDK client whose session records into
    ``_recorded``), ``_api_error``, ``_sleep`` and ``_max_attempts``.
    """

    _client: object
    _api_error: type[Exception]
    _recorded: list[RecordedResponse]
    _sleep: Callable[[float], None]
    _max_attempts: int

    def _forbidden_kind(self, status: int, body: bytes) -> str:  # noqa: ARG002 - overridden
        return "auth_failed"

    def _sdk_client_for_tests(self):
        """The private SDK client, for tests that prove the transport guard."""
        return self._client

    def _fetch(self, call: Callable[[], object]) -> Page:
        for attempt in range(1, self._max_attempts + 1):
            self._recorded.clear()
            retry_after = None
            try:
                call()
            except MutationRefused:
                raise
            except self._api_error:
                rec = self._recorded[-1] if self._recorded else None
                status = rec.status if rec else None
                detail = _short(rec.body) if rec else "API error without a response"
                if status in AUTH_STATUS:
                    kind = self._forbidden_kind(status, rec.body if rec else b"")
                    raise FetchError(kind, detail, status=status, attempts=attempt) from None
                kind = RETRYABLE_STATUS.get(status)
                if kind is None:
                    raise FetchError("http_error", detail, status=status, attempts=attempt) from None
                retry_after = rec.headers.get("Retry-After") if rec else None
                error = FetchError(kind, detail, status=status, attempts=attempt)
            except requests.RequestException as exc:
                rec = self._recorded[-1] if self._recorded else None
                if rec is not None and 200 <= rec.status < 300:
                    raise FetchError("invalid_response", "response body is not JSON", status=rec.status, attempts=attempt) from None
                error = FetchError("network", exc.__class__.__name__, attempts=attempt)
            else:
                return self._page(attempt)
            if attempt == self._max_attempts:
                raise error
            self._sleep(_retry_wait(retry_after, attempt))
        raise AssertionError("unreachable")

    def _page(self, attempt: int) -> Page:
        if not self._recorded:
            raise FetchError("invalid_response", "no response was recorded", attempts=attempt)
        rec = self._recorded[-1]
        try:
            data = json.loads(rec.body, parse_float=Decimal) if rec.body.strip() else None
        except ValueError:
            raise FetchError("invalid_response", "response body is not JSON", status=rec.status, attempts=attempt) from None
        return Page(
            path=rec.path, query=rec.query, status=rec.status, body=rec.body, data=data,
            headers=rec.headers, received_at=rec.received_at, attempts=attempt,
        )


class AlpacaObserver(_GuardedReader):
    """Read-only Alpaca Trading API access. Public methods are the allowlist."""

    def __init__(
        self,
        settings: BrokerSettings,
        credentials: AlpacaCredentials,
        *,
        transport: requests.adapters.BaseAdapter | None = None,
        sleep: Callable[[float], None] = time.sleep,
        max_attempts: int = 4,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        if settings.provider != "alpaca":
            raise ValueError(f"provider {settings.provider!r} is not alpaca")
        if settings.access != "read" or settings.execution_enabled:
            raise ValueError("the observe adapter runs with broker.access=read and execution disabled only")
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        try:
            trading_client_cls, api_error = _import_trading_client()
        except ImportError as exc:
            raise AdapterUnavailable(
                "alpaca-py is not installed; install hermes-trading-runtime[alpaca]"
            ) from exc
        self._api_error = api_error
        self._recorded: list[RecordedResponse] = []
        self._sleep = sleep
        self._max_attempts = max_attempts
        client = trading_client_cls(
            api_key=credentials.key_id,
            secret_key=credentials.secret_key,
            paper=settings.environment == "paper",
            raw_data=True,
            url_override=settings.endpoint,
        )
        for attr in ("_session", "_retry", "_retry_codes", "_base_url"):
            if not hasattr(client, attr):
                raise AdapterUnavailable(f"alpaca-py {alpaca_py_version()} is not supported (no TradingClient.{attr})")
        host = urlsplit(settings.endpoint).hostname or ""
        client._session = ReadOnlySession(host, self._recorded.append, transport, now)
        client._retry = 0  # retries happen in _fetch, for reads only
        client._retry_codes = []
        self._client = client

    # -- read allowlist ---------------------------------------------------

    def account(self) -> Page:
        return self._fetch(lambda: self._client.get_account())

    def positions(self) -> Page:
        return self._fetch(lambda: self._client.get_all_positions())

    def orders(self, *, after: datetime | None, limit: int, status: str = "all") -> Page:
        from alpaca.common.enums import Sort
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        query_status = {"all": QueryOrderStatus.ALL, "open": QueryOrderStatus.OPEN}[status]
        request = GetOrdersRequest(status=query_status, limit=limit, direction=Sort.ASC, after=after, nested=True)
        return self._fetch(lambda: self._client.get_orders(request))

    def order(self, order_id: str) -> Page:
        """One order by its id, legs nested. Read only; the guard refuses anything but GET."""
        from alpaca.trading.requests import GetOrderByIdRequest

        return self._fetch(lambda: self._client.get_order_by_id(order_id, GetOrderByIdRequest(nested=True)))

    def activities(self, *, page_size: int, page_token: str | None = None, after: date | None = None) -> Page:
        params: dict[str, object] = {"direction": "asc", "page_size": page_size}
        if page_token is not None:
            params["page_token"] = page_token
        elif after is not None:
            params["after"] = after.isoformat()
        return self._fetch(lambda: self._client.get("/account/activities", params))

    def calendar(self, *, start: date, end: date) -> Page:
        from alpaca.trading.requests import GetCalendarRequest

        return self._fetch(lambda: self._client.get_calendar(GetCalendarRequest(start=start, end=end)))

    def clock(self) -> Page:
        return self._fetch(lambda: self._client.get_clock())

