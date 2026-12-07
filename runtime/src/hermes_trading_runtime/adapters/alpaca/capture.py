"""Capture Alpaca account state into raw files plus a capture manifest.

Layout under the state dir (all private: dirs 0700, files 0600)::

    raw/alpaca/captures/<capture_id>/manifest.json
    raw/alpaca/captures/<capture_id>/<operation>-<nnn>.json   # exact response bytes
    raw/alpaca/bindings.json          # alias -> observed account id, per environment
    raw/alpaca/cursors/alpaca-<environment>-<account_id>.json

A capture is a sequence of GETs over a time window, not an atomic snapshot:
the manifest records when each response arrived. ``complete`` is true only
when every requested operation finished every page and the account did not
change between the first and the last account read.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from ... import __version__
from ...broker_config import BrokerSettings
from .client import (
    OBSERVE_OPERATIONS,
    AdapterUnavailable,
    AlpacaCredentials,
    AlpacaObserver,
    FetchError,
    Page,
    alpaca_py_version,
)

ADAPTER_NAME = "hermes-trading-runtime.alpaca"
MANIFEST_SCHEMA_VERSION = 1

# Order states after which Alpaca will not fill or change the order.
FINAL_ORDER_STATES = frozenset({"filled", "canceled", "expired", "rejected", "replaced"})

# Activity types documented for the Trading API account activities endpoint.
# Anything else is kept in the raw file and listed as unclassified.
KNOWN_ACTIVITY_TYPES = frozenset(
    {
        "FILL", "TRANS", "MISC", "ACATC", "ACATS", "CFEE", "CSD", "CSW", "DIV", "DIVCGL", "DIVCGS",
        "DIVFEE", "DIVFT", "DIVNRA", "DIVROC", "DIVTW", "DIVTXEX", "FEE", "INT", "INTNRA", "INTTW",
        "JNL", "JNLC", "JNLS", "MA", "NC", "OPASN", "OPCA", "OPCSH", "OPEXC", "OPEXP", "OPTRD",
        "PTC", "PTR", "REORG", "SC", "SSO", "SSP", "SPIN", "SPLIT",
    }
)


@dataclass(frozen=True)
class CaptureOptions:
    operations: tuple[str, ...] = OBSERVE_OPERATIONS[1:]
    orders_days: int = 30
    activities_days: int = 30
    calendar_days_back: int = 7
    calendar_days_ahead: int = 30
    orders_page_size: int = 500
    activities_page_size: int = 100
    max_pages: int = 200
    max_attempts: int = 4

    def __post_init__(self) -> None:
        if self.orders_days < 1 or self.activities_days < 1:
            raise ValueError("orders_days and activities_days must be at least 1")
        unknown = [op for op in self.operations if op not in OBSERVE_OPERATIONS or op == "account"]
        if unknown:
            raise ValueError(f"unknown operation(s): {', '.join(unknown)} (account is always read)")
        if not 1 <= self.orders_page_size <= 500:
            raise ValueError("orders_page_size must be 1..500")
        if not 1 <= self.activities_page_size <= 100:
            raise ValueError("activities_page_size must be 1..100")


@dataclass
class CaptureResult:
    status: str  # complete | partial | failed | account_mismatch | not_configured
    detail: str
    capture_dir: Path | None = None
    manifest: dict = field(default_factory=dict)
    cursor_after: str | None = None


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _write_new(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


def _write_replace(path: Path, payload: object) -> None:
    _private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _read_json(path: Path, default: object) -> object:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON; fix or remove it ({exc.__class__.__name__})") from None
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object; fix or remove it")
    return data


def _op_record() -> dict:
    return {
        "status": "not_run", "complete": False, "pagination_complete": False, "records": 0,
        "empty": None, "pages": 0, "attempts": 0, "first_observed_at": None, "last_observed_at": None,
        "params": {}, "error": None,
    }


class _Capture:
    def __init__(self, settings: BrokerSettings, state_dir: Path, now: Callable[[], datetime], options: CaptureOptions):
        self.settings = settings
        self.options = options
        self.now = now
        self.root = state_dir / "raw" / "alpaca"
        self.started = now()
        self.capture_id = f"{self.started.astimezone(timezone.utc):%Y%m%dT%H%M%S%fZ}-{secrets.token_hex(3)}"
        self.dir = self.root / "captures" / self.capture_id
        _private_dir(self.root)
        _private_dir(self.root / "captures")
        self.dir.mkdir(mode=0o700)
        os.chmod(self.dir, 0o700)
        self.files: list[dict] = []
        self.finished = False
        self.rows: dict[str, list] = {}
        self.manifest = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "capture_id": self.capture_id,
            "provider": settings.provider,
            "environment": settings.environment,
            "endpoint": settings.endpoint,
            "access": settings.access,
            "adapter": {"name": ADAPTER_NAME, "version": __version__, "alpaca_py": alpaca_py_version()},
            "started_at": _iso(self.started),
            "finished_at": None,
            "atomic_snapshot": False,
            "timing_note": (
                "Each operation was read at a different moment between started_at and finished_at; "
                "holdings and orders can change in between."
            ),
            "account": {
                "account_id": None, "account_number": None, "status": None, "currency": None,
                "alias": settings.account_alias, "binding": None, "observed_at": None,
                "recheck": None, "error": None,
            },
            "operations": {op: _op_record() for op in OBSERVE_OPERATIONS[1:] if op in options.operations},
            "files": self.files,
            "complete": False,
            "status": None,
            "summary": {},
        }

    def save(self, operation: str, index: int, page: Page) -> None:
        name = f"{operation}-{index:03d}.json"
        _write_new(self.dir / name, page.body)
        self.files.append(
            {
                "path": name, "operation": operation, "page": index,
                "sha256": hashlib.sha256(page.body).hexdigest(), "bytes": len(page.body),
                "http_status": page.status, "received_at": _iso(page.received_at),
                "request_path": page.path, "request_query": page.query,
            }
        )

    def finish(self, status: str) -> None:
        self.manifest["status"] = status
        self.manifest["finished_at"] = _iso(self.now())
        # default=str: Decimal / unexpected values from a response never stop the manifest.
        body = json.dumps(self.manifest, indent=2, sort_keys=True, default=str) + "\n"
        _write_new(self.dir / "manifest.json", body.encode())
        self.finished = True


def _list_page(page: Page) -> list:
    if not isinstance(page.data, list):
        raise FetchError("invalid_response", f"expected a JSON list from {page.path}", status=page.status)
    return page.data


def _paged(cap: _Capture, label: str, record: dict, fetch: Callable[[object], Page],
           next_key: Callable[[list], object], page_size: int, merged: dict) -> None:
    """Follow pages until a short page, merging rows into *merged* by identity.

    A row seen again (page overlap, or a second read of the same order)
    replaces the earlier copy in place: the later response is the newer
    state. Raises FetchError; rows read so far stay in *merged*.
    """
    seen: set = set()
    key = None
    for index in range(1, cap.options.max_pages + 1):
        page = fetch(key)
        record["attempts"] += page.attempts
        cap.save(label, index, page)
        record["pages"] += 1
        record["first_observed_at"] = record["first_observed_at"] or _iso(page.received_at)
        record["last_observed_at"] = _iso(page.received_at)
        batch = _list_page(page)
        new = 0
        for row in batch:
            ident = _row_id(row)
            if ident not in seen:
                seen.add(ident)
                new += 1
            merged[ident] = row
        record["records"] = len(merged)
        if len(batch) < page_size:
            return
        if not new:
            raise FetchError("pagination_stalled", f"page {index} of {label} returned no new records")
        key = next_key(batch)
    raise FetchError("pagination_limit", f"stopped after {cap.options.max_pages} pages of {label}")


def _row_id(row: object) -> object:
    if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]:
        return row["id"]
    # No id: identify the row by its full content, so different rows never collapse.
    return "sha256:" + hashlib.sha256(json.dumps(row, sort_keys=True, default=str).encode()).hexdigest()


_TS = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$")


def _parse_ts(value: object) -> datetime:
    """An Alpaca timestamp (fractions up to nanoseconds) as an aware datetime."""
    match = _TS.match(value) if isinstance(value, str) else None
    if match is None:
        raise FetchError("invalid_response", f"order submitted_at {value!r} is not a timestamp; cannot page further")
    head, fraction, zone = match.groups()
    text = f"{head}.{(fraction or '')[:6].ljust(6, '0')}{'+00:00' if zone == 'Z' else zone}"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise FetchError("invalid_response", f"order submitted_at {value!r} is not a valid time") from None


def _next_order_key(batch: list) -> datetime:
    # Page on submitted_at from one microsecond before the last row, so
    # orders sharing that timestamp are not skipped; the repeat is merged by id.
    last = batch[-1] if isinstance(batch[-1], dict) else {}
    return _parse_ts(last.get("submitted_at")) - timedelta(microseconds=1)


def _single(cap: _Capture, op: str, record: dict, page: Page) -> None:
    record["attempts"] += page.attempts
    cap.save(op, 1, page)
    record.update(pages=1, first_observed_at=_iso(page.received_at), last_observed_at=_iso(page.received_at))


def _run_operation(cap: _Capture, observer: AlpacaObserver, op: str, cursor: dict) -> None:
    record = cap.manifest["operations"][op]
    opts = cap.options
    started = cap.started
    try:
        if op == "positions":
            page = observer.positions()
            _single(cap, op, record, page)
            cap.rows[op] = _list_page(page)
            record["records"] = len(cap.rows[op])
        elif op == "orders":
            after0 = started - timedelta(days=opts.orders_days)
            record["params"] = {
                "all": {"status": "all", "direction": "asc", "nested": True, "after": _iso(after0),
                        "limit": opts.orders_page_size},
                "open": {"status": "open", "direction": "asc", "nested": True, "after": None,
                         "limit": opts.orders_page_size},
            }
            merged: dict = {}
            cap.rows[op] = merged
            # 1) every order submitted in the window, 2) every order still open,
            #    however old (a GTC order from months ago is still live).
            _paged(cap, "orders", record,
                   lambda key: observer.orders(after=key or after0, limit=opts.orders_page_size),
                   _next_order_key, opts.orders_page_size, merged)
            _paged(cap, "orders-open", record,
                   lambda key: observer.orders(after=key, limit=opts.orders_page_size, status="open"),
                   _next_order_key, opts.orders_page_size, merged)
        elif op == "activities":
            token = cursor.get("activities_page_token")
            covered = cursor.get("covered_until")
            record["cursor_before"] = token
            if token:
                after = None
            elif covered:
                # No activity id yet: continue from the last complete capture
                # (one day of overlap; ids repeat across captures, not within one).
                after = date.fromisoformat(covered[:10]) - timedelta(days=1)
            else:
                after = (started - timedelta(days=opts.activities_days)).date()
            record["params"] = {"direction": "asc", "page_size": opts.activities_page_size,
                                "page_token": token, "after": after.isoformat() if after else None}
            merged = {}
            cap.rows[op] = merged
            _paged(cap, "activities", record,
                   lambda key: observer.activities(page_size=opts.activities_page_size, page_token=key or token,
                                                   after=None if (key or token) else after),
                   lambda batch: batch[-1].get("id") if isinstance(batch[-1], dict) else None,
                   opts.activities_page_size, merged)
        elif op == "calendar":
            today = started.astimezone(timezone.utc).date()
            start = today - timedelta(days=opts.calendar_days_back)
            end = today + timedelta(days=opts.calendar_days_ahead)
            record["params"] = {"start": start.isoformat(), "end": end.isoformat()}
            page = observer.calendar(start=start, end=end)
            _single(cap, op, record, page)
            cap.rows[op] = _list_page(page)
            record["records"] = len(cap.rows[op])
        elif op == "clock":
            page = observer.clock()
            _single(cap, op, record, page)
            if not isinstance(page.data, dict):
                raise FetchError("invalid_response", "expected a JSON object from /v2/clock", status=page.status)
            cap.rows[op] = [page.data]
            record["records"] = 1
    except (FetchError, ValueError, TypeError, KeyError, AttributeError) as exc:
        if not isinstance(exc, FetchError):
            exc = FetchError("invalid_response", f"{exc.__class__.__name__}: {str(exc)[:160]}")
        if exc.kind not in ("pagination_stalled", "pagination_limit", "invalid_response"):
            record["attempts"] += exc.attempts
        record["error"] = exc.to_dict()
        record["status"] = "partial" if record["pages"] else "failed"
        record["complete"] = False
        record["pagination_complete"] = False
        record["empty"] = None
        return
    record.update(status="complete", complete=True, pagination_complete=True, empty=record["records"] == 0)
    if op == "activities":
        rows = list(cap.rows[op].values())
        last = rows[-1].get("id") if rows and isinstance(rows[-1], dict) else None
        record["cursor_after"] = last or record["cursor_before"]


def _account_fields(page: Page) -> dict:
    data = page.data
    if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not data["id"]:
        raise FetchError("invalid_response", "account response has no id", status=page.status)
    return {
        "account_id": data["id"],
        "account_number": data.get("account_number"),
        "status": data.get("status"),
        "currency": data.get("currency"),
        "observed_at": _iso(page.received_at),
    }


def _flatten_orders(rows: list) -> list[dict]:
    """Orders and their nested legs (bracket / OCO children), depth first."""
    out: list[dict] = []
    stack = [r for r in reversed(rows) if isinstance(r, dict)]
    while stack:
        order = stack.pop()
        out.append(order)
        legs = order.get("legs")
        if isinstance(legs, list):
            stack.extend(leg for leg in reversed(legs) if isinstance(leg, dict))
    return out


def _summary(cap: _Capture) -> dict:
    summary: dict = {}
    if "positions" in cap.rows:
        summary["positions"] = len(cap.rows["positions"])
    if "orders" in cap.rows:
        orders = _flatten_orders(list(cap.rows["orders"].values()))
        summary["orders_by_status"] = dict(sorted(Counter(str(o.get("status")) for o in orders).items()))
        summary["unresolved_orders"] = [
            {k: o.get(k) for k in ("id", "client_order_id", "symbol", "side", "qty", "filled_qty", "status",
                                   "submitted_at", "order_class")}
            for o in orders
            if o.get("status") not in FINAL_ORDER_STATES
        ]
    if "activities" in cap.rows:
        acts = [a for a in cap.rows["activities"].values() if isinstance(a, dict)]
        summary["activities_by_type"] = dict(sorted(Counter(str(a.get("activity_type")) for a in acts).items()))
        summary["unclassified_activities"] = [
            {"id": a.get("id"), "activity_type": a.get("activity_type")}
            for a in acts
            if a.get("activity_type") not in KNOWN_ACTIVITY_TYPES
        ]
    return summary


def cursor_path(state_dir: Path, settings: BrokerSettings, account_id: str) -> Path:
    safe = "".join(ch for ch in account_id if ch.isalnum() or ch == "-")
    return state_dir / "raw" / "alpaca" / "cursors" / f"{settings.provider}-{settings.environment}-{safe}.json"


def _bind(cap: _Capture, state_dir: Path, account_id: str) -> str:
    alias = cap.settings.account_alias
    if not alias:
        return "unaliased"
    path = state_dir / "raw" / "alpaca" / "bindings.json"
    bindings = _read_json(path, {})
    key = f"{cap.settings.provider}/{cap.settings.environment}/{alias}"
    existing = bindings.get(key)
    if existing is None:
        bindings[key] = {"account_id": account_id, "first_bound_at": cap.manifest["account"]["observed_at"],
                         "capture_id": cap.capture_id}
        _write_replace(path, bindings)
        return "new"
    if existing.get("account_id") != account_id:
        cap.manifest["account"]["bound_account_id"] = existing.get("account_id")
        return "mismatch"
    return "verified"


def run_capture(
    settings: BrokerSettings,
    credentials: AlpacaCredentials | None,
    state_dir: Path,
    *,
    transport=None,  # noqa: ANN001 - a requests transport adapter; tests pass a fake
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    sleep: Callable[[float], None] = time.sleep,
    options: CaptureOptions | None = None,
) -> CaptureResult:
    options = options or CaptureOptions()
    if settings.access != "read" or settings.execution_enabled:
        raise ValueError("captures run with broker.access=read and execution disabled only")
    if credentials is None:
        return CaptureResult("not_configured", "no broker credentials available to this process; nothing was requested")
    try:
        observer = AlpacaObserver(settings, credentials, transport=transport, sleep=sleep,
                                  max_attempts=options.max_attempts, now=now)
    except AdapterUnavailable as exc:
        return CaptureResult("not_configured", str(exc))

    cap = _Capture(settings, state_dir, now, options)
    try:
        return _capture(cap, observer, state_dir)
    except Exception as exc:  # noqa: BLE001 - any failure still ends with a manifest
        if cap.finished:
            raise
        cap.manifest["error"] = {"kind": "internal_error", "detail": f"{exc.__class__.__name__}: {str(exc)[:200]}"}
        cap.manifest["complete"] = False
        cap.finish("failed")
        return CaptureResult("failed", f"capture stopped: {exc.__class__.__name__}; see the manifest",
                             cap.dir, cap.manifest)


def _capture(cap: _Capture, observer: AlpacaObserver, state_dir: Path) -> CaptureResult:
    settings = cap.settings
    account = cap.manifest["account"]
    try:
        page = observer.account()
        cap.save("account", 1, page)
        account.update(_account_fields(page))
    except FetchError as exc:
        account["error"] = exc.to_dict()
        cap.finish("failed")
        return CaptureResult("failed", f"account read failed ({exc.kind}); nothing else was requested",
                             cap.dir, cap.manifest)

    account_id = account["account_id"]
    account["binding"] = _bind(cap, state_dir, account_id)
    if account["binding"] == "mismatch":
        cap.finish("account_mismatch")
        return CaptureResult(
            "account_mismatch",
            f"alias {settings.account_alias!r} is bound to another account; nothing else was read",
            cap.dir, cap.manifest,
        )

    cpath = cursor_path(state_dir, settings, account_id)
    cursor = _read_json(cpath, {}) or {}
    for op in cap.options.operations:
        _run_operation(cap, observer, op, cursor)

    mismatch = False
    try:
        recheck = observer.account()
        cap.save("account", 2, recheck)
        fields = _account_fields(recheck)
        account["recheck"] = {"account_id": fields["account_id"], "observed_at": fields["observed_at"]}
        mismatch = fields["account_id"] != account_id
    except FetchError as exc:
        account["recheck"] = {"error": exc.to_dict()}

    cap.manifest["summary"] = _summary(cap)
    ops = cap.manifest["operations"].values()
    recheck_ok = "account_id" in (account["recheck"] or {})
    if mismatch:
        status, detail = "account_mismatch", "the account changed during the capture; nothing here is attributable"
    elif all(o["complete"] for o in ops) and recheck_ok:
        status, detail = "complete", "every requested operation read all pages"
    elif all(o["complete"] for o in ops):
        status, detail = "partial", "every operation read fully, but the account re-read at the end failed; attribution is unconfirmed"
    elif any(o["pages"] for o in ops):
        status, detail = "partial", "some operations failed or stopped early; see the manifest"
    else:
        status, detail = "failed", "the account was read, but no other operation returned data"
    cap.manifest["complete"] = status == "complete"

    acts = cap.manifest["operations"].get("activities")
    advance = not mismatch and recheck_ok and acts is not None and acts["complete"]
    cursor_after = acts.get("cursor_after") if advance else None
    # Manifest first, cursor second: a failure in between only means the next
    # capture re-reads activities, never that it skips them.
    cap.finish(status)
    if advance:
        _write_replace(cpath, {"activities_page_token": cursor_after, "covered_until": cap.manifest["started_at"],
                               "capture_id": cap.capture_id, "updated_at": _iso(cap.now())})
    return CaptureResult(status, detail, cap.dir, cap.manifest, cursor_after)
