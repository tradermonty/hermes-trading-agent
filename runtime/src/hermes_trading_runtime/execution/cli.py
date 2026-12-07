"""``hermes-trading-execution``: the execution component's operator commands.

``status`` shows whether execution is enabled, the account binding and every
limit, the stop mode, the shares the ledger attributes and the reservations.
``intents`` lists intents. Neither creates the ledger, takes the writer lock,
or contacts a broker.

``stop-mode`` shows the stop mode and its history; with ``--set`` an operator
listed in the policy changes it (HERMES-09c). Setting a mode takes the writer
lock and records the change; it contacts no broker, cancels no order and
closes no position.

This release has no command that prepares, sends or cancels an order.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone

from .ledger import LEDGER_FILE, STOP_MODES, ExecutionLedger, LedgerError
from .policy import ExecutionPolicyError, load_execution_policy
from .protection import ProtectionError, set_stop_mode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hermes-trading-execution",
        description="Optional Paper execution component (read-only commands in this release).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="policy, account binding, limits and reservations")
    intents = sub.add_parser("intents", help="list execution intents")
    intents.add_argument("--json", action="store_true", help="print JSON")
    stop = sub.add_parser(
        "stop-mode",
        help="show the stop mode; --set changes it (no order is cancelled, no position is closed)",
    )
    stop.add_argument("--set", dest="mode", choices=STOP_MODES, help="new stop mode")
    stop.add_argument("--by", help="operator listed in the execution policy (required with --set)")
    stop.add_argument("--reason", help="why (required with --set)")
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
        mode = ledger.stop_mode()
        print(f"stop mode: {mode['mode']} ({mode['reason']})")
        held = ledger.holdings()
        print("held shares (ledger): " + (", ".join(f"{s} {q}" for s, q in sorted(held.items())) or "none"))
    return 0


def _stop_mode(env: Mapping[str, str], mode: str | None, by: str | None, reason: str | None) -> int:
    state = load_execution_policy(env)
    if mode is None:
        if not (state.directory / LEDGER_FILE).is_file():
            print("stop mode: NORMAL (no ledger yet)")
            return 0
        with ExecutionLedger.open_reader(state.directory) as ledger:
            current = ledger.stop_mode()
            print(f"stop mode: {current['mode']} ({current['reason']})")
            for row in ledger.stop_mode_history():
                print(f"  {row['at']}  {row['mode']:<14} {row['set_by']}: {row['reason']}")
        return 0
    if not by or not reason:
        print("error: --set needs --by and --reason", file=sys.stderr)
        return 2
    with ExecutionLedger.open_writer(state.directory, state.policy) as ledger:
        current = set_stop_mode(ledger, state.policy, mode, by=by, reason=reason, now=datetime.now(timezone.utc))
    print(f"stop mode: {current['mode']} (set by {current['set_by']}). No order was cancelled and no position closed.")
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
        if args.command == "stop-mode":
            return _stop_mode(env, args.mode, args.by, args.reason)
        return _intents(env, args.json)
    except (ExecutionPolicyError, LedgerError, ProtectionError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
