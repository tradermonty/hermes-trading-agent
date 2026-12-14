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
    if args.scenario == "week":
        from . import example_week

        if args.save:
            raise _UsageError("--save is for the journal example; use --workdir DIR to keep the week's files")
        try:
            week = example_week.run_in_temp(Path(args.workdir) if args.workdir else None)
        except example_week.ExampleError as exc:
            raise _UsageError(str(exc)) from exc
        print(json.dumps(week, indent=2, ensure_ascii=False) if args.json else example_week.render(week), end=""
              if not args.json else "\n")
        return 0 if week["ok"] else 1
    if args.workdir:
        raise _UsageError("--workdir is for `example week`")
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


def _cmd_review_quick(args: argparse.Namespace) -> int:
    from . import review_quick

    # Resolve the state dir and the ticket first, so a bad setting or an
    # undecided ticket fails before any question is asked.
    state_dir = _safe_state_dir()
    ticket_draft = review.template_from_ticket(Path(args.from_ticket)) if args.from_ticket else None
    draft = review_quick.new_draft(today=review_quick.today_in_new_york(), ticket_draft=ticket_draft)

    def say(text: str) -> None:
        print(text, file=sys.stderr)

    def ask(prompt: str) -> str:
        print(prompt, end="", file=sys.stderr, flush=True)
        line = sys.stdin.readline()
        if not line:
            raise EOFError
        return line.rstrip("\n")

    say("Guided decision record. Enter keeps the value in [brackets]; '-' clears an optional field. "
        "Nothing is saved until you confirm.")
    try:
        record = review_quick.run_quick(draft, ask, say)
    except review_quick.Cancelled:
        say("cancelled; nothing saved")
        return 1
    if record is None:
        say("cancelled; nothing saved")
        return 1
    saved = review.save_record(state_dir, record)
    result = {"record_id": saved.record_id, "path": str(saved.path), "decision": record["decision"]}
    _print(result, args.json, f"recorded {saved.record_id} ({record['decision']})\n  {saved.path}\n"
                              "  counted by `hermes-trading review summary`")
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


def _cmd_review_link(args: argparse.Namespace) -> int:
    from . import review_broker

    targets = [(kind, value) for kind, value in (("order", args.order), ("fill", args.fill),
                                                  ("ticket", args.ticket)) if value]
    if len(targets) != 1:
        raise _UsageError("give exactly one of --order, --fill or --ticket")
    kind, ident = targets[0]
    result = review_broker.link_record(_safe_state_dir(), args.record_id, kind, ident,
                                       linked_by=args.by, note=args.note)
    word = "linked" if result["created"] else "already linked"
    _print(result, args.json, f"{word}: {args.record_id} <-> {kind} {ident} ({result['link_id']})")
    return 0


def _cmd_review_unlink(args: argparse.Namespace) -> int:
    from . import review_broker

    row = review_broker.unlink(_safe_state_dir(), args.link_id, by=args.by, note=args.note)
    _print(row, args.json, f"retracted {args.link_id}")
    return 0


def _cmd_review_broker_summary(args: argparse.Namespace) -> int:
    from . import review_broker

    summary = review_broker.broker_summary(_safe_state_dir(), start=args.date_from, end=args.date_to)
    _print(summary, args.json, review_broker.render_broker_summary_text(summary))
    return 1 if summary["invalid_records"] else 0


def _cmd_review_weekly(args: argparse.Namespace) -> int:
    from . import weekly_investment

    if args.portfolio and args.mode == "trade":
        raise _UsageError("--portfolio is for --mode investment or both")
    if args.mode == "investment" and not args.portfolio:
        raise _UsageError("--mode investment needs --portfolio FILE")
    if args.mode == "investment" and (args.evidence or args.record):
        raise _UsageError("--evidence and --record are for --mode trade or both")
    # The investment view reads only the portfolio file (and the goals file for --goal).
    if args.mode == "investment" and not args.goal:
        try:  # the goals file, when there is one, checks a goal_id named in the portfolio file
            state_dir = _safe_state_dir()
        except PathConfigError:
            state_dir = Path(os.devnull)
    else:
        state_dir = _safe_state_dir()
    data = weekly_investment.weekly_review_report(
        state_dir, args.mode, args.date_from, args.date_to, as_of=args.as_of,
        portfolio_file=Path(args.portfolio) if args.portfolio else None,
        evidence_file=Path(args.evidence) if args.evidence else None, record_ids=args.record or None,
        goal_ids=args.goal or None)
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True))
    else:
        print(weekly_investment.render_markdown(data), end="")
    trade = data if data["mode"] == "trade" else data.get("trade")
    return 1 if trade and trade["invalid_records"] else 0


def _cmd_review_lab_check(args: argparse.Namespace) -> int:
    from . import lab_handoff

    try:
        data = lab_handoff.load(Path(args.file))
    except lab_handoff.UnreadableHandoff as exc:
        raise _UsageError(str(exc)) from exc
    except lab_handoff.LabHandoffError as exc:
        if args.json:
            print(json.dumps({"valid": False, "problems": exc.problems}, indent=2, ensure_ascii=False))
        else:
            print(f"{args.file}: not a valid {lab_handoff.FORMAT} handoff", file=sys.stderr)
            for problem in exc.problems:
                print(f"- {problem}", file=sys.stderr)
        return 1
    view = lab_handoff.preview(data, Path(args.file).name)
    if args.json:
        print(json.dumps({"valid": True, **view}, indent=2, ensure_ascii=False))
    else:
        print(lab_handoff.render(view), end="")
    return 0


def _cmd_goal_list(args: argparse.Namespace) -> int:
    from . import goals, review

    state_dir = _safe_state_dir()
    defs = goals.load_goals(state_dir)
    records = review._all_records(state_dir)[0]
    goal_of = goals.record_goals(state_dir, records)
    counts = goals.breakdown(goal_of, goal_of)
    data = {"goals_file": str(goals.goals_path(state_dir)), "configured": defs is not None,
            "goals": list((defs or {}).values()), "current_records": counts}
    lines = [f"Goals file: {data['goals_file']}" + ("" if defs is not None else " (none; every record is unclassified)")]
    for g in data["goals"]:
        lines.append(f"- {g['goal_id']}: {g['name']} [{g['status']}"
                     + (f" {g['retired_on']}" if g["retired_on"] else "") + "]"
                     + "".join(f"; {k} {g[k]}" for k in ("kind", "cadence") if g[k])
                     + f"; current records {counts['by_goal'].get(g['goal_id'], 0)}")
    lines.append(f"Unclassified current records: {counts['unclassified']} of {counts['total']}")
    _print(data, args.json, "\n".join(lines))
    return 0


def _cmd_goal_link(args: argparse.Namespace) -> int:
    from . import goals

    event = goals.link(_safe_state_dir(), args.record_id, None if args.unlink else args.goal_id, by=args.by,
                       note=args.note)
    _print(event, args.json, f"{event['event']}: {event['record_id']}"
                             + (f" (current record {event['applies_to']})" if event["applies_to"] != event["record_id"]
                                else "")
                             + f" -> {event['goal_id'] or 'unclassified'} "
                             f"(by {event['by']}; the record itself is unchanged)")
    return 0


def _confirm_followup(followup_id: str, action: str, by: str) -> None:
    """Same guard as `review rules set`: a person at a terminal types the id back."""
    if not sys.stdin.isatty():
        raise review.ReviewError(f"review followup {action} needs a person at a terminal: stdin is not a terminal. "
                                 "Run it yourself in a shell.")
    print(f"{by} will {action} {followup_id}. Type the follow-up id to confirm:", file=sys.stderr)
    try:
        typed = input().strip()
    except (EOFError, KeyboardInterrupt):
        raise review.ReviewError("no confirmation was typed; nothing changed") from None
    if typed != followup_id:
        raise review.ReviewError("confirmation did not match the follow-up id; nothing changed")


def _cmd_review_followup(args: argparse.Namespace) -> int:
    from . import followups

    state_dir = _safe_state_dir()
    if args.action == "import":
        if not args.target:
            raise _UsageError("review followup import needs a saved `review weekly --json` report")
        data = followups.import_report(state_dir, Path(args.target), by=args.by, due=args.due)
        text = (f"{data['review_id']}: opened {len(data['opened'])}, already open {len(data['already_open'])} "
                f"(due {data['due']})")
    elif args.action == "list":
        data = followups.listing(state_dir, args.on or followups.today_new_york(), review_type=args.type,
                                 goal_id=args.goal, include_closed=args.all)
        text = followups.render(data).rstrip("\n")
    else:
        if not args.target:
            raise _UsageError(f"review followup {args.action} needs a follow-up id")
        # Validate first so a bad request fails before the prompt.
        followups.check_action(state_dir, args.target, args.action, by=args.by, due=args.due)
        _confirm_followup(args.target, args.action, args.by)
        data = followups.act(state_dir, args.target, args.action, by=args.by, note=args.note, due=args.due)
        text = f"{data['followup_id']}: {data['state']}, due {data['due']} (history kept)"
    _print(data, args.json, text)
    return 0


def _cmd_review_handoffs(args: argparse.Namespace) -> int:
    from . import review_broker

    state_dir = _safe_state_dir()
    out = Path(args.out) if args.out else review_broker.default_export_dir(state_dir) / "handoffs"
    manifest = review_broker.export_handoffs(state_dir, out, start=args.date_from, end=args.date_to)
    lines = [f"hand-off files (not run by Hermes): {manifest['folder']}"]
    lines += [f"  {item['kind']}: {item['path']}" for item in manifest["files"]] or ["  nothing to hand off"]
    lines += [f"  skipped: {item['reason']}" for item in manifest["skipped"]]
    lines.append(manifest["learning_note"])
    if manifest["invalid_records"]:
        lines.append(f"WARNING: {len(manifest['invalid_records'])} record(s) failed the integrity check and were left out")
    _print(manifest, args.json, "\n".join(lines))
    return 1 if manifest["invalid_records"] else 0


def _cmd_review_share_export(args: argparse.Namespace) -> int:
    from . import review_broker

    state_dir = _safe_state_dir()
    out = Path(args.out) if args.out else review_broker.default_share_path(state_dir)
    result = review_broker.export_share_candidates(state_dir, out, start=args.date_from, end=args.date_to)
    _print(result, args.json, f"wrote {result['cases']} case(s) to {result['path']} (local only, nothing posted; "
                              "read every case before sharing it)")
    if result["invalid_records"]:
        print(f"WARNING: {len(result['invalid_records'])} record(s) failed the integrity check and were left out",
              file=sys.stderr)
        return 1
    return 0


def _parse_at(raw: str | None, flag: str = "--at") -> datetime:
    if raw is None:
        return datetime.now(timezone.utc)
    try:
        value = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise _UsageError(f"{flag} {raw!r} is not an ISO 8601 time") from exc
    if value.tzinfo is None:
        raise _UsageError(f"{flag} {raw!r} has no UTC offset; write e.g. 2026-03-09T06:00:00-07:00")
    if not 1900 <= value.year <= 9000:
        raise _UsageError(f"{flag} {raw!r} is outside the supported years 1900-9000")
    return value


class _UsageError(ValueError):
    pass


def _cmd_portfolio_check(args: argparse.Namespace) -> int:
    from . import portfolio_check

    if not 0 < args.max_age_hours <= 24 * 366:  # also rejects nan and inf
        raise _UsageError("--max-age-hours must be above 0 and at most one year")
    when = _parse_at(args.as_of, "--as-of") if args.as_of else None
    snapshot = (portfolio_check.load_snapshot(Path(args.snapshot)) if args.snapshot
                else portfolio_check.load_capture(Path(args.capture)))
    data = portfolio_check.check(snapshot, cap_pct=args.cap_pct, as_of=when, max_age_hours=args.max_age_hours)
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True))
    else:
        print(portfolio_check.render_markdown(data), end="")
    return 0


def _cmd_market_job(args: argparse.Namespace) -> int:
    from . import schedule_job

    run_at = _parse_at(args.run_at, "--run-at") if args.run_at else None
    scheduled = _parse_at(args.scheduled, "--scheduled") if args.scheduled else None
    try:
        data = schedule_job.job_anchor(dict(os.environ), args.preset, root=args.profile_root, run_at=run_at,
                                       scheduled=scheduled)
    except schedule_job.JobError as exc:
        raise _UsageError(str(exc)) from exc
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
    else:
        print(schedule_job.render(data), end="")
    return 0


def _cmd_status_today(args: argparse.Namespace) -> int:
    from . import schedule_job, status_today

    at = _parse_at(args.at) if args.at else None
    try:
        data = status_today.status_today(dict(os.environ), root=args.profile_root, at=at,
                                         jobs_file=args.jobs_file, alias=args.alias)
    except schedule_job.JobError as exc:
        raise _UsageError(str(exc)) from exc
    if args.json:
        print(json.dumps(data, indent=2, sort_keys=True))
    else:
        print(status_today.render(data), end="")
    return 0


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

    p = sub.add_parser("example", help="synthetic journal example, or `example week`: an offline first week; "
                                       "no API keys")
    p.add_argument("scenario", nargs="?", choices=("week",), help="week: run the public CLI over a synthetic week "
                                                                  "in a temporary directory")
    p.add_argument("--workdir", help="week: keep the files in this directory (reruns add nothing)")
    p.add_argument("--save", action="store_true", help="write the result under <state dir>/examples/")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_example)

    p = sub.add_parser("state", help="manage the profile-external state directory")
    state_sub = p.add_subparsers(dest="state_command", required=True)
    q = state_sub.add_parser("init", help="create the state layout; never overwrites")
    q.set_defaults(func=_cmd_state_init)

    p = sub.add_parser("status", help="read-only health of the scheduled research jobs")
    status_sub = p.add_subparsers(dest="status_command", required=True)
    q = status_sub.add_parser("today", help="are today's morning and evening briefs usable? (read `overall`; exit 0)")
    q.add_argument("--at", help="check time, ISO 8601 with offset (default: now)")
    q.add_argument("--profile-root", type=Path, help="installed profile or repo root (reads data/schedule-presets.yaml)")
    q.add_argument("--jobs-file", type=Path, help="Hermes cron jobs.json (default <profile root>/cron/jobs.json)")
    q.add_argument("--alias", default="<profile>", help="profile command shown in the next diagnostic command")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_status_today)
    p = sub.add_parser("goal", help="local review goals: long-term and swing purposes kept apart (issue #30)")
    goal_sub = p.add_subparsers(dest="goal_command", required=True)
    q = goal_sub.add_parser("list", help="show goals from <state>/goals/goals.yaml and records per goal")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_goal_list)
    q = goal_sub.add_parser("link", help="link a decision record to a goal (append-only; the record is unchanged)")
    q.add_argument("record_id")
    q.add_argument("goal_id")
    q.add_argument("--by", required=True, help="the person classifying the record")
    q.add_argument("--note")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_goal_link, unlink=False)
    q = goal_sub.add_parser("unlink", help="make a record unclassified again (append-only)")
    q.add_argument("record_id")
    q.add_argument("--by", required=True, help="the person classifying the record")
    q.add_argument("--note")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_goal_link, unlink=True, goal_id=None)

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
    q = market_sub.add_parser(
        "job",
        help="the session a scheduled pre-market or after-close job works on (read `status`; exit 0 also when "
             "degraded or withheld)",
    )
    q.add_argument("preset", help="preset slug, e.g. pre-market-routine or after-close-review")
    q.add_argument("--run-at", help="when the job actually runs, ISO 8601 with offset (default: now)")
    q.add_argument("--scheduled", help="the job's scheduled time, when known; overrides the derived one")
    q.add_argument("--profile-root", type=Path, help="installed profile or repo root (reads data/schedule-presets.yaml)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_market_job)

    p = sub.add_parser("review", help="manual decision review; no API keys, broker or market data")
    review_sub = p.add_subparsers(dest="review_command", required=True)
    q = review_sub.add_parser("template", help="print a blank decision record, or a draft from a trade ticket")
    q.add_argument("--from-ticket", help="saved trade ticket (APPROVED, REJECTED or EXPIRED)")
    q.set_defaults(func=_cmd_review_template)
    q = review_sub.add_parser("record", help="save a decision record (write-once)")
    q.add_argument("--file", required=True, help="YAML/JSON record, or - for stdin")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_review_record)
    q = review_sub.add_parser("quick", help="answer questions to save one enter, wait or pass record")
    q.add_argument("--from-ticket", help="start from a saved trade ticket (APPROVED, REJECTED or EXPIRED)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_review_quick)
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
    q = review_sub.add_parser("link", help="link a decision record to a broker order, fill or trade ticket")
    q.add_argument("record_id")
    q.add_argument("--order", help="broker order id (or provider/environment/account_id/order_id)")
    q.add_argument("--fill", help="broker fill id (or provider/environment/account_id/fill_id)")
    q.add_argument("--ticket", help="trade ticket id saved in the store")
    q.add_argument("--by", required=True, help="who says these belong together")
    q.add_argument("--note")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_review_link)
    q = review_sub.add_parser("unlink", help="retract a record link (kept in the store as retracted)")
    q.add_argument("link_id")
    q.add_argument("--by", required=True)
    q.add_argument("--note")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_review_unlink)
    q = review_sub.add_parser("broker-summary",
                              help="denominators with linked broker fills, each fill counted once")
    q.add_argument("--from", dest="date_from", help="first decision_date (YYYY-MM-DD)")
    q.add_argument("--to", dest="date_to", help="last decision_date (YYYY-MM-DD)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_review_broker_summary)
    q = review_sub.add_parser("weekly", help="weekly review: decisions, executions and outcomes kept apart")
    q.add_argument("--mode", choices=("trade", "investment", "both"), default="trade")
    q.add_argument("--portfolio", help="YAML with long-term holdings, targets, cash, contributions, dividends "
                                       "(investment and both modes)")
    q.add_argument("--from", dest="date_from", required=True, help="first New York date (YYYY-MM-DD), included")
    q.add_argument("--to", dest="date_to", required=True, help="last New York date (YYYY-MM-DD), included")
    q.add_argument("--as-of", help="report time, ISO 8601 with UTC offset (default: now); captures after it do not "
                                      "count as coverage, and inputs saved after it are listed")
    q.add_argument("--evidence", help="YAML with plan adherence, close dates or planned entries per record")
    q.add_argument("--record", action="append", help="review only this record id (repeatable)")
    q.add_argument("--goal", action="append", help="review only records linked to this goal (repeatable); "
                                                   "the portfolio file must name it in goal_id")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_review_weekly)
    q = review_sub.add_parser("lab-check", help="check and preview a TraderMonty Lab experiment handoff (simulation; "
                                                "reads one file, uploads nothing)")
    q.add_argument("--file", required=True, help="Lab handoff JSON (tradermonty-lab-handoff/v1)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_review_lab_check)
    q = review_sub.add_parser("followup", help="personal follow-up questions carried between weekly reviews "
                                               "(not rule candidates)")
    q.add_argument("action", choices=("import", "list", "complete", "defer", "withdraw"))
    q.add_argument("target", nargs="?", help="import: a saved `review weekly --json` report; "
                                             "complete/defer/withdraw: a follow-up id")
    q.add_argument("--by", help="the person deciding (import, complete, defer, withdraw)")
    q.add_argument("--due", help="due date YYYY-MM-DD (import: default period end + 7 days; defer: required, later)")
    q.add_argument("--note")
    q.add_argument("--on", help="list: date to compare due dates with (default: today in New York)")
    q.add_argument("--type", choices=("trade", "investment"), help="list: only this review type")
    q.add_argument("--goal", help="list: only this goal id")
    q.add_argument("--all", action="store_true", help="list: include completed and withdrawn questions")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_review_followup)
    q = review_sub.add_parser("handoffs", help="write CTS coach / replay / rule-experiment input files; runs nothing")
    q.add_argument("--out", help="parent folder (default: <state>/reviews/exports/handoffs)")
    q.add_argument("--from", dest="date_from")
    q.add_argument("--to", dest="date_to")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_review_handoffs)
    q = review_sub.add_parser("share-export",
                              help="write de-identified decision cases to a local file; posts nothing")
    q.add_argument("--out", help="new file (default: <state>/reviews/exports/share-*.json)")
    q.add_argument("--from", dest="date_from")
    q.add_argument("--to", dest="date_to")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_review_share_export)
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

    p = sub.add_parser("portfolio", help="read-only checks of a saved portfolio snapshot")
    portfolio_sub = p.add_subparsers(dest="portfolio_command", required=True)
    q = portfolio_sub.add_parser("check", help="position weight vs equity against a cap (long-only, USD)")
    source = q.add_mutually_exclusive_group(required=True)
    source.add_argument("--snapshot", help="single-account snapshot JSON (synthetic or exported)")
    source.add_argument("--capture", help="finished Alpaca capture directory (raw/alpaca/captures/<id>)")
    q.add_argument("--cap-pct", help="maximum position weight in percent of equity; omit to show weights only")
    q.add_argument("--as-of", help="check time, ISO 8601 with UTC offset (default: now); used for staleness")
    q.add_argument("--max-age-hours", type=float, default=24.0, help="data older than this is stale (default 24)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=_cmd_portfolio_check)

    from . import alpaca_cli  # imports no SDK; alpaca-py loads only when a capture runs

    alpaca_cli.add_parser(sub)

    from . import store_cli

    store_cli.add_parser(sub)

    from . import memory_cli

    memory_cli.add_parser(sub)

    from . import vcp_cli

    vcp_cli.add_parser(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    from .vcp.settings import VcpConfigError
    from .vcp.shadow_store import ShadowStoreError
    from .vcp_cli import VcpCliError

    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (PathConfigError, OSError, market_settings.MarketConfigError, review.ReviewError, _UsageError,
            StoreError, sqlite3.Error, VcpCliError, VcpConfigError, ShadowStoreError) as exc:
        # OSError covers NotADirectoryError, PermissionError
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
