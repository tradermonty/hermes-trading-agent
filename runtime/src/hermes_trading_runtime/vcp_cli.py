"""`hermes-trading vcp ...`: VCP shadow monitoring state (HERMES-07).

No keys, no broker, no market data request, no order. ``status`` says
whether the capability may run (it stays BLOCKED_UPSTREAM until the pinned
CTS revision ships ``vcp-intraday-entry``) and what the shadow store holds.
``deliver`` moves pending alerts into the local outbox or expires them;
``ack`` and ``stop`` record operator actions. Starting a monitor is not a
CLI command in this version: it needs the pinned judge, which is not there.

Exit codes: 0 done, 2 refused (bad input, unknown ID, wrong state).
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from . import cts
from .vcp.contract import check_availability
from .vcp.runner import LocalDelivery, ShadowRunner
from .vcp.settings import load_vcp_settings
from .vcp.shadow_store import STORE_FILE, ShadowStore, ShadowStoreError, store_dir


class VcpCliError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _store() -> ShadowStore:
    from .cli import _safe_state_dir  # local import: cli imports this module

    return ShadowStore(_safe_state_dir(), now=_now)


def _availability(profile_root: str | None):  # noqa: ANN202
    from .doctor import _cts_check, _lock_check, _profile_root
    from .market_data_settings import MarketDataConfigError, load_market_data_settings

    env = dict(os.environ)
    root = _profile_root(env, Path(profile_root) if profile_root else None)
    _, lock = _lock_check(root)
    _, checkout = _cts_check(env, lock, strict=False)
    try:
        feed = load_market_data_settings(env).configured
    except MarketDataConfigError:
        feed = False
    return check_availability(checkout, lock, load_vcp_settings(env), feed_configured=feed)


def _out(data: dict, as_json: bool, text: str) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str) if as_json else text)


def _runner(store: ShadowStore) -> ShadowRunner:
    # Outbox work needs neither the judge nor market data.
    return ShadowRunner(store=store, availability=None, evaluator=None, data=None,  # type: ignore[arg-type]
                        clock=_now, calendar=list)


def _cmd_status(args: argparse.Namespace) -> int:
    av = _availability(args.profile_root)
    from .cli import _safe_state_dir

    # Read only: status never creates the state directory or the store.
    exists = (store_dir(_safe_state_dir()) / STORE_FILE).is_file()
    store = _store() if exists else None
    try:
        active = store.sessions("ACTIVE") if store else []
        counts: dict[str, int] = {}
        for alert in store.alerts() if store else []:
            counts[alert["state"]] = counts.get(alert["state"], 0) + 1
    finally:
        if store:
            store.close()
    data = {**av.to_dict(), "active_sessions": [
        {k: s[k] for k in ("session_id", "symbol", "session_date", "plan_id", "cts_revision", "feed")} for s in active
    ], "alerts": counts, "orders": "never sent by this runtime"}
    lines = [f"vcp_intraday: {av.capability.value}", f"  {av.reason}",
             f"  active sessions {len(active)}; alerts {counts or 'none'}",
             "  shadow only: alerts are notification candidates, never orders"]
    _out(data, args.json, "\n".join(lines))
    return 0


def _cmd_deliver(args: argparse.Namespace) -> int:
    store = _store()
    try:
        runner = _runner(store)
        expired = runner.resume()["expired"]
        report = runner.deliver_pending(LocalDelivery(store.state_dir))
        report["expired"] += expired
    finally:
        store.close()
    _out(report, args.json, "local outbox: " + ", ".join(f"{k} {v}" for k, v in report.items()))
    return 0


def _cmd_ack(args: argparse.Namespace) -> int:
    store = _store()
    try:
        store.ack(args.event_id, by=args.by)
    except ValueError as exc:
        raise VcpCliError(str(exc)) from exc
    finally:
        store.close()
    _out({"event_id": args.event_id, "state": "ACKED"}, args.json, f"{args.event_id} acknowledged")
    return 0


def _cmd_stop(args: argparse.Namespace) -> int:
    store = _store()
    try:
        row = store.session(args.session_id)
        if row["state"] != "ACTIVE":
            raise VcpCliError(f"session {args.session_id} is already {row['state']}")
        store.end_session(args.session_id, f"operator: {args.reason}")
    except ShadowStoreError as exc:
        raise VcpCliError(str(exc)) from exc
    finally:
        store.close()
    _out({"session_id": args.session_id, "state": "ENDED"}, args.json, f"{args.session_id} stopped")
    return 0


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("vcp", help="VCP shadow monitoring: status and local outbox (never orders)")
    s = p.add_subparsers(dest="vcp_command", required=True)

    q = s.add_parser("status", help="is the capability available, and what is being watched")
    q.add_argument("--profile-root", help="profile with data/compatibility-lock.yaml (default: "
                                          "HERMES_TRADING_PROFILE_ROOT)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_status)

    q = s.add_parser("deliver", help="write pending alerts to <state>/outbox/vcp/, expire late ones")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_deliver)

    q = s.add_parser("ack", help="record that a delivered alert was seen")
    q.add_argument("event_id")
    q.add_argument("--by", required=True, help="who saw it")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_ack)

    q = s.add_parser("stop", help="end an active monitoring session")
    q.add_argument("session_id")
    q.add_argument("--reason", default="stopped by operator")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_stop)
