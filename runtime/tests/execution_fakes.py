"""Test-only helpers for the execution component (HERMES-09a).

Nothing here talks to a broker. ``FakeOrderSender`` records the ledger as it
stands at the moment of the send call, so tests can prove the intent and its
client_order_id were committed before anything left the process.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import yaml

from hermes_trading_runtime.execution.gate import (
    AccountView,
    EntryContext,
    EntryRequest,
    ExecutionAuthorization,
    Quote,
    Reconciliation,
)

NOW = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)  # 10:00 New York
ACCOUNT_ID = "PA-TEST-0001"

LIMITS = {
    "max_order_notional": "2000",
    "max_reserved_notional": "5000",
    "max_quantity": 500,
    "max_open_positions": 3,
    "max_new_entries_per_day": 2,
    "min_equity": "20000",
    "max_account_age_seconds": 60,
    "max_reconciliation_age_seconds": 300,
    "max_quote_age_seconds": 15,
    "max_limit_above_ask_bps": 25,
    "max_gate_report_age_minutes": 60,
    "authorization_ttl_minutes": 30,
    "max_daily_loss": "1500",
    "max_gross_exposure": "30000",
    "protective_stop_bps": 500,
    "max_limit_below_bid_bps": 50,
}


def policy_doc(**overrides) -> dict:
    doc = {
        "version": 1,
        "enabled": True,
        "environment": "paper",
        "account": {"provider": "alpaca", "account_id": ACCOUNT_ID, "account_alias": "alpaca-paper-main"},
        "strategy": "manual_swing",
        "instruments": "us_equity_long",
        "authorized_operators": ["operator-a"],
        "limits": dict(LIMITS),
    }
    doc.update(overrides)
    return doc


def write_policy(execution_dir: Path, doc: dict | None = None) -> Path:
    execution_dir.mkdir(parents=True, exist_ok=True)
    path = execution_dir / "policy.yaml"
    path.write_text(yaml.safe_dump(policy_doc() if doc is None else doc, sort_keys=False))
    path.chmod(0o600)
    return path


def authorization(**overrides) -> ExecutionAuthorization:
    values = {
        "authorized_by": "operator-a",
        "authorized_at": NOW - timedelta(minutes=1),
        "request_id": "req-1",
        "symbol": "AAPL",
        "side": "buy",
        "quantity": 10,
        "limit_price": Decimal("100.10"),
    }
    values.update(overrides)
    return ExecutionAuthorization(**values)


def request(**overrides) -> EntryRequest:
    auth = overrides.pop("authorization", "default")
    values = {
        "request_id": "req-1",
        "strategy": "manual_swing",
        "symbol": "AAPL",
        "side": "buy",
        "quantity": 10,
        "limit_price": Decimal("100.10"),
        "research_ticket_id": None,
    }
    values.update(overrides)
    if auth == "default":
        auth = authorization(
            request_id=values["request_id"],
            symbol=values["symbol"],
            side=values["side"],
            quantity=values["quantity"],
            limit_price=values["limit_price"],
        )
    return EntryRequest(authorization=auth, **values)


def discipline_report(symbol: str = "AAPL", decision: str = "GO", **overrides) -> dict:
    report = {
        "schema_version": "1.0",
        "generated_at": (NOW - timedelta(minutes=5)).isoformat(),
        "as_of": (NOW - timedelta(minutes=5)).isoformat(),
        "overall_decision": decision,
        "candidate_results": [
            {"symbol": symbol, "order_intent": "ENTRY_READY", "actionable": True, "decision": decision, "reasons": []}
        ],
    }
    report.update(overrides)
    return report


def circuit_report(recommendation: str = "TRADING_ALLOWED", **overrides) -> dict:
    report = {
        "schema_version": "1.0",
        "generated_at": (NOW - timedelta(minutes=5)).isoformat(),
        "as_of_date": "2026-12-07",
        "recommendation": recommendation,
        "data_quality": "OK",
        "metrics": {"theses_scanned": 4},
    }
    report.update(overrides)
    return report


def context(**overrides) -> EntryContext:
    account = overrides.pop("account", None) or AccountView(
        provider="alpaca",
        environment="paper",
        account_id=ACCOUNT_ID,
        status="ACTIVE",
        trading_blocked=False,
        equity=Decimal("50000"),
        buying_power=Decimal("40000"),
        positions={},
        open_order_symbols=frozenset(),
        observed_at=NOW - timedelta(seconds=10),
        last_equity=Decimal("50200"),
        market_values={},
    )
    values = {
        "account": account,
        "reconciliation": Reconciliation(
            account_id=ACCOUNT_ID, complete=True, attributed=True, checked_at=NOW - timedelta(minutes=2)
        ),
        "quote": Quote(symbol="AAPL", bid=Decimal("100.00"), ask=Decimal("100.05"), as_of=NOW - timedelta(seconds=3)),
        "discipline_gate": discipline_report(),
        "circuit_breaker": circuit_report(),
    }
    values.update(overrides)
    return EntryContext(**values)


class SendFailed(Exception):
    pass


class FakeOrderSender:
    """Accepts orders without a network. ``fail`` raises instead of answering."""

    def __init__(self, ledger_path: Path | None = None, fail: Exception | None = None):
        self.ledger_path = ledger_path
        self.fail = fail
        self.sent = []
        self.ledger_rows_at_send = []

    def submit_order(self, order):  # noqa: ANN001
        if self.ledger_path is not None:
            # A separate connection sees only committed data.
            conn = sqlite3.connect(self.ledger_path)
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT intent_id, client_order_id, status FROM intents WHERE client_order_id = ?",
                (order.client_order_id,),
            ).fetchone()
            conn.close()
            self.ledger_rows_at_send.append(dict(row) if row else None)
        self.sent.append(order)
        if self.fail is not None:
            raise self.fail
        return f"broker-{len(self.sent)}"
