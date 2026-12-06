"""Ingest an Alpaca capture (HERMES-04a) into the store (HERMES-05a).

Stages, each its own transaction, recorded in ``ingestions.stage``:

1. ``registered``: every file listed in the manifest is checked against its
   SHA-256, copied byte for byte under ``runs/originals/alpaca_capture/<id>/``
   and recorded; the capture row is written.
2. ``orders``: each order seen in the capture (bracket legs included) is
   kept as an observation; the latest known state of each order moves
   forward only when this capture saw it later than the store had.
3. ``fills``: FILL activities become fills keyed by the broker's activity
   id. A fill already known is not counted again; the same id with
   different content is kept as first seen and logged as a conflict.
   Fills are never derived from an order's cumulative ``filled_qty``.
4. ``done``.

A stop between stages leaves the stage recorded; running the ingest again
continues from there. Every stage is safe to repeat, so a stop inside a
stage (rolled back) is also safe.

Captures whose account is not attributable (``account_mismatch``, or no
account id) are registered with their originals, but no orders or fills are
taken from them.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .store import ConflictError, Store, StoreError, canonical_json, check_id, decimal_text, iso, sha256_bytes

SOURCE = "alpaca_capture"
ORDER_LABELS = ("orders", "orders-open")
ACTIVITY_LABEL = "activities"


@dataclass
class IngestReport:
    capture_id: str
    outcome: str  # ingested | resumed | already_ingested
    attributable: bool
    capture_status: str
    complete: bool
    stage: str = "registered"
    originals: int = 0
    orders_observed: int = 0
    orders_advanced: int = 0
    fills_new: int = 0
    fills_known: int = 0
    fill_conflicts: int = 0
    skipped_fill_rows: list[dict] = field(default_factory=list)
    fill_gaps: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _load_manifest(capture_dir: Path) -> tuple[dict, bytes]:
    path = capture_dir / "manifest.json"
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise StoreError(f"{capture_dir} has no manifest.json; is it a capture directory?") from None
    try:
        manifest = json.loads(raw)
    except ValueError:
        raise StoreError(f"{path} is not valid JSON") from None
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise StoreError(f"{path}: unsupported capture manifest (schema_version 1 expected)")
    for key in ("capture_id", "provider", "environment", "started_at", "status", "files", "account"):
        if key not in manifest:
            raise StoreError(f"{path}: manifest has no {key}")
    check_id(manifest["capture_id"], "capture_id")
    if manifest["capture_id"] != capture_dir.name:
        raise StoreError(f"{path}: capture_id {manifest['capture_id']} does not match the directory name")
    return manifest, raw


def _read_pages(capture_dir: Path, manifest: dict) -> dict[str, bytes]:
    """All listed files, each checked against the manifest hash. Raises on any difference."""
    pages: dict[str, bytes] = {}
    for entry in manifest["files"]:
        name = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(name, str) or "/" in name or name.startswith(".") or name == "manifest.json":
            raise StoreError(f"manifest lists an unexpected file {name!r}")
        try:
            data = (capture_dir / name).read_bytes()
        except FileNotFoundError:
            raise StoreError(f"{capture_dir / name} is listed in the manifest but missing") from None
        if sha256_bytes(data) != entry.get("sha256"):
            raise StoreError(f"{capture_dir / name} does not match the SHA-256 in the manifest; refusing to ingest")
        pages[name] = data
    return pages


def ingest_capture(store: Store, capture_dir: Path, *, run_id: str | None = None) -> IngestReport:
    capture_dir = Path(capture_dir)
    manifest, manifest_raw = _load_manifest(capture_dir)
    capture_id = manifest["capture_id"]
    manifest_sha = sha256_bytes(manifest_raw)
    account = manifest.get("account") or {}
    account_id = account.get("account_id")
    attributable = bool(account_id) and manifest["status"] != "account_mismatch"
    report = IngestReport(capture_id=capture_id, outcome="ingested", attributable=attributable,
                          capture_status=manifest["status"], complete=bool(manifest.get("complete")))

    row = store.conn.execute(
        "SELECT c.manifest_sha256, c.run_id, i.stage FROM captures c JOIN ingestions i USING (capture_id) "
        "WHERE capture_id = ?", (capture_id,)).fetchone()
    if row is not None:
        if row["manifest_sha256"] != manifest_sha:
            raise ConflictError(f"capture {capture_id} was ingested from a different manifest; refusing")
        if run_id is not None and row["run_id"] not in (None, run_id):
            raise ConflictError(f"capture {capture_id} is already attached to run {row['run_id']}")
        report.stage = row["stage"]
        report.outcome = "already_ingested" if row["stage"] == "done" else "resumed"
    if report.stage == "done":
        report.originals = len(store.verify_originals(SOURCE, capture_id))
        _count_existing(store, report)
        return report

    pages = _read_pages(capture_dir, manifest)
    pages_meta = {e["path"]: e for e in manifest["files"]}

    if row is None:
        _register(store, capture_dir, manifest, manifest_raw, manifest_sha, pages, run_id, attributable)
    report.originals = len(pages) + 1

    if attributable:
        scope = (manifest["provider"], manifest["environment"], account_id)
        if _stage(store, capture_id) == "registered":
            with store.tx() as db:
                _ingest_orders(store, db, capture_id, scope, pages, pages_meta, report)
                _set_stage(store, db, capture_id, "orders")
        if _stage(store, capture_id) == "orders":
            with store.tx() as db:
                _ingest_fills(store, db, capture_id, scope, pages, pages_meta, report)
                _set_stage(store, db, capture_id, "fills")
    with store.tx() as db:
        _set_stage(store, db, capture_id, "done")
    report.stage = "done"
    _count_existing(store, report)
    if attributable:
        report.fill_gaps = store.fill_gaps(*scope)
    return report


def _stage(store: Store, capture_id: str) -> str:
    return store.conn.execute("SELECT stage FROM ingestions WHERE capture_id = ?", (capture_id,)).fetchone()[0]


def _set_stage(store: Store, db, capture_id: str, stage: str) -> None:  # noqa: ANN001
    db.execute("UPDATE ingestions SET stage = ?, updated_at = ? WHERE capture_id = ?",
               (stage, iso(store.now()), capture_id))


def _register(store: Store, capture_dir: Path, manifest: dict, manifest_raw: bytes, manifest_sha: str,
              pages: dict[str, bytes], run_id: str | None, attributable: bool) -> None:
    capture_id = manifest["capture_id"]
    stored = {name: store.keep_original(SOURCE, capture_id, name, data) for name, data in pages.items()}
    stored["manifest.json"] = store.keep_original(SOURCE, capture_id, "manifest.json", manifest_raw)
    account = manifest.get("account") or {}
    with store.tx() as db:
        if run_id is not None and db.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone() is None:
            raise StoreError(f"no run {run_id}; start it first (hermes-trading store run start)")
        for name, path in stored.items():
            data = manifest_raw if name == "manifest.json" else pages[name]
            store.record_original(db, SOURCE, capture_id, name, path, sha256_bytes(data), len(data))
        db.execute(
            "INSERT INTO captures (capture_id, run_id, provider, environment, account_id, account_alias, capture_status, "
            "complete, attributable, manifest_sha256, started_at, finished_at, registered_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (capture_id, run_id, manifest["provider"], manifest["environment"], account.get("account_id"),
             account.get("alias"), manifest["status"], int(bool(manifest.get("complete"))), int(attributable),
             manifest_sha, manifest["started_at"], manifest.get("finished_at"), iso(store.now())),
        )
        db.execute("INSERT INTO ingestions (capture_id, stage, updated_at) VALUES (?, 'registered', ?)",
                   (capture_id, iso(store.now())))


def _pages_for(pages: dict[str, bytes], meta: dict[str, dict], labels: tuple[str, ...]) -> list[tuple[str, dict, list]]:
    out = []
    for name, data in pages.items():
        entry = meta[name]
        if entry.get("operation") not in labels:
            continue
        try:
            rows = json.loads(data)
        except ValueError:
            continue  # kept as an original; nothing to take from it
        if isinstance(rows, list):
            out.append((name, entry, rows))
    # Oldest response first, so a later read of the same order wins.
    out.sort(key=lambda item: (str(item[1].get("received_at")), item[0]))
    return out


def _flatten(rows: list) -> list[tuple[dict, str | None]]:
    out: list[tuple[dict, str | None]] = []
    stack = [(r, None) for r in reversed(rows) if isinstance(r, dict)]
    while stack:
        order, parent = stack.pop()
        out.append((order, parent))
        legs = order.get("legs")
        if isinstance(legs, list):
            stack.extend((leg, order.get("id")) for leg in reversed(legs) if isinstance(leg, dict))
    return out


def _opt_decimal(value: object) -> str | None:
    if value is None:
        return None
    try:
        return decimal_text(value, "quantity")
    except ValueError:
        return str(value)


def _ingest_orders(store: Store, db, capture_id: str, scope: tuple[str, str, str], pages: dict,  # noqa: ANN001
                   meta: dict, report: IngestReport) -> None:
    provider, environment, account_id = scope
    latest: dict[str, tuple[dict, str | None, str, str]] = {}
    for name, entry, rows in _pages_for(pages, meta, ORDER_LABELS):
        for order, parent in _flatten(rows):
            oid = order.get("id")
            if isinstance(oid, str) and oid:
                latest[oid] = (order, parent, entry.get("received_at") or "", name)
    for oid, (order, parent, observed_at, name) in latest.items():
        values = {
            "parent_order_id": parent, "client_order_id": order.get("client_order_id"),
            "symbol": order.get("symbol"), "side": order.get("side"), "qty": _opt_decimal(order.get("qty")),
            "filled_qty": _opt_decimal(order.get("filled_qty")), "status": order.get("status"),
            "submitted_at": order.get("submitted_at"),
        }
        cols = list(values)
        db.execute(
            "INSERT OR IGNORE INTO order_observations (capture_id, provider, environment, account_id, order_id, "
            + ", ".join(cols) + ", observed_at, original_name) VALUES (" + ", ".join("?" * (len(cols) + 7)) + ")",
            (capture_id, provider, environment, account_id, oid, *values.values(), observed_at, name),
        )
        report.orders_observed += 1
        current = db.execute(
            "SELECT last_observed_at FROM orders WHERE provider = ? AND environment = ? AND account_id = ? AND order_id = ?",
            (provider, environment, account_id, oid)).fetchone()
        if current is None:
            db.execute(
                "INSERT INTO orders (provider, environment, account_id, order_id, " + ", ".join(cols)
                + ", first_capture_id, last_capture_id, last_observed_at) VALUES ("
                + ", ".join("?" * (len(cols) + 7)) + ")",
                (provider, environment, account_id, oid, *values.values(), capture_id, capture_id, observed_at),
            )
            report.orders_advanced += 1
        elif observed_at > current["last_observed_at"]:
            db.execute(
                "UPDATE orders SET " + ", ".join(f"{c} = ?" for c in cols)
                + ", last_capture_id = ?, last_observed_at = ? "
                "WHERE provider = ? AND environment = ? AND account_id = ? AND order_id = ?",
                (*values.values(), capture_id, observed_at, provider, environment, account_id, oid),
            )
            report.orders_advanced += 1


_FILL_REQUIRED = ("id", "order_id", "symbol", "side", "qty", "price", "transaction_time")


def _ingest_fills(store: Store, db, capture_id: str, scope: tuple[str, str, str], pages: dict,  # noqa: ANN001
                  meta: dict, report: IngestReport) -> None:
    provider, environment, account_id = scope
    for name, _entry, rows in _pages_for(pages, meta, (ACTIVITY_LABEL,)):
        for row in rows:
            if not isinstance(row, dict) or row.get("activity_type") != "FILL":
                continue
            missing = [k for k in _FILL_REQUIRED if row.get(k) in (None, "")]
            try:
                if missing:
                    raise ValueError(f"missing {', '.join(missing)}")
                qty = decimal_text(row["qty"], "qty")
                price = decimal_text(row["price"], "price")
            except ValueError as exc:
                report.skipped_fill_rows.append({"original": name, "id": row.get("id"), "reason": str(exc)})
                continue
            digest = sha256_bytes(canonical_json(row).encode())
            fid = str(row["id"])
            existing = db.execute(
                "SELECT content_sha256 FROM fills WHERE provider = ? AND environment = ? AND account_id = ? AND fill_id = ?",
                (provider, environment, account_id, fid)).fetchone()
            if existing is not None:
                if existing["content_sha256"] == digest:
                    report.fills_known += 1
                else:
                    store.record_conflict(db, "fill", f"{provider}/{environment}/{account_id}/{fid}",
                                          existing["content_sha256"], digest, capture_id)
                    report.fill_conflicts += 1
                continue
            db.execute(
                "INSERT INTO fills (provider, environment, account_id, fill_id, order_id, symbol, side, qty, price, "
                "transaction_time, fill_type, cum_qty, leaves_qty, content_sha256, first_capture_id, original_name) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (provider, environment, account_id, fid, str(row["order_id"]), str(row["symbol"]), str(row["side"]),
                 qty, price, str(row["transaction_time"]), row.get("type"), _opt_decimal(row.get("cum_qty")),
                 _opt_decimal(row.get("leaves_qty")), digest, capture_id, name),
            )
            report.fills_new += 1


def _count_existing(store: Store, report: IngestReport) -> None:
    """For a capture already done: what the store holds from it, without re-counting."""
    if report.outcome != "already_ingested":
        return
    db = store.conn
    report.orders_observed = db.execute("SELECT COUNT(*) FROM order_observations WHERE capture_id = ?",
                                        (report.capture_id,)).fetchone()[0]
    report.fills_new = 0
    report.fills_known = 0
