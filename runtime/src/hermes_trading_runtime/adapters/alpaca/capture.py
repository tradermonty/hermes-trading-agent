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
import secrets
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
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
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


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
        _write_new(self.dir / "manifest.json", (json.dumps(self.manifest, indent=2, sort_keys=True) + "\n").encode())


def _list_page(page: Page) -> list:
    if not isinstance(page.data, list):
        raise FetchError("invalid_response", f"expected a JSON list from {page.path}", status=page.status)
    return page.data


def _paged(cap: _Capture, op: str, record: dict, fetch: Callable[[object], Page], next_key: Callable[[list], object],
           page_size: int, identity: Callable[[dict], object]) -> list:
    """Follow pages until a short page. Raises FetchError with rows kept in ``record``."""
    seen: set = set()
    rows: list = []
    key = None
    for index in range(1, cap.options.max_pages + 1):
        page = fetch(key)
        record["attempts"] += page.attempts
        cap.save(op, index, page)
        record["pages"] = index
        record["first_observed_at"] = record["first_observed_at"] or _iso(page.received_at)
        record["last_observed_at"] = _iso(page.received_at)
        batch = _list_page(page)
        new = [row for row in batch if identity(row) not in seen]
        for row in new:
            seen.add(identity(row))
        rows.extend(new)
        record["records"] = len(rows)
        cap.rows[op] = rows
        if len(batch) < page_size:
            return rows
        if not new:
            raise FetchError("pagination_stalled", f"page {index} of {op} returned no new records")
        key = next_key(batch)
    raise FetchError("pagination_limit", f"stopped after {cap.options.max_pages} pages of {op}")


def _row_id(row: object) -> object:
    return row.get("id") if isinstance(row, dict) else json.dumps(row, sort_keys=True, default=str)


def _parse_ts(value: object) -> datetime:
    if not isinstance(value, str):
        raise FetchError("invalid_response", "order without submitted_at; cannot page further")
    text = value.replace("Z", "+00:00")
    # Alpaca may send nanoseconds; fromisoformat takes at most microseconds.
    if "." in text:
        head, _, tail = text.partition(".")
        digits = "".join(ch for ch in tail if ch.isdigit())
        text = f"{head}.{digits[:6].ljust(6, '0')}{tail[len(digits):]}"
    return datetime.fromisoformat(text)


def _run_operation(cap: _Capture, observer: AlpacaObserver, op: str, cursor: str | None) -> None:
    record = cap.manifest["operations"][op]
    opts = cap.options
    started = cap.started
    try:
        if op == "positions":
            page = observer.positions()
            record["attempts"] += page.attempts
            cap.save(op, 1, page)
            rows = _list_page(page)
            cap.rows[op] = rows
            record.update(pages=1, records=len(rows), first_observed_at=_iso(page.received_at),
                          last_observed_at=_iso(page.received_at))
        elif op == "orders":
            after0 = started - timedelta(days=opts.orders_days)
            record["params"] = {"status": "all", "direction": "asc", "nested": True,
                                "after": _iso(after0), "limit": opts.orders_page_size}
            # Page on submitted_at, starting one microsecond before the last
            # row so orders sharing that timestamp are not skipped; the
            # repeated row is dropped by id.
            _paged(
                cap, op, record,
                lambda key: observer.orders(after=key or after0, limit=opts.orders_page_size),
                lambda batch: _parse_ts(batch[-1].get("submitted_at") if isinstance(batch[-1], dict) else None)
                - timedelta(microseconds=1),
                opts.orders_page_size, _row_id,
            )
        elif op == "activities":
            record["cursor_before"] = cursor
            after = None if cursor else (started - timedelta(days=opts.activities_days)).date()
            record["params"] = {"direction": "asc", "page_size": opts.activities_page_size,
                                "page_token": cursor, "after": after.isoformat() if after else None}
            _paged(
                cap, op, record,
                lambda key: observer.activities(page_size=opts.activities_page_size, page_token=key or cursor,
                                                after=None if (key or cursor) else after),
                lambda batch: batch[-1].get("id") if isinstance(batch[-1], dict) else None,
                opts.activities_page_size, _row_id,
            )
        elif op == "calendar":
            today = started.astimezone(timezone.utc).date()
            start = today - timedelta(days=opts.calendar_days_back)
            end = today + timedelta(days=opts.calendar_days_ahead)
            record["params"] = {"start": start.isoformat(), "end": end.isoformat()}
            page = observer.calendar(start=start, end=end)
            record["attempts"] += page.attempts
            cap.save(op, 1, page)
            rows = _list_page(page)
            cap.rows[op] = rows
            record.update(pages=1, records=len(rows), first_observed_at=_iso(page.received_at),
                          last_observed_at=_iso(page.received_at))
        elif op == "clock":
            page = observer.clock()
            record["attempts"] += page.attempts
            cap.save(op, 1, page)
            if not isinstance(page.data, dict):
                raise FetchError("invalid_response", "expected a JSON object from /v2/clock", status=page.status)
            cap.rows[op] = [page.data]
            record.update(pages=1, records=1, first_observed_at=_iso(page.received_at),
                          last_observed_at=_iso(page.received_at))
    except FetchError as exc:
        record["attempts"] += exc.attempts if exc.kind not in ("pagination_stalled", "pagination_limit") else 0
        record["error"] = exc.to_dict()
        record["status"] = "partial" if record["pages"] else "failed"
        record["complete"] = False
        record["pagination_complete"] = False
        record["empty"] = None
        return
    record.update(status="complete", complete=True, pagination_complete=True, empty=record["records"] == 0)
    if op == "activities":
        rows = cap.rows.get(op) or []
        last = rows[-1].get("id") if rows and isinstance(rows[-1], dict) else None
        record["cursor_after"] = last or cursor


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


def _summary(cap: _Capture) -> dict:
    summary: dict = {}
    if "positions" in cap.rows:
        summary["positions"] = len(cap.rows["positions"])
    if "orders" in cap.rows:
        orders = [o for o in cap.rows["orders"] if isinstance(o, dict)]
        summary["orders_by_status"] = dict(sorted(Counter(str(o.get("status")) for o in orders).items()))
        summary["unresolved_orders"] = [
            {k: o.get(k) for k in ("id", "client_order_id", "symbol", "side", "qty", "filled_qty", "status", "submitted_at")}
            for o in orders
            if o.get("status") not in FINAL_ORDER_STATES
        ]
    if "activities" in cap.rows:
        acts = [a for a in cap.rows["activities"] if isinstance(a, dict)]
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
    account = cap.manifest["account"]
    try:
        page = observer.account()
        cap.save("account", 1, page)
        account.update(_account_fields(page))
    except FetchError as exc:
        account["error"] = exc.to_dict()
        cap.finish("failed")
        return CaptureResult("failed", f"account read failed ({exc.kind})", cap.dir, cap.manifest)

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
    cursor = (_read_json(cpath, {}) or {}).get("activities_page_token")
    for op in options.operations:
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
    elif any(o["pages"] for o in ops):
        status, detail = "partial", "some operations failed or stopped early; see the manifest"
    else:
        status, detail = "failed", "no operation returned data"
    cap.manifest["complete"] = status == "complete"

    cursor_after = None
    acts = cap.manifest["operations"].get("activities")
    if not mismatch and acts and acts["complete"] and acts.get("cursor_after"):
        cursor_after = acts["cursor_after"]
        _write_replace(cpath, {"activities_page_token": cursor_after, "capture_id": cap.capture_id,
                               "updated_at": _iso(now())})
    cap.finish(status)
    return CaptureResult(status, detail, cap.dir, cap.manifest, cursor_after)

