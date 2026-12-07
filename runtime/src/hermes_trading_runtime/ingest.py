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
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .store import (
    INGEST_STAGES,
    ConflictError,
    Store,
    StoreError,
    canonical_json,
    check_id,
    decimal_text,
    iso,
    sha256_bytes,
)

SOURCE = "alpaca_capture"
# "orders-by-id" pages hold one order object each (an old order read by id
# after it left both list queries); the others hold lists.
ORDER_LABELS = ("orders", "orders-open", "orders-by-id")
ACTIVITY_LABEL = "activities"
# A fill is the same fill when these agree; other activity fields
# (order_status, leaves_qty, ...) may describe the order at read time.
FILL_IDENTITY_FIELDS = ("id", "order_id", "symbol", "side", "qty", "price", "transaction_time")
_PLAIN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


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
    order_conflicts: int = 0
    skipped_fill_rows: list[dict] = field(default_factory=list)
    fill_gaps: list[dict] = field(default_factory=list)
    run_linked: bool = False
    from_stored_copies: bool = False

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
        if not isinstance(name, str) or not _PLAIN_NAME.match(name) or name == "manifest.json":
            raise StoreError(f"manifest lists an unexpected file {name!r}")
        try:
            data = (capture_dir / name).read_bytes()
        except FileNotFoundError:
            raise StoreError(f"{capture_dir / name} is listed in the manifest but missing") from None
        if sha256_bytes(data) != entry.get("sha256"):
            raise StoreError(f"{capture_dir / name} does not match the SHA-256 in the manifest; refusing to ingest")
        pages[name] = data
    return pages


def is_attributable(manifest: dict) -> bool:
    """Orders and fills can be filed under the account only when the capture proves it.

    The account must have been read at the start, re-read at the end as the
    same account, and the capture must not be an account mismatch. A capture
    whose final re-read failed is ``partial`` with attribution unconfirmed
    (HERMES-04a), so nothing from it is filed under an account.
    """
    account = manifest.get("account") or {}
    account_id = account.get("account_id")
    recheck = account.get("recheck") or {}
    return (bool(account_id) and manifest.get("status") != "account_mismatch"
            and account.get("binding") != "mismatch" and recheck.get("account_id") == account_id)


def _load_stored(store: Store, capture_id: str) -> tuple[dict, bytes, dict[str, bytes]]:
    """Manifest and pages from the store's own copies, each checked against its recorded hash."""
    stored: dict[str, bytes] = {}
    for row in store.conn.execute("SELECT name, stored_path, sha256 FROM originals WHERE source = ? AND source_ref = ?",
                                  (SOURCE, capture_id)):
        try:
            data = (store.state_dir / row["stored_path"]).read_bytes()
        except FileNotFoundError:
            raise StoreError(f"the store's copy {row['stored_path']} is missing; capture {capture_id} is damaged in "
                             f"the store (see `hermes-trading store trace capture:{capture_id}`)") from None
        if sha256_bytes(data) != row["sha256"]:
            raise StoreError(f"the store's copy {row['stored_path']} was modified; capture {capture_id} is damaged in "
                             f"the store (see `hermes-trading store trace capture:{capture_id}`)")
        stored[row["name"]] = data
    manifest_raw = stored.pop("manifest.json")
    return json.loads(manifest_raw), manifest_raw, stored


def ingest_capture(store: Store, capture_dir: Path, *, run_id: str | None = None) -> IngestReport:
    capture_dir = Path(capture_dir)
    capture_id = check_id(capture_dir.name, "capture directory name")
    row = store.conn.execute(
        "SELECT c.manifest_sha256, c.run_id, i.stage FROM captures c JOIN ingestions i USING (capture_id) "
        "WHERE capture_id = ?", (capture_id,)).fetchone()
    run_linked = False
    if row is None:
        manifest, manifest_raw = _load_manifest(capture_dir)
        if run_id is not None and store.conn.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone() is None:
            raise StoreError(f"no run {run_id}; start it first (hermes-trading store run start)")
        pages = _read_pages(capture_dir, manifest)
    else:
        # Registered before: work from the store's verified copies, so a
        # resume does not need the source directory any more.
        source_manifest = capture_dir / "manifest.json"
        if source_manifest.exists() and sha256_bytes(source_manifest.read_bytes()) != row["manifest_sha256"]:
            raise ConflictError(f"capture {capture_id} was ingested from a different manifest; refusing")
        manifest, manifest_raw, pages = _load_stored(store, capture_id)
        if run_id is not None and row["run_id"] != run_id:
            if row["run_id"] is not None:
                raise ConflictError(f"capture {capture_id} is already attached to run {row['run_id']}")
            linked = [link["id"] for link in store.links_of("capture", capture_id) if link["kind"] == "run"]
            if any(r != run_id for r in linked):
                raise ConflictError(f"capture {capture_id} is already linked to run {linked[0]}")
            # captures rows are immutable: record the late association as a link.
            run_linked = store.link(("run", run_id), ("capture", capture_id), created_by="ingest-capture --run-id",
                                    note="run given after the capture was first ingested")["created"]
    manifest_sha = sha256_bytes(manifest_raw)
    attributable = is_attributable(manifest)
    account_id = (manifest.get("account") or {}).get("account_id")
    report = IngestReport(capture_id=capture_id, outcome="ingested", attributable=attributable,
                          capture_status=manifest["status"], complete=bool(manifest.get("complete")),
                          run_linked=run_linked, from_stored_copies=row is not None)
    if row is not None:
        report.stage = row["stage"]
        report.outcome = "already_ingested" if row["stage"] == "done" else "resumed"
    pages_meta = {e["path"]: e for e in manifest["files"]}
    scope = (manifest["provider"], manifest["environment"], account_id)

    if report.stage != "done":
        if row is None:
            _register(store, manifest, manifest_raw, manifest_sha, pages, run_id, attributable)
        if attributable:
            with store.tx() as db:
                if _advance(store, db, capture_id, "orders"):
                    _ingest_orders(store, db, capture_id, scope, pages, pages_meta, report)
            with store.tx() as db:
                if _advance(store, db, capture_id, "fills"):
                    _ingest_fills(store, db, capture_id, scope, pages, pages_meta, report)
        with store.tx() as db:
            _advance(store, db, capture_id, "done")
        report.stage = "done"
    report.originals = len(pages) + 1
    if attributable:
        report.fill_gaps = store.fill_gaps(*scope, capture_id=capture_id)
    return report


def _advance(store: Store, db, capture_id: str, stage: str) -> bool:  # noqa: ANN001
    """Move the stage forward to *stage*; False when it is already there or past it.

    Called inside the transaction that does the stage's work, so the work
    and the stage commit together and a second process sees either both or
    neither.
    """
    current = db.execute("SELECT stage FROM ingestions WHERE capture_id = ?", (capture_id,)).fetchone()[0]
    if INGEST_STAGES.index(current) >= INGEST_STAGES.index(stage):
        return False
    db.execute("UPDATE ingestions SET stage = ?, updated_at = ? WHERE capture_id = ?",
               (stage, iso(store.now()), capture_id))
    return True


def _register(store: Store, manifest: dict, manifest_raw: bytes, manifest_sha: str,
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


def _pages_for(pages: dict[str, bytes], meta: dict[str, dict], labels: tuple[str, ...],
               parse_float=float) -> list[tuple[str, dict, list]]:  # noqa: ANN001
    out = []
    for name, data in pages.items():
        entry = meta[name]
        if entry.get("operation") not in labels:
            continue
        try:
            rows = json.loads(data, parse_float=parse_float)
        except ValueError:
            continue  # kept as an original; nothing to take from it
        if isinstance(rows, dict) and entry.get("operation") == "orders-by-id":
            rows = [rows]
        if isinstance(rows, list):
            out.append((name, entry, rows))
    # Oldest response first, so a later read of the same order wins.
    out.sort(key=lambda item: (_instant(item[1].get("received_at")), item[0]))
    return out


def _instant(value: object) -> datetime:
    """An ISO 8601 time as an aware datetime; unparseable values sort first."""
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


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
                # A leg read again at top level keeps the parent seen nested.
                known_parent = latest[oid][1] if oid in latest else None
                latest[oid] = (order, parent or known_parent, entry.get("received_at") or "", name)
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
            "SELECT last_observed_at, parent_order_id FROM orders "
            "WHERE provider = ? AND environment = ? AND account_id = ? AND order_id = ?",
            (provider, environment, account_id, oid)).fetchone()
        if current is not None and current["parent_order_id"]:
            if parent and parent != current["parent_order_id"]:
                store.record_conflict(db, "order_parent", f"{provider}/{environment}/{account_id}/{oid}",
                                      sha256_bytes(current["parent_order_id"].encode()), sha256_bytes(parent.encode()),
                                      capture_id)
                report.order_conflicts += 1
            values["parent_order_id"] = current["parent_order_id"]
        elif current is not None and parent:
            # The parent is a fact about the order, not its state: record it
            # even from a capture older than the one the row came from.
            db.execute("UPDATE orders SET parent_order_id = ? WHERE provider = ? AND environment = ? "
                       "AND account_id = ? AND order_id = ? AND parent_order_id IS NULL",
                       (parent, provider, environment, account_id, oid))
        if current is None:
            db.execute(
                "INSERT INTO orders (provider, environment, account_id, order_id, " + ", ".join(cols)
                + ", first_capture_id, last_capture_id, last_observed_at) VALUES ("
                + ", ".join("?" * (len(cols) + 7)) + ")",
                (provider, environment, account_id, oid, *values.values(), capture_id, capture_id, observed_at),
            )
            report.orders_advanced += 1
        elif _instant(observed_at) > _instant(current["last_observed_at"]):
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
    for name, _entry, rows in _pages_for(pages, meta, (ACTIVITY_LABEL,), parse_float=Decimal):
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
            identity = {k: row.get(k) for k in FILL_IDENTITY_FIELDS}
            identity.update(qty=qty, price=price)
            digest = sha256_bytes(canonical_json(identity).encode())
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
