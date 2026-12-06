"""`hermes-trading memory ...`: broker fills → trader-memory-core lifecycle (HERMES-05b).

Needs no broker keys and makes no broker request. ``apply`` and ``status``
read (and ``apply`` writes) the user's trader-memory-core thesis directory
through the pinned CTS CLI; ``plan`` and ``resolve`` touch only the store.

Exit codes: 0 done, 1 done but worth a look (held, unknown or rejected
calls; a status that is not ``matched``), 2 refused or stopped.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import memory_bridge as mb
from .memory_client import CtsMemoryClient, MemoryError_
from .store import Store, StoreError

MEMORY_DIR_ENV = "HERMES_TRADER_MEMORY_DIR"
CTS_ENV = "CLAUDE_TRADING_SKILLS_REPO"


def _open() -> Store:
    from .cli import _safe_state_dir  # local import: cli imports this module

    return Store(_safe_state_dir())


def _client(args: argparse.Namespace, *, required: bool) -> CtsMemoryClient | None:
    memory_dir = args.memory_dir or os.environ.get(MEMORY_DIR_ENV, "").strip()
    cts = os.environ.get(CTS_ENV, "").strip()
    if not memory_dir:
        if required:
            raise StoreError(f"--memory-dir (or {MEMORY_DIR_ENV}) is required: the trader-memory-core thesis directory")
        return None
    if not cts:
        raise StoreError(f"{CTS_ENV} is not set: the pinned claude-trading-skills checkout runs the lifecycle")
    path = Path(memory_dir).expanduser()
    if not path.is_dir():
        raise StoreError(f"memory dir {path} does not exist")
    return CtsMemoryClient(Path(cts).expanduser(), path, python=args.python or sys.executable)


def _print(data: dict, as_json: bool, lines: list[str]) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str) if as_json else "\n".join(lines))


def _cmd_plan(args: argparse.Namespace) -> int:
    with _open() as store:
        report = mb.plan(store)
    data = report.to_dict()
    lines = [f"memory calls derived: {len(report.created)} new, {report.already_known} already known, "
             f"{len(report.promoted)} now ready to send"]
    lines += [f"  new {key}" for key in report.created]
    lines.append(f"fills with no thesis link (not sent to memory): {len(report.unassigned)}")
    lines += [f"  {u['fill']} {u['symbol']} {u['side']} {u['qty']} @ {u['price']}" for u in report.unassigned]
    lines.append(f"held: {len(report.held)}")
    lines += [f"  {h['fill']}: {h['reason']}" for h in report.held]
    lines += [f"conflict {c['op']}: {c['error']}" for c in report.conflicts]
    lines.append("Nothing was sent to trader-memory-core; run `memory apply` to send ready calls.")
    _print(data, args.json, lines)
    return 1 if (report.held or report.conflicts) else 0


def _cmd_apply(args: argparse.Namespace) -> int:
    client = _client(args, required=True)
    with _open() as store:
        try:
            report = mb.apply(store, client)
        except MemoryError_ as exc:
            raise StoreError(str(exc)) from None
    data = report.to_dict()
    lines = [f"re-checked after a stop: {len(report.recovered)}"]
    lines += [f"  {r['op']} -> {r['state']}: {r['detail']}" for r in report.recovered]
    lines.append(f"applied: {len(report.applied)}")
    lines += [f"  {key}" for key in report.applied]
    for title, rows, field in (("rejected by trader-memory-core", report.rejected, "error"),
                               ("result unknown (not sent again; check, then `memory resolve`)", report.unknown, "detail"),
                               ("held", report.held, "reason")):
        lines.append(f"{title}: {len(rows)}")
        lines += [f"  {r['op']}: {r[field]}" for r in rows]
    _print(data, args.json, lines)
    return 1 if (report.rejected or report.unknown or report.held) else 0


def _cmd_status(args: argparse.Namespace) -> int:
    client = _client(args, required=False)
    with _open() as store:
        report = mb.status(store, client)
    lines = []
    for g in report["groups"]:
        lines.append(f"{g['scope']} {g['symbol']} thesis {', '.join(g['theses'])}: {g['status']}")
        lines.append(f"  broker {g.get('broker_qty', '?')} (capture {g['capture_id']}), memory "
                     f"{g.get('memory_qty', '?')}, attributed fills {g['attributed_fills_net_qty']}")
        lines += [f"  difference: {d}" for d in g["differences"]]
        lines += [f"  not verified: {r}" for r in g["unverified_because"]]
    for u in report["unmanaged_holdings"]:
        lines.append(f"{u['scope']} {u['symbol']}: broker {u['broker_qty']}, no managed thesis (reported, not reconciled)")
    lines.append(f"fills with no thesis link: {report['unassigned_fills']}")
    lines += [f"note: {n}" for n in report["notes"]]
    _print(report, args.json, lines)
    return 0 if report["groups"] and all(g["status"] == "matched" for g in report["groups"]) else 1


def _cmd_resolve(args: argparse.Namespace) -> int:
    with _open() as store:
        row = mb.resolve(store, args.op_key, applied=args.outcome == "applied", by=args.by, note=args.note)
    _print(row, args.json, [f"{row['op_key']}: {row['state']} ({row['detail']})"])
    return 0


def _cmd_drop(args: argparse.Namespace) -> int:
    with _open() as store:
        row = mb.drop(store, args.op_key, by=args.by, note=args.note)
    _print(row, args.json, [f"{row['op_key']}: {row['state']} ({row['detail']})"])
    return 0


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("memory", help="broker fills -> trader-memory-core lifecycle (no keys, no broker requests)")
    s = p.add_subparsers(dest="memory_command", required=True)

    def memory_args(q: argparse.ArgumentParser) -> None:
        q.add_argument("--memory-dir", help=f"trader-memory-core thesis directory (or {MEMORY_DIR_ENV})")
        q.add_argument("--python", help="interpreter for the CTS CLI (needs jsonschema); default: this one")

    q = s.add_parser("plan", help="derive lifecycle calls from linked fills; sends nothing; safe to repeat")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_plan)

    q = s.add_parser("apply", help="send ready calls to trader-memory-core; never re-sends an unknown result")
    memory_args(q)
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_apply)

    q = s.add_parser("status", help="broker vs memory vs fills per account and symbol")
    memory_args(q)
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_status)

    q = s.add_parser("resolve", help="settle an unknown or rejected call after checking memory by hand")
    q.add_argument("op_key")
    q.add_argument("--outcome", required=True, choices=("applied", "not-applied"))
    q.add_argument("--by", required=True, help="the person who checked memory")
    q.add_argument("--note")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_resolve)

    q = s.add_parser("drop", help="drop a call that was never sent (a wrong link or entry order)")
    q.add_argument("op_key")
    q.add_argument("--by", required=True, help="the person dropping it")
    q.add_argument("--note")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_drop)
