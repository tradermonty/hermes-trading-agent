"""`hermes-trading` command line.

Exit codes: 0 success, 1 a check failed, 2 usage or configuration error.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from . import PACKAGE_NAME, __version__, doctor, example, market_calendar, market_settings, review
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
from .store import StoreError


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


def _print(data: dict, as_json: bool, text: str) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False) if as_json else text)


def _cmd_review_template(args: argparse.Namespace) -> int:
    draft = review.template_from_ticket(Path(args.from_ticket)) if args.from_ticket else review.template()
    header = (
        "# Decision record for `hermes-trading review record --file`.\n"
        "# decision: enter | wait | pass; evaluability: assessable | not_assessable | data_issue | expired\n"
        "# outcome.status: open | closed | not_taken | unknown. Times need a UTC offset.\n"
    )
    print(header + yaml.safe_dump(draft, sort_keys=False, allow_unicode=True), end="")
    return 0


def _cmd_review_record(args: argparse.Namespace) -> int:
    record = review.validate_record(review.load_record_file(args.file))
    saved = review.save_record(_safe_state_dir(), record)
    result = {"record_id": saved.record_id, "path": str(saved.path)}
    _print(result, args.json, f"recorded {saved.record_id}\n  {saved.path}")
    return 0


def _cmd_review_run(args: argparse.Namespace) -> int:
    result = review.run_review(
        _safe_state_dir(),
        args.record_id,
        root_cause=args.root_cause,
        lesson=args.lesson,
        applicable_when=args.applicable_when,
        start=args.start,
        proposed_by=args.proposed_by,
    )
    data = dict(result.data, saved_to=str(result.path), markdown=str(result.markdown_path))
    _print(data, args.json, review.render_review_markdown(result.data) + f"\nSaved to: {result.path}")
    return 0


def _cmd_review_summary(args: argparse.Namespace) -> int:
    summary = review.summarize(_safe_state_dir(), start=args.date_from, end=args.date_to)
    _print(summary, args.json, review.render_summary_text(summary))
    return 1 if summary["invalid_records"] else 0


def _cmd_review_rules_list(args: argparse.Namespace) -> int:
    rules = [r.to_dict() for r in review.load_rules(_safe_state_dir()).values()]
    text = "\n".join(f"{r['rule_id']}  {r['status']:<9} {r['proposed_by']:<6} {r['text']}" for r in rules)
    _print({"rules": rules}, args.json, text or "no rule candidates")
    return 0


def _cmd_review_rules_propose(args: argparse.Namespace) -> int:
    rule_id = review.propose_rule(_safe_state_dir(), text=args.text, proposed_by=args.proposed_by,
                                  source_review=None)
    _print({"rule_id": rule_id, "status": "proposed"}, args.json, f"proposed {rule_id}")
    return 0


def _confirm_on_terminal(rule_id: str, status: str, decided_by: str) -> None:
    """Ask the person at the terminal to type the rule id back.

    Refuses unattended runs where stdin is not a terminal (a scheduled job,
    most tool calls). A process that drives a pseudo-terminal can still pass
    it: this is a guard against unattended changes, not authentication.
    """
    if not sys.stdin.isatty():
        raise review.ReviewError(
            "review rules set needs a person at a terminal: stdin is not a terminal. "
            "Run it yourself in a shell."
        )
    print(f"{decided_by} sets {rule_id} to {status}. Type the rule id to confirm:", file=sys.stderr)
    try:
        typed = input().strip()
    except (EOFError, KeyboardInterrupt):
        raise review.ReviewError("no confirmation was typed; nothing changed") from None
    if typed != rule_id:
        raise review.ReviewError("confirmation did not match the rule id; nothing changed")


def _cmd_review_rules_set(args: argparse.Namespace) -> int:
    state_dir = _safe_state_dir()
    # Check the request before asking for confirmation, so a bad id or move
    # fails without a prompt.
    review.check_rule_transition(state_dir, args.rule_id, args.status, decided_by=args.decided_by)
    _confirm_on_terminal(args.rule_id, args.status, args.decided_by)
    rule = review.set_rule_status(state_dir, args.rule_id, args.status,
                                  decided_by=args.decided_by, note=args.note)
    note = ""
    if rule.status == "adopted":
        note = ("\nRecorded in Hermes only. To enforce it in pre-trade checks, activate it in the CTS "
                "approved-rule ledger (manage_approved_rules.py activate).")
    _print(rule.to_dict(), args.json, f"{rule.rule_id}: {rule.status}{note}")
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

    p = sub.add_parser("review", help="manual decision review; no API keys, broker or market data")
    review_sub = p.add_subparsers(dest="review_command", required=True)
    q = review_sub.add_parser("template", help="print a blank decision record, or a draft from a trade ticket")
    q.add_argument("--from-ticket", help="saved trade ticket (APPROVED, REJECTED or EXPIRED)")
    q.set_defaults(func=_cmd_review_template)
    q = review_sub.add_parser("record", help="save a decision record (write-once)")
    q.add_argument("--file", required=True, help="YAML/JSON record, or - for stdin")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_review_record)
    q = review_sub.add_parser("run", help="review one record and propose the next small experiment")
    q.add_argument("record_id")
    q.add_argument("--root-cause", required=True, choices=review.ROOT_CAUSES,
                   help="your classification of what drove the outcome")
    q.add_argument("--lesson", required=True)
    q.add_argument("--applicable-when", required=True,
                   help="condition, checkable at decision time, under which the experiment applies")
    q.add_argument("--start", required=True, help="first day of the 14-day window (YYYY-MM-DD, New York)")
    q.add_argument("--proposed-by", choices=review.PROPOSERS, required=True,
                   help="who drafted the rule candidate (use llm for a model draft)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_review_run)
    q = review_sub.add_parser("summary", help="recompute the denominators from saved records")
    q.add_argument("--from", dest="date_from", help="first decision_date (YYYY-MM-DD)")
    q.add_argument("--to", dest="date_to", help="last decision_date (YYYY-MM-DD)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_review_summary)
    q = review_sub.add_parser("rules", help="rule candidates: proposed, trial, adopted, rejected")
    rules_sub = q.add_subparsers(dest="rules_command", required=True)
    r = rules_sub.add_parser("list")
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=_cmd_review_rules_list)
    r = rules_sub.add_parser("propose", help="register a candidate; it starts as proposed")
    r.add_argument("--text", required=True)
    r.add_argument("--proposed-by", choices=review.PROPOSERS, required=True)
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=_cmd_review_rules_propose)
    r = rules_sub.add_parser("set", help="record a human decision about a candidate")
    r.add_argument("rule_id")
    r.add_argument("status", choices=("trial", "adopted", "rejected"))
    r.add_argument("--decided-by", required=True, help="the person who decided")
    r.add_argument("--note")
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=_cmd_review_rules_set)

    from . import alpaca_cli  # imports no SDK; alpaca-py loads only when a capture runs

    alpaca_cli.add_parser(sub)

    from . import store_cli

    store_cli.add_parser(sub)

    from . import memory_cli

    memory_cli.add_parser(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (PathConfigError, OSError, market_settings.MarketConfigError, review.ReviewError, _UsageError,
            StoreError, sqlite3.Error) as exc:
        # OSError covers NotADirectoryError, PermissionError
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
