"""`hermes-trading alpaca ...`: read-only account captures and the CTS hand-off.

``capture`` reads the key pair from ``broker.credentials_file``. That file
belongs to the broker adapter's OS user (HERMES-02b), so run ``capture`` as
that user; run as the research user it reports ``not_configured`` and sends
nothing. ``normalize`` and ``reconcile`` need no keys.

Building the parser imports neither ``requests`` nor ``alpaca-py``, so every
other command works without the ``[alpaca]`` extra.

Exit codes: 0 complete / match, 1 anything else worth a look (partial,
failed, account mismatch, not configured, review required), 2 usage or
configuration error.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from .broker_config import BrokerConfigError, load_broker_settings

CTS_ENV = "CLAUDE_TRADING_SKILLS_REPO"
# adapters.alpaca.OBSERVE_OPERATIONS minus "account" (a test keeps them equal).
CAPTURE_OPERATIONS = ("positions", "orders", "activities", "calendar", "clock")


class _CliError(Exception):
    """Printed as ``error: ...`` with exit code 2."""


def _adapter():
    try:
        from .adapters import alpaca
        from .adapters.alpaca import cts_bridge
    except ImportError as exc:
        raise _CliError(
            f"the Alpaca adapter needs the [alpaca] extra (missing {exc.name or exc}); "
            "install hermes-trading-runtime[alpaca]"
        ) from None
    return alpaca, cts_bridge


def _mask(number: object) -> str:
    text = str(number or "")
    return f"...{text[-4:]}" if len(text) > 4 else "..."


def _render(result) -> str:  # noqa: ANN001 - adapters.alpaca.CaptureResult
    lines = [f"status: {result.status}", f"  {result.detail}"]
    m = result.manifest
    if result.capture_dir:
        lines.append(f"capture: {result.capture_dir}")
    if m:
        acct = m["account"]
        lines.append(
            f"account: {m['provider']} {m['environment']} number {_mask(acct.get('account_number'))} "
            f"alias {acct.get('alias') or '-'} binding {acct.get('binding') or '-'}"
        )
        lines.append(f"window: {m['started_at']} .. {m['finished_at']} (not an atomic snapshot)")
        for name, op in m["operations"].items():
            err = f"  [{op['error']['kind']}]" if op.get("error") else ""
            lines.append(f"  {name:<11} {op['status']:<9} records {op['records']} pages {op['pages']}{err}")
        by_id = (m["operations"].get("orders") or {}).get("by_id") or {}
        if by_id.get("store") == "unreadable":
            lines.append("store not readable by this user: older open orders tracked from the previous capture only")
        if by_id.get("skipped"):
            lines.append(f"older orders not read by id: {len(by_id['requested'])} ({by_id['skipped']}; next capture retries)")
        elif by_id.get("requested"):
            lines.append(
                f"older orders read by id: {len(by_id.get('read') or [])} of {len(by_id['requested'])}"
                + (f", {len(by_id['failed'])} failed (final state unknown)" if by_id.get("failed") else "")
            )
        summary = m.get("summary") or {}
        if summary.get("unresolved_orders"):
            lines.append(
                f"open or partially filled orders: {len(summary['unresolved_orders'])} (observed only; nothing was changed)"
            )
        if summary.get("unclassified_activities"):
            lines.append(f"unclassified activities kept in raw files: {len(summary['unclassified_activities'])}")
    lines.append("Read-only: no order, cancel or account change was sent.")
    return "\n".join(lines)


def _state_dir() -> Path:
    from .cli import _safe_state_dir  # local import: cli imports this module

    return _safe_state_dir()


def _credentials(alpaca, settings):  # noqa: ANN001, ANN202 - adapter module, BrokerSettings
    """(credentials or None, why there are none). Messages never contain values."""
    if settings.credentials_file is None:
        return None, "broker.credentials_file is not set; nothing was requested"
    try:
        return alpaca.load_credentials(settings.credentials_file), None
    except PermissionError:
        return None, (
            f"{settings.credentials_file} is not readable by uid {os.geteuid()}; "
            "run this as the broker adapter's user. Nothing was requested"
        )
    except FileNotFoundError:
        return None, f"{settings.credentials_file} does not exist; nothing was requested"
    except alpaca.CredentialsError as exc:
        raise _CliError(str(exc)) from None


def _capture(args: argparse.Namespace) -> int:
    alpaca, _ = _adapter()
    try:
        settings = load_broker_settings(dict(os.environ))
    except BrokerConfigError as exc:
        raise _CliError(f"broker settings: {exc}") from None
    try:
        options = alpaca.CaptureOptions(
            operations=tuple(args.operations or alpaca.CaptureOptions().operations),
            orders_days=args.orders_days,
            activities_days=args.activities_days,
        )
    except ValueError as exc:
        raise _CliError(str(exc)) from None
    from .state import init_state

    state_dir = _state_dir()
    init_state(state_dir)
    credentials, reason = _credentials(alpaca, settings)
    result = alpaca.run_capture(settings, credentials, state_dir, options=options)
    if reason and result.status == "not_configured":
        result.detail = reason
    if args.json:
        print(json.dumps({"status": result.status, "detail": result.detail,
                          "capture_dir": str(result.capture_dir) if result.capture_dir else None,
                          "manifest": result.manifest}, indent=2, default=str))
    else:
        print(_render(result))
    return 0 if result.status == "complete" else 1


def _capture_dir(raw: str) -> Path:
    path = Path(raw)
    if path.is_dir():
        return path
    candidate = _state_dir() / "raw" / "alpaca" / "captures" / raw
    if candidate.is_dir():
        return candidate
    raise _CliError(f"{raw}: no such capture (give a capture id or a capture directory)")


def _cts_root() -> Path:
    raw = os.environ.get(CTS_ENV, "").strip()
    if not raw:
        raise _CliError(f"{CTS_ENV} is not set; normalization and reconciliation use the CTS scripts")
    return Path(raw).expanduser()


def _normalize(args: argparse.Namespace) -> int:
    _, bridge = _adapter()
    try:
        output, provenance = bridge.normalize_positions(_capture_dir(args.capture), _cts_root())
    except bridge.CtsBridgeError as exc:
        raise _CliError(str(exc)) from None
    if args.json:
        print(json.dumps({"normalized": str(output), "provenance": provenance}, indent=2))
    else:
        print(f"normalized by CTS: {output}\n  as_of {provenance['as_of']}  account_scope {provenance['account_scope']}")
    return 0


def _reconcile(args: argparse.Namespace) -> int:
    _, bridge = _adapter()
    capture_dir = _capture_dir(args.capture)
    normalized = capture_dir / bridge.NORMALIZED_NAME
    if not normalized.is_file():
        raise _CliError(f"{normalized} not found; run `hermes-trading alpaca normalize` first")
    try:
        outcome = bridge.reconcile_positions(normalized, Path(args.memory), _cts_root(),
                                             output_dir=Path(args.output_dir) if args.output_dir else None)
    except bridge.CtsBridgeError as exc:
        raise _CliError(str(exc)) from None
    print(json.dumps(outcome.report, indent=2))
    return 0 if outcome.exit_code == 0 else 1


def _when(raw: str) -> datetime:
    """A date (midnight UTC) or an RFC 3339 time with an offset."""
    try:
        if len(raw) == 10:
            return datetime.combine(date.fromisoformat(raw), datetime.min.time(), tzinfo=timezone.utc)
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise argparse.ArgumentTypeError(f"{raw!r} is not YYYY-MM-DD or an RFC 3339 time") from None
    if value.tzinfo is None:
        raise argparse.ArgumentTypeError(f"{raw!r} has no UTC offset")
    return value


def _render_md(result) -> str:  # noqa: ANN001 - adapters.alpaca.MarketDataResult
    lines = [f"status: {result.status}", f"  {result.detail}"]
    m = result.manifest
    if result.capture_dir:
        lines.append(f"capture: {result.capture_dir}")
    if m:
        adj = m["adjustment"] if m.get("adjustment_applies") else "n/a"
        lines.append(f"provider {m['provider']}  feed {m['feed']} ({m['feed_profile']['coverage']})  "
                     f"adjustment {adj}  timeframe {m.get('timeframe') or '-'}")
        lines.append(f"  {m['feed_profile']['note']}")
        lines.append(f"pages {m['pages']}  window {m['started_at']} .. {m['finished_at']}")
        for sym, info in m.get("per_symbol", {}).items():
            fresh = m["delay"]["freshness"].get(sym)
            age = m["delay"]["observed_age_seconds"].get(sym)
            extra = f"  {fresh}, age {age}s" if fresh else ""
            lines.append(f"  {sym:<8} {info['records']} record(s) {info['first_t']} .. {info['last_t']}{extra}")
        if m.get("missing_symbols"):
            lines.append(f"no data returned for: {', '.join(m['missing_symbols'])} (not filled in)")
        if m.get("not_reached_symbols"):
            lines.append(f"not reached before the read stopped: {', '.join(m['not_reached_symbols'])}")
    lines.append("Read-only market data; account valuation prices are never used as bars.")
    return "\n".join(lines)


def _market_data(args: argparse.Namespace) -> int:
    alpaca, _ = _adapter()
    from .market_data_settings import MarketDataConfigError, load_market_data_settings
    from .state import init_state

    env = dict(os.environ)
    try:
        md = load_market_data_settings(env)
    except MarketDataConfigError as exc:
        raise _CliError(f"market_data settings: {exc}") from None
    try:
        settings = load_broker_settings(env)
    except BrokerConfigError as exc:
        raise _CliError(f"broker settings: {exc}") from None
    symbols = tuple(args.symbols) if args.md_command != "check" else (args.symbol,)
    try:
        if args.md_command == "bars":
            request = alpaca.MarketDataRequest(operation="bars", symbols=symbols, timeframe=args.timeframe,
                                               start=args.start, end=args.end, adjustment=args.adjustment,
                                               limit=args.limit)
        elif args.md_command == "latest":
            request = alpaca.MarketDataRequest(operation=f"latest_{args.kind}", symbols=symbols)
        else:
            request = alpaca.MarketDataRequest(operation="latest_bar", symbols=symbols)
    except ValueError as exc:
        raise _CliError(str(exc)) from None
    state_dir = _state_dir()
    init_state(state_dir)
    credentials, reason = (None, None) if md.feed is None else _credentials(alpaca, settings)
    if args.md_command == "check":
        result = alpaca.check_entitlement(md, credentials, state_dir, args.symbol,
                                          broker_environment=settings.environment)
    else:
        result = alpaca.run_market_data_capture(md, credentials, state_dir, request,
                                                broker_environment=settings.environment)
    if reason and result.status == "not_configured" and result.detail.startswith("no broker credentials"):
        result.detail = reason
    if args.json:
        print(json.dumps({"status": result.status, "detail": result.detail,
                          "capture_dir": str(result.capture_dir) if result.capture_dir else None,
                          "manifest": result.manifest, "records": result.records}, indent=2, default=str))
    else:
        print(_render_md(result))
    return 0 if result.status == "complete" else 1


def _guarded(func):
    def run(args: argparse.Namespace) -> int:
        try:
            return func(args)
        except _CliError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    return run


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("alpaca", help="read-only Alpaca account captures (no orders)")
    alpaca_sub = p.add_subparsers(dest="alpaca_command", required=True)
    q = alpaca_sub.add_parser("capture", help="read account, positions, orders, activities, calendar, clock")
    q.add_argument("--operations", nargs="+", choices=CAPTURE_OPERATIONS,
                   help="subset to read (account is always read)")
    q.add_argument("--orders-days", type=int, default=30, help="orders submitted in the last N days (default 30)")
    q.add_argument("--activities-days", type=int, default=30,
                   help="first capture only: activities of the last N days (later captures continue from a cursor)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_guarded(_capture))
    q = alpaca_sub.add_parser("normalize", help="run the CTS normalizer on a complete positions capture")
    q.add_argument("--capture", required=True, help="capture id or directory")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_guarded(_normalize))
    q = alpaca_sub.add_parser("reconcile", help="compare a normalized capture with a trader-memory snapshot (CTS)")
    q.add_argument("--capture", required=True, help="capture id or directory")
    q.add_argument("--memory", required=True, help="normalized trader-memory snapshot (CTS contract)")
    q.add_argument("--output-dir", help="write the CTS JSON and Markdown reports here")
    q.set_defaults(func=_guarded(_reconcile))

    md = alpaca_sub.add_parser("market-data", help="stock bars and latest quote/bar with the configured feed")
    md_sub = md.add_subparsers(dest="md_command", required=True)
    q = md_sub.add_parser("bars", help="historical bars (feed and adjustment are always explicit)")
    q.add_argument("--symbols", nargs="+", required=True)
    q.add_argument("--timeframe", required=True, help="e.g. 5Min, 1Hour, 1Day")
    q.add_argument("--start", type=_when, required=True, help="YYYY-MM-DD (UTC midnight) or RFC 3339")
    q.add_argument("--end", type=_when, help="YYYY-MM-DD (UTC midnight) or RFC 3339")
    q.add_argument("--adjustment", choices=("raw", "split", "dividend", "all"),
                   help="overrides market_data.adjustment for this request")
    q.add_argument("--limit", type=int, default=10000, help="bars per page (1..10000)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_guarded(_market_data))
    q = md_sub.add_parser("latest", help="latest quote or bar")
    q.add_argument("--kind", choices=("quote", "bar"), required=True)
    q.add_argument("--symbols", nargs="+", required=True)
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_guarded(_market_data))
    q = md_sub.add_parser("check", help="one latest-bar read to record whether this key may use the feed")
    q.add_argument("--symbol", default="SPY", help="symbol to read (default SPY)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_guarded(_market_data))
