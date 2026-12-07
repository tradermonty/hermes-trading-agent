"""``hermes-trading-execution``: read-only view of the execution component.

``status`` shows whether execution is enabled, the account binding and every
limit, and the ledger's reservations. ``intents`` lists intents. Neither
creates the ledger, takes the writer lock, or contacts a broker. This
release has no command that prepares or sends an order.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence

from .ledger import LEDGER_FILE, ExecutionLedger, LedgerError
from .policy import ExecutionPolicyError, load_execution_policy


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hermes-trading-execution",
        description="Optional Paper execution component (read-only commands in this release).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="policy, account binding, limits and reservations")
    intents = sub.add_parser("intents", help="list execution intents")
    intents.add_argument("--json", action="store_true", help="print JSON")
    return parser


def _status(env: Mapping[str, str]) -> int:
    state = load_execution_policy(env)
    print(f"execution dir: {state.directory}")
    if not state.enabled:
        print(f"execution: disabled ({state.reason})")
        return 0
    policy = state.policy
    print(f"execution: enabled ({state.reason})")
    print(f"policy sha256: {policy.sha256}")
    alias = f" ({policy.account_alias})" if policy.account_alias else ""
    print(f"account: {policy.provider} {policy.environment} {policy.account_id}{alias}")
    print(f"strategy: {policy.strategy}; instruments: {policy.instruments}")
    print(f"authorized operators: {', '.join(policy.authorized_operators)}")
    for name, value in policy.limits.as_text().items():
        print(f"  {name}: {value}")
    if not (state.directory / LEDGER_FILE).is_file():
        print("ledger: no ledger yet")
        return 0
    with ExecutionLedger.open_reader(state.directory) as ledger:
        binding = ledger.binding() or {}
        print(f"ledger: bound to {binding.get('account_id')} / {binding.get('strategy')}")
        counts: dict[str, int] = {}
        for row in ledger.intents():
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        print(f"intents: {counts or 'none'}; reserved notional: {ledger.reserved_notional()}")
    return 0


def _intents(env: Mapping[str, str], as_json: bool) -> int:
    state = load_execution_policy(env)
    if not (state.directory / LEDGER_FILE).is_file():
        print("no ledger yet")
        return 0
    with ExecutionLedger.open_reader(state.directory) as ledger:
        rows = ledger.intents()
    if as_json:
        print(json.dumps(rows, indent=2))
        return 0
    for row in rows:
        print(
            f"{row['intent_id']}  {row['status']:<14} {row['symbol']:<6} {row['side']} {row['quantity']} "
            f"@ {row['limit_price']}  {row['client_order_id']}"
        )
    return 0


def main(argv: Sequence[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    env = dict(os.environ) if env is None else env
    try:
        if args.command == "status":
            return _status(env)
        return _intents(env, args.json)
    except (ExecutionPolicyError, LedgerError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
