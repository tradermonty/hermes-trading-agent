"""Synthetic Alpaca captures in the HERMES-04a on-disk format, for store tests.

Only test-only data: fictional symbols and account ids.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

ACCOUNT_ID = "11111111-2222-3333-4444-555555555555"
OTHER_ACCOUNT_ID = "99999999-8888-7777-6666-555555555555"
ORDER_A = "aaaaaaaa-0000-0000-0000-000000000001"
ORDER_B = "aaaaaaaa-0000-0000-0000-000000000002"


def order(oid: str = ORDER_A, *, filled: str = "4", status: str = "partially_filled", qty: str = "10",
          symbol: str = "FICTA", client: str = "placed-in-alpaca-web-ui", legs: list | None = None) -> dict:
    return {"id": oid, "client_order_id": client, "symbol": symbol, "side": "buy", "qty": qty,
            "filled_qty": filled, "status": status, "submitted_at": "2026-12-01T15:00:00.000000Z", "legs": legs}


def fill(fid: str, *, order_id: str = ORDER_A, qty: str = "4", cum: str = "4", leaves: str = "6",
         price: str = "12.5", kind: str = "partial_fill", symbol: str = "FICTA", when: str = "2026-12-01T15:00:01Z") -> dict:
    return {"id": fid, "activity_type": "FILL", "type": kind, "symbol": symbol, "qty": qty, "cum_qty": cum,
            "leaves_qty": leaves, "side": "buy", "price": price, "transaction_time": when, "order_id": order_id}


DIVIDEND = {"id": "20261202000000000::d1", "activity_type": "DIV", "symbol": "FICTB", "net_amount": "0.10",
            "date": "2026-12-02"}


def make_capture(root: Path, capture_id: str, *, orders: list | None = None, activities: list | None = None,
                 open_orders: list | None = None, account_id: str | None = ACCOUNT_ID, status: str = "complete",
                 environment: str = "paper", received_at: str = "2026-12-06T16:00:01Z",
                 extra_files: dict[str, tuple[str, object]] | None = None, recheck: object = "same") -> Path:
    """Write a capture directory (raw pages + manifest) like run_capture does."""
    folder = root / capture_id
    folder.mkdir(parents=True)
    files = []

    def put(name: str, operation: str, body: object) -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        (folder / name).write_bytes(data)
        files.append({"path": name, "operation": operation, "page": 1, "sha256": hashlib.sha256(data).hexdigest(),
                      "bytes": len(data), "http_status": 200, "received_at": received_at,
                      "request_path": "/v2/x", "request_query": {}})

    put("account-001.json", "account", {"id": account_id or "unknown", "account_number": "PA3TEST00001"})
    if orders is not None:
        put("orders-001.json", "orders", orders)
    if open_orders is not None:
        put("orders-open-001.json", "orders-open", open_orders)
    if activities is not None:
        put("activities-001.json", "activities", activities)
    for name, (operation, body) in (extra_files or {}).items():
        put(name, operation, body)
    manifest = {
        "schema_version": 1, "capture_id": capture_id, "provider": "alpaca", "environment": environment,
        "endpoint": "https://paper-api.alpaca.markets", "access": "read",
        "started_at": received_at, "finished_at": received_at, "atomic_snapshot": False,
        "account": {"account_id": account_id, "account_number": "PA3TEST00001", "alias": "alpaca-paper-main",
                    "binding": "verified" if status != "account_mismatch" else "mismatch",
                    "recheck": {"account_id": account_id} if recheck == "same" else recheck},
        "operations": {}, "files": files, "complete": status == "complete", "status": status, "summary": {},
    }
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return folder


TICKET = """\
ticket_id: TKT-20261206-abc123
created_at: "2026-12-06T14:00:00Z"
status: {status}
approval:
  required: true
  approved: {approved}
{extra}candidate:
  ticker: FICTA
  direction: long
  setup: test-only setup
  thesis: test-only thesis
  invalidation: test-only invalidation
plan:
  entry: {{value: 12.5, basis: test}}
  stop: {{value: 11.0, basis: test}}
  target: {{value: null, basis: test}}
risk:
  risk_per_trade_pct: 0.5
  exposure_impact: test-only
  data_freshness: test-only
provenance:
  source_bundle: /trade-ticket
  source_session: null
  source_skills: []
  source_candidate_ref: FICTA-2026-12-06-TEST
"""


def ticket(status: str = "REVIEW_READY") -> bytes:
    approved = "true" if status == "APPROVED" else "false"
    extra = ""
    if status == "APPROVED":
        extra = ('  reviewer: operator\n  decided_at: "2026-12-06T15:00:00Z"\n'
                 "  confirmed: {ticker: FICTA, direction: long, entry: 12.5, stop: 11.0, risk_per_trade_pct: 0.5}\n")
    return TICKET.format(status=status, approved=approved, extra=extra).encode()
