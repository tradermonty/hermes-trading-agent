"""`hermes-trading` command line.

Exit codes: 0 success, 1 a check failed, 2 usage or configuration error.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import PACKAGE_NAME, __version__, doctor, example, market_calendar, market_settings
from .paths import (
    PROFILE_ROOT_ENV,
    STATE_DIR_ENV,
    PathConfigError,
    expand_path,
    protected_roots,
    resolve_paths,
    state_dir_conflict,
)
from .state import init_state


def _cmd_version(args: argparse.Namespace) -> int:
    print(f"{PACKAGE_NAME} {__version__} (Python {sys.version.split()[0]})")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    report = doctor.run_doctor(
        dict(os.environ),
        profile_root=args.profile_root,
        network=args.network,
        strict=args.strict,
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(doctor.render_text(report))
    return report.exit_code


def _safe_state_dir() -> Path:
    """The configured state dir, refusing one inside a Hermes profile/home."""
    env = dict(os.environ)
    paths = resolve_paths(env)
    raw_root = (env.get(PROFILE_ROOT_ENV) or "").strip()
    root = expand_path(raw_root, env, PROFILE_ROOT_ENV) if raw_root else None
    conflict = state_dir_conflict(paths.state_dir, protected_roots(env, root))
    if conflict:
        raise PathConfigError(f"{STATE_DIR_ENV}: {conflict}")
    return paths.state_dir


def _cmd_example(args: argparse.Namespace) -> int:
    result = example.run_example()
    if args.save:
        state_dir = _safe_state_dir()
        init_state(state_dir)
        result["saved_to"] = str(example.save_example(result, state_dir / "examples"))
    print(json.dumps(result, indent=2) if args.json else example.render_text(result))
    return 0


def _cmd_state_init(args: argparse.Namespace) -> int:
    state_dir = _safe_state_dir()
    report = init_state(state_dir)
    print(f"state dir: {state_dir}")
    if report.created:
        print("created: " + ", ".join(report.created))
    else:
        print("nothing to create; existing files were left as they are")
    return 0


def _parse_at(raw: str | None) -> datetime:
    if raw is None:
        return datetime.now(timezone.utc)
    try:
        value = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise _UsageError(f"--at {raw!r} is not an ISO 8601 time") from exc
    if value.tzinfo is None:
        raise _UsageError(f"--at {raw!r} has no UTC offset; write e.g. 2026-03-09T06:00:00-07:00")
    if not 1900 <= value.year <= 9000:
        raise _UsageError(f"--at {raw!r} is outside the supported years 1900-9000")
    return value


class _UsageError(ValueError):
    pass


def _cmd_market_session(args: argparse.Namespace) -> int:
    settings = market_settings.load_market_settings(dict(os.environ))
    at = _parse_at(args.at)
    provider, why = market_settings.build_calendar_provider(settings)
    view = market_calendar.market_session(at, provider, unavailable=why)
    target = market_calendar.job_target(args.target.replace("-", "_"), view) if args.target else None
    display = ZoneInfo(settings.display_timezone)
    result = {
        "at": at.astimezone(timezone.utc).isoformat(),
        "at_display": at.astimezone(display).isoformat(),
        "display_timezone": settings.display_timezone,
        "session": view.to_dict(),
        "target": target.to_dict() if target else None,
    }
    if args.json:
        print(json.dumps(result, indent=2))
        return 0

    def show(dt: datetime) -> str:
        return dt.astimezone(display).strftime("%Y-%m-%d %H:%M %Z")

    lines = [
        f"at:            {show(at)} (market date {view.market_date}, America/New_York)",
        f"status:        {view.status}" + (f" ({view.reason})" if view.reason else ""),
        f"phase:         {view.phase}",
        f"calendar:      {view.provider}",
    ]
    if view.session:
        early = ", early close" if view.session.early_close else ""
        lines.append(f"today:         {show(view.session.open)} - {show(view.session.close)}{early}")
    if view.last_completed:
        lines.append(f"last close:    {view.last_completed.date} ({show(view.last_completed.close)})")
    if view.next_session:
        lines.append(f"next open:     {view.next_session.date} ({show(view.next_session.open)})")
    if target:
        lines.append(f"{args.target}: processing session {target.processing_session or '-'}, "
                     f"posture basis {target.posture_basis or '-'}"
                     + (f"; {target.note}" if target.note else ""))
    print("\n".join(lines))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hermes-trading", description=__doc__.splitlines()[0])
    parser.add_argument("--version", action="version", version=f"{PACKAGE_NAME} {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("version", help="print the runtime version")
    p.set_defaults(func=_cmd_version)

    p = sub.add_parser("doctor", help="key-free diagnosis of the install")
    p.add_argument("--profile-root", type=Path, help="installed profile or repo root (reads data/compatibility-lock.yaml)")
    p.add_argument("--network", action="store_true", help="also run connection checks for configured connections")
    p.add_argument("--strict", action="store_true", help="treat a CTS revision that differs from the pin as an error")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_doctor)

    p = sub.add_parser("example", help="synthetic journal example; no API keys")
    p.add_argument("--save", action="store_true", help="write the result under <state dir>/examples/")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_example)

    p = sub.add_parser("state", help="manage the profile-external state directory")
    state_sub = p.add_subparsers(dest="state_command", required=True)
    q = state_sub.add_parser("init", help="create the state layout; never overwrites")
    q.set_defaults(func=_cmd_state_init)

    p = sub.add_parser("market", help="US equity market calendar (America/New_York)")
    market_sub = p.add_subparsers(dest="market_command", required=True)
    q = market_sub.add_parser(
        "session",
        help="market state at a time; degraded when no calendar is configured",
    )
    q.add_argument("--at", help="ISO 8601 time with UTC offset (default: now)")
    q.add_argument("--target", choices=("before-open", "after-close"), help="also show which session a job of this kind works on")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_market_session)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (PathConfigError, OSError, market_settings.MarketConfigError, _UsageError) as exc:
        # OSError covers NotADirectoryError, PermissionError
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
