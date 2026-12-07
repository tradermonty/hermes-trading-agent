"""Read-only Alpaca market data: bars (history), latest quote, latest bar (HERMES-04b).

Market data comes from ``https://data.alpaca.markets`` through the official
``alpaca-py`` StockHistoricalDataClient, with its HTTP session replaced by the
same GET-only guard as the trading client. The guard also insists that every
request names the configured feed (Alpaca picks one itself when ``feed`` is
missing) and that bars name their adjustment, so neither is ever chosen
behind the user's back. A feed the key is not entitled to is reported as
``not_entitled``; nothing falls back to another feed.

Current (latest quote / latest bar) and history (bars) results share one
shape, ``MarketDataResult``: the raw pages and a manifest recording provider,
endpoint, feed, adjustment, timeframe, provider timestamps, when each page
arrived, the feed's declared delay and the observed age of latest values.
Values Alpaca did not send stay missing; prices stay exact decimal strings.

Only ``verified_ohlcv`` turns results into one OHLCV series, and it accepts
only complete bars captures of one feed, adjustment and timeframe. Account
valuation prices (a position's ``current_price`` / ``market_value``) are not
market data and are refused.

Layout under the state dir (dirs 0700, files 0600)::

    raw/alpaca/market-data/<capture_id>/manifest.json
    raw/alpaca/market-data/<capture_id>/<operation>-<nnn>.json
    raw/alpaca/market-data/entitlement.json   # last `market-data check`
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import requests

from ... import __version__
from ...market_data_settings import ADJUSTMENTS, FEED_PROFILES, FEEDS, MarketDataSettings
from .capture import _iso, _private_dir, _write_new, _write_replace
from .client import (
    AdapterUnavailable,
    AlpacaCredentials,
    FetchError,
    Page,
    _GuardedReader,
    alpaca_py_version,
)
from .transport import MutationRefused, ReadOnlySession

MARKET_DATA_ENDPOINT = "https://data.alpaca.markets"
MARKET_DATA_PATHS = frozenset({"/v2/stocks/bars", "/v2/stocks/bars/latest", "/v2/stocks/quotes/latest"})
MARKET_DATA_OPERATIONS = ("bars", "latest_bar", "latest_quote")
ADAPTER_NAME = "hermes-trading-runtime.alpaca.market_data"
MANIFEST_SCHEMA_VERSION = 1
MAX_BARS_LIMIT = 10000

_SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
_TIMEFRAME = re.compile(
    r"^(?:(?:[1-9]|[1-5][0-9])Min|(?:[1-9]|1[0-9]|2[0-3])Hour|1Day|1Week|(?:1|2|3|4|6|12)Month)$"
)
_TS = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$")
BAR_FIELDS = ("t", "o", "h", "l", "c", "v", "n", "vw")
QUOTE_FIELDS = ("t", "bp", "bs", "bx", "ap", "as", "ax", "c", "z")
# Words Alpaca uses when a key lacks the data subscription for a feed.
_ENTITLEMENT_WORDS = ("subscription", "permit")


class MarketDataMismatch(ValueError):
    """Results that cannot form one series (different feed, adjustment, timeframe or values)."""


class NotVerifiedOhlcv(ValueError):
    """The input is not a complete market data bars capture."""


@dataclass(frozen=True)
class MarketDataRequest:
    operation: str  # bars | latest_bar | latest_quote
    symbols: tuple[str, ...]
    timeframe: str | None = None
    start: datetime | None = None
    end: datetime | None = None
    adjustment: str | None = None  # bars only; overrides market_data.adjustment
    limit: int = MAX_BARS_LIMIT
    max_pages: int = 200

    def __post_init__(self) -> None:
        if self.operation not in MARKET_DATA_OPERATIONS:
            raise ValueError(f"operation {self.operation!r} is not one of {', '.join(MARKET_DATA_OPERATIONS)}")
        if not self.symbols:
            raise ValueError("at least one symbol is required")
        bad = [s for s in self.symbols if not isinstance(s, str) or not _SYMBOL.match(s)]
        if bad:
            raise ValueError(f"invalid symbol(s): {', '.join(map(repr, bad))} (uppercase tickers)")
        if len(set(self.symbols)) != len(self.symbols):
            raise ValueError("a symbol is listed twice")
        if self.operation == "bars":
            if self.timeframe is None or not _TIMEFRAME.match(self.timeframe):
                raise ValueError(f"timeframe {self.timeframe!r} is not an Alpaca bar timeframe (e.g. 5Min, 1Hour, 1Day)")
            if self.start is None:
                raise ValueError("bars need a start time")
            for name in ("start", "end"):
                value = getattr(self, name)
                if value is not None and value.tzinfo is None:
                    raise ValueError(f"{name} must be timezone-aware")
            if self.end is not None and self.end <= self.start:
                raise ValueError("end must be after start")
            if self.adjustment is not None and self.adjustment not in ADJUSTMENTS:
                raise ValueError(f"adjustment {self.adjustment!r} is not one of {', '.join(ADJUSTMENTS)}")
            if not 1 <= self.limit <= MAX_BARS_LIMIT:
                raise ValueError(f"limit must be 1..{MAX_BARS_LIMIT}")
            if self.max_pages < 1:
                raise ValueError("max_pages must be >= 1")
        elif any(v is not None for v in (self.timeframe, self.start, self.end, self.adjustment)):
            raise ValueError(f"{self.operation} takes symbols only (no timeframe, start, end or adjustment)")


@dataclass
class MarketDataResult:
    status: str  # complete | partial | failed | not_configured | not_entitled
    detail: str
    capture_dir: Path | None = None
    manifest: dict = field(default_factory=dict)
    records: dict[str, list[dict]] = field(default_factory=dict)


def _import_data_client():
    from alpaca.common.exceptions import APIError
    from alpaca.data.historical.stock import StockHistoricalDataClient

    return StockHistoricalDataClient, APIError


def _feed_query_check(feed: str) -> Callable[[str, dict], None]:
    def check(path: str, query: dict) -> None:
        sent = query.get("feed")
        if sent is None:
            raise MutationRefused(f"GET {path} refused: no feed given (Alpaca would choose one); configured feed is {feed}")
        if sent != feed:
            raise MutationRefused(f"GET {path} refused: feed {sent!r} is not the configured feed {feed!r}")
        if path == "/v2/stocks/bars" and query.get("adjustment") not in ADJUSTMENTS:
            raise MutationRefused(f"GET {path} refused: bars need an explicit adjustment ({', '.join(ADJUSTMENTS)})")

    return check


class AlpacaMarketData(_GuardedReader):
    """Read-only stock market data with one explicit feed. Public methods are the allowlist."""

    def __init__(
        self,
        settings: MarketDataSettings,
        credentials: AlpacaCredentials,
        *,
        transport: requests.adapters.BaseAdapter | None = None,
        sleep: Callable[[float], None] = time.sleep,
        max_attempts: int = 4,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        if settings.provider != "alpaca":
            raise ValueError(f"market data provider {settings.provider!r} is not alpaca")
        if settings.feed not in FEEDS:
            raise ValueError(f"feed {settings.feed!r} is not one of {', '.join(FEEDS)}")
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        try:
            client_cls, api_error = _import_data_client()
        except ImportError as exc:
            raise AdapterUnavailable("alpaca-py is not installed; install hermes-trading-runtime[alpaca]") from exc
        self.feed = settings.feed
        self._api_error = api_error
        self._recorded = []
        self._sleep = sleep
        self._max_attempts = max_attempts
        client = client_cls(api_key=credentials.key_id, secret_key=credentials.secret_key, raw_data=True,
                            url_override=MARKET_DATA_ENDPOINT)
        for attr in ("_session", "_retry", "_retry_codes", "_base_url"):
            if not hasattr(client, attr):
                raise AdapterUnavailable(
                    f"alpaca-py {alpaca_py_version()} is not supported (no StockHistoricalDataClient.{attr})"
                )
        client._session = ReadOnlySession(
            urlsplit(MARKET_DATA_ENDPOINT).hostname, self._recorded.append, transport, now,
            allowed_paths=MARKET_DATA_PATHS, query_check=_feed_query_check(settings.feed),
        )
        client._retry = 0
        client._retry_codes = []
        self._client = client

    def _forbidden_kind(self, status: int, body: bytes) -> str:
        text = body.decode("utf-8", errors="replace").lower()
        if status == 403 and any(word in text for word in _ENTITLEMENT_WORDS):
            return "not_entitled"
        return "auth_failed"

    # -- read allowlist ---------------------------------------------------

    def bars(self, *, symbols: Sequence[str], timeframe: str, start: datetime, end: datetime | None,
             adjustment: str, limit: int, page_token: str | None = None) -> Page:
        params: dict[str, object] = {
            "symbols": ",".join(symbols), "timeframe": timeframe, "start": _iso(start),
            "adjustment": adjustment, "feed": self.feed, "limit": limit, "sort": "asc",
        }
        if end is not None:
            params["end"] = _iso(end)
        if page_token is not None:
            params["page_token"] = page_token
        return self._fetch(lambda: self._client.get("/stocks/bars", params))

    def latest_bars(self, *, symbols: Sequence[str]) -> Page:
        return self._fetch(lambda: self._client.get("/stocks/bars/latest",
                                                    {"symbols": ",".join(symbols), "feed": self.feed}))

    def latest_quotes(self, *, symbols: Sequence[str]) -> Page:
        return self._fetch(lambda: self._client.get("/stocks/quotes/latest",
                                                    {"symbols": ",".join(symbols), "feed": self.feed}))


# -- results ---------------------------------------------------------------


def _plain(value: object) -> object:
    """Decimal -> exact string; containers recursively; everything else unchanged."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return value


def _row(raw: object, fields: tuple[str, ...]) -> dict:
    if not isinstance(raw, dict):
        raise FetchError("invalid_response", f"expected an object per record, got {type(raw).__name__}")
    row = {name: _plain(raw.get(name)) for name in fields}
    extra = {k: _plain(v) for k, v in raw.items() if k not in fields}
    if extra:
        row["extra"] = extra
    return row


def parse_timestamp(value: object) -> datetime | None:
    """An Alpaca RFC 3339 timestamp (fractions up to nanoseconds), or None."""
    match = _TS.match(value) if isinstance(value, str) else None
    if match is None:
        return None
    head, fraction, zone = match.groups()
    text = f"{head}.{(fraction or '')[:6].ljust(6, '0')}{'+00:00' if zone == 'Z' else zone}"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _container(page: Page, key: str) -> dict:
    data = page.data
    if not isinstance(data, dict) or not isinstance(data.get(key), dict):
        raise FetchError("invalid_response", f"expected an object with {key!r} from {page.path}", status=page.status)
    return data[key]


class _MdCapture:
    def __init__(self, settings: MarketDataSettings, request: MarketDataRequest, adjustment: str | None,
                 state_dir: Path, now: Callable[[], datetime], broker_environment: str | None):
        self.now = now
        root = state_dir / "raw" / "alpaca" / "market-data"
        _private_dir(state_dir / "raw" / "alpaca")
        _private_dir(root)
        started = now()
        self.capture_id = f"{started.astimezone(timezone.utc):%Y%m%dT%H%M%S%fZ}-{secrets.token_hex(3)}"
        self.dir = root / self.capture_id
        self.dir.mkdir(mode=0o700)
        self.dir.chmod(0o700)
        self.manifest: dict = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "kind": "market_data",
            "capture_id": self.capture_id,
            "provider": settings.provider,
            "endpoint": MARKET_DATA_ENDPOINT,
            "operation": request.operation,
            "symbols": list(request.symbols),
            "feed": settings.feed,
            "feed_source": "request",  # Alpaca does not echo the feed; this is what was asked for
            "feed_profile": dict(FEED_PROFILES[settings.feed]),
            "adjustment": adjustment,
            "adjustment_applies": request.operation == "bars",
            "timeframe": request.timeframe,
            "start": _iso(request.start) if request.start else None,
            "end": _iso(request.end) if request.end else None,
            "price_basis": "market_data",
            "credentials_environment": broker_environment,
            "adapter": {"name": ADAPTER_NAME, "version": __version__, "alpaca_py": alpaca_py_version()},
            "started_at": _iso(started),
            "finished_at": None,
            "atomic_snapshot": False,
            "status": None,
            "complete": False,
            "pagination_complete": False,
            "pages": 0,
            "attempts": 0,
            "error": None,
            "files": [],
            "per_symbol": {},
            "missing_symbols": [],
            "delay": {"declared_seconds": FEED_PROFILES[settings.feed]["declared_delay_seconds"],
                      "stale_after_seconds": settings.stale_after_seconds,
                      "observed_age_seconds": {}, "freshness": {}},
        }

    def save(self, page: Page) -> None:
        self.manifest["pages"] += 1
        self.manifest["attempts"] += page.attempts
        name = f"{self.manifest['operation']}-{self.manifest['pages']:03d}.json"
        _write_new(self.dir / name, page.body)
        self.manifest["files"].append({
            "path": name, "page": self.manifest["pages"], "sha256": hashlib.sha256(page.body).hexdigest(),
            "bytes": len(page.body), "http_status": page.status, "received_at": _iso(page.received_at),
            "request_path": page.path, "request_query": page.query,
        })

    def finish(self, status: str) -> None:
        self.manifest["status"] = status
        self.manifest["complete"] = status == "complete"
        self.manifest["finished_at"] = _iso(self.now())
        body = json.dumps(self.manifest, indent=2, sort_keys=True, default=str) + "\n"
        _write_new(self.dir / "manifest.json", body.encode())


def _summarise(manifest: dict, records: dict[str, list[dict]], received: dict[str, datetime],
               stale_after: int) -> None:
    manifest["missing_symbols"] = [s for s in manifest["symbols"] if s not in records]
    for sym, rows in records.items():
        manifest["per_symbol"][sym] = {"records": len(rows), "first_t": rows[0]["t"] if rows else None,
                                       "last_t": rows[-1]["t"] if rows else None}
    if manifest["operation"] == "bars":
        return
    delay = manifest["delay"]
    for sym, rows in records.items():
        when = parse_timestamp(rows[-1]["t"]) if rows else None
        if when is None:
            delay["observed_age_seconds"][sym] = None
            delay["freshness"][sym] = "unknown"
            continue
        age = (received[sym] - when).total_seconds()
        delay["observed_age_seconds"][sym] = round(age, 3)
        if delay["declared_seconds"]:
            delay["freshness"][sym] = "delayed"
        elif age > stale_after:
            delay["freshness"][sym] = "stale"
        else:
            delay["freshness"][sym] = "current"


def _collect(cap: _MdCapture, client: AlpacaMarketData, request: MarketDataRequest, adjustment: str | None,
             records: dict[str, list[dict]], received: dict[str, datetime]) -> None:
    if request.operation != "bars":
        call = client.latest_quotes if request.operation == "latest_quote" else client.latest_bars
        key, fields = ("quotes", QUOTE_FIELDS) if request.operation == "latest_quote" else ("bars", BAR_FIELDS)
        page = call(symbols=request.symbols)
        cap.save(page)
        for sym, raw in _container(page, key).items():
            records[sym] = [_row(raw, fields)]
            received[sym] = page.received_at
        return
    token: str | None = None
    seen_tokens: set[str] = set()
    for _ in range(request.max_pages):
        page = client.bars(symbols=request.symbols, timeframe=request.timeframe, start=request.start,
                           end=request.end, adjustment=adjustment, limit=request.limit, page_token=token)
        cap.save(page)
        for sym, rows in _container(page, "bars").items():
            if not isinstance(rows, list):
                raise FetchError("invalid_response", f"bars for {sym} are not a list", status=page.status)
            records.setdefault(sym, []).extend(_row(r, BAR_FIELDS) for r in rows)
            received[sym] = page.received_at
        token = page.data.get("next_page_token")
        if not token:
            return
        if not isinstance(token, str) or token in seen_tokens:
            raise FetchError("pagination_stalled", f"page {cap.manifest['pages']} repeated next_page_token")
        seen_tokens.add(token)
    raise FetchError("pagination_limit", f"stopped after {request.max_pages} pages")


def run_market_data_capture(
    settings: MarketDataSettings,
    credentials: AlpacaCredentials | None,
    state_dir: Path,
    request: MarketDataRequest,
    *,
    broker_environment: str | None = None,
    transport=None,  # noqa: ANN001 - a requests transport adapter; tests pass a fake
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    sleep: Callable[[float], None] = time.sleep,
    max_attempts: int = 4,
) -> MarketDataResult:
    if settings.feed is None:
        return MarketDataResult(
            "not_configured",
            "market_data.feed is not set; no market data was requested. Holdings, orders and account "
            "captures do not need it",
        )
    adjustment = (request.adjustment or settings.adjustment) if request.operation == "bars" else None
    if request.operation == "bars" and adjustment is None:
        return MarketDataResult(
            "not_configured", "bars need an adjustment: set market_data.adjustment or pass one; nothing was requested"
        )
    if credentials is None:
        return MarketDataResult("not_configured", "no broker credentials available to this process; nothing was requested")
    try:
        client = AlpacaMarketData(settings, credentials, transport=transport, sleep=sleep,
                                  max_attempts=max_attempts, now=now)
    except AdapterUnavailable as exc:
        return MarketDataResult("not_configured", str(exc))

    cap = _MdCapture(settings, request, adjustment, state_dir, now, broker_environment)
    records: dict[str, list[dict]] = {}
    received: dict[str, datetime] = {}
    try:
        _collect(cap, client, request, adjustment, records, received)
    except (FetchError, ValueError, TypeError, KeyError, AttributeError) as exc:
        if not isinstance(exc, FetchError):
            exc = FetchError("invalid_response", f"{exc.__class__.__name__}: {str(exc)[:160]}")
        if exc.kind not in ("pagination_stalled", "pagination_limit", "invalid_response"):
            cap.manifest["attempts"] += exc.attempts
        cap.manifest["error"] = exc.to_dict()
        if exc.kind == "not_entitled":
            status = "not_entitled"
            detail = (f"this key is not entitled to feed {settings.feed} for {request.operation}; "
                      "no other feed was tried. Change market_data.feed or the data subscription")
        elif exc.kind == "invalid_response":
            status, detail = "failed", "the response did not have the documented shape; nothing was interpreted"
        elif cap.manifest["pages"]:
            status, detail = "partial", f"stopped after {cap.manifest['pages']} page(s): {exc.kind}"
        else:
            status, detail = "failed", f"no data: {exc.kind}"
        if status != "partial":
            records = {}  # only a partial read keeps the pages it finished
        _summarise(cap.manifest, records, received, settings.stale_after_seconds)
        cap.finish(status)
        return MarketDataResult(status, detail, cap.dir, cap.manifest, records)
    cap.manifest["pagination_complete"] = True
    _summarise(cap.manifest, records, received, settings.stale_after_seconds)
    cap.finish("complete")
    return MarketDataResult("complete", f"{request.operation} for {len(records)} symbol(s) on feed {settings.feed}",
                            cap.dir, cap.manifest, records)


# -- reading back and forming one series -----------------------------------


def load_market_data_capture(capture_dir: Path) -> MarketDataResult:
    """Re-read a saved market data capture, checking every page against its hash."""
    try:
        manifest = json.loads((capture_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise NotVerifiedOhlcv(f"{capture_dir}: no readable manifest ({exc.__class__.__name__})") from None
    if not isinstance(manifest, dict) or manifest.get("kind") != "market_data":
        raise NotVerifiedOhlcv(
            f"{capture_dir} is not a market data capture (an account capture's position prices are "
            "account valuation, not OHLCV)"
        )
    op = manifest.get("operation")
    key, fields = {"bars": ("bars", BAR_FIELDS), "latest_bar": ("bars", BAR_FIELDS),
                   "latest_quote": ("quotes", QUOTE_FIELDS)}.get(op, (None, None))
    if key is None:
        raise NotVerifiedOhlcv(f"{capture_dir}: unknown operation {op!r}")
    records: dict[str, list[dict]] = {}
    for entry in manifest.get("files", []):
        body = (capture_dir / entry["path"]).read_bytes()
        if hashlib.sha256(body).hexdigest() != entry["sha256"]:
            raise NotVerifiedOhlcv(f"{capture_dir / entry['path']}: hash does not match the manifest")
        if manifest.get("status") not in ("complete", "partial"):
            continue
        data = json.loads(body, parse_float=Decimal)
        for sym, value in (data.get(key) or {}).items():
            rows = value if op == "bars" else [value]
            records.setdefault(sym, []).extend(_row(r, fields) for r in rows)
    return MarketDataResult(manifest.get("status"), "loaded from disk", capture_dir, manifest, records)


def verified_ohlcv(results: Sequence[object], symbol: str) -> dict:
    """One OHLCV series for *symbol* from complete bars captures of one feed, adjustment and timeframe."""
    if not results:
        raise NotVerifiedOhlcv("no captures given")
    basis = None
    bars: dict[str, dict] = {}
    sources = []
    for result in results:
        if not isinstance(result, MarketDataResult) or result.manifest.get("kind") != "market_data":
            raise NotVerifiedOhlcv(
                "only market data captures form OHLCV; account valuation prices (positions) are not bars"
            )
        m = result.manifest
        if m.get("operation") != "bars":
            raise NotVerifiedOhlcv(f"capture {m.get('capture_id')} is {m.get('operation')}, not bars")
        if result.status != "complete" or not m.get("complete") or not m.get("pagination_complete"):
            raise NotVerifiedOhlcv(f"capture {m.get('capture_id')} is not complete ({result.status})")
        this = {"provider": m["provider"], "feed": m["feed"], "adjustment": m["adjustment"], "timeframe": m["timeframe"]}
        if basis is None:
            basis = this
        for name in ("provider", "feed", "adjustment", "timeframe"):
            if this[name] != basis[name]:
                raise MarketDataMismatch(
                    f"{name} differs between captures ({basis[name]!r} vs {this[name]!r}); one series uses one {name}"
                )
        if symbol not in result.records:
            raise NotVerifiedOhlcv(f"capture {m['capture_id']} has no bars for {symbol}")
        for row in result.records[symbol]:
            prior = bars.get(row["t"])
            if prior is not None and prior != row:
                raise MarketDataMismatch(f"{symbol} bar {row['t']} differs between captures")
            bars[row["t"]] = row
        sources.append(m["capture_id"])
    ordered = sorted(bars.values(), key=lambda r: parse_timestamp(r["t"]) or datetime.min.replace(tzinfo=timezone.utc))
    return {**basis, "symbol": symbol, "price_basis": "market_data", "bars": ordered, "sources": sources}


# -- entitlement check -----------------------------------------------------


def entitlement_path(state_dir: Path) -> Path:
    return state_dir / "raw" / "alpaca" / "market-data" / "entitlement.json"


def check_entitlement(settings: MarketDataSettings, credentials: AlpacaCredentials | None, state_dir: Path,
                      symbol: str, *, broker_environment: str | None = None, transport=None,  # noqa: ANN001
                      now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                      sleep: Callable[[float], None] = time.sleep) -> MarketDataResult:
    """One latest-bar GET with the configured feed; the outcome is saved for doctor."""
    result = run_market_data_capture(settings, credentials, state_dir,
                                     MarketDataRequest(operation="latest_bar", symbols=(symbol,)),
                                     broker_environment=broker_environment, transport=transport, now=now,
                                     sleep=sleep, max_attempts=2)
    if result.status == "not_configured":
        return result
    outcome = {"complete": "entitled", "not_entitled": "not_entitled"}.get(result.status)
    if outcome is None:
        kind = (result.manifest.get("error") or {}).get("kind")
        outcome = "auth_failed" if kind == "auth_failed" else "unknown"
    _write_replace(entitlement_path(state_dir), {
        "feed": settings.feed, "scope": "latest_bar", "symbol": symbol, "outcome": outcome,
        "checked_at": result.manifest.get("finished_at"), "capture_id": result.manifest.get("capture_id"),
        "credentials_environment": broker_environment, "detail": result.detail,
        "freshness": result.manifest.get("delay", {}).get("freshness", {}).get(symbol),
    })
    return result
