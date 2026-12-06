#!/usr/bin/env python3
"""Test-only stand-in for a Hermes profile alias (`<alias> cron ...`).

Implements the subset of the Hermes v0.17.0 cron CLI that
cron-setup/create_cron_jobs.py uses: `cron list --all`, `cron create`,
`cron edit`. State lives in a jobs.json with the same top-level shape Hermes
writes (`{"jobs": [...], "updated_at": ...}`), at $FAKE_HERMES_JOBS.

Behaviour mirrored from an isolated Hermes v0.17.0 run (2026-12-06):
- `cron edit` keeps `enabled` / `state` / `paused_at` and keeps `deliver`
  unless `--deliver` is passed; `--skill` replaces the whole skill list.
- `cron list` without `--all` hides paused jobs.

`--version` prints `Hermes Agent v$FAKE_HERMES_VERSION` (default 0.17.0).

Failure injection: FAKE_HERMES_FAIL_ON="create:3" makes the 3rd `create`
call in this jobs directory exit 1 without writing (counter file next to
jobs.json). Every invocation is appended to calls.log next to jobs.json.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from pathlib import Path


def _jobs_path() -> Path:
    return Path(os.environ["FAKE_HERMES_JOBS"])


def _load() -> dict:
    path = _jobs_path()
    if not path.exists():
        return {"jobs": [], "updated_at": None}
    return json.loads(path.read_text(encoding="utf-8"))


def _save(data: dict) -> None:
    path = _jobs_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data["updated_at"] = "2026-12-06T00:00:00-08:00"
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _maybe_fail(verb: str) -> None:
    spec = os.environ.get("FAKE_HERMES_FAIL_ON", "")
    if not spec:
        return
    want_verb, _, nth = spec.partition(":")
    if want_verb != verb:
        return
    counter = _jobs_path().parent / f"{verb}.count"
    count = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(count))
    if count == int(nth):
        sys.stderr.write(f"fake hermes: injected failure on {verb} #{count}\n")
        sys.exit(1)


def _new_job(args: argparse.Namespace) -> dict:
    return {
        "id": secrets.token_hex(6),
        "name": args.name or "",
        "prompt": args.prompt or "",
        "skills": list(args.skills or []),
        "schedule": {"kind": "cron", "expr": args.schedule, "display": args.schedule},
        "schedule_display": args.schedule,
        "enabled": True,
        "state": "scheduled",
        "paused_at": None,
        "deliver": args.deliver or "local",
    }


def _list(show_all: bool) -> None:
    jobs = _load()["jobs"]
    shown = [j for j in jobs if show_all or j.get("enabled", True)]
    if not shown:
        print("No scheduled jobs.")
        return
    print("Scheduled Jobs\n")
    for job in shown:
        state = "active" if job.get("enabled", True) else job.get("state", "paused")
        print(f"  {job['id']} [{state}]")
        schedule = job.get("schedule") if isinstance(job.get("schedule"), dict) else {}
        print(f"    Name:      {job.get('name')}")
        print(f"    Schedule:  {schedule.get('expr') or schedule.get('display') or schedule}")
        print(f"    Deliver:   {job.get('deliver')}")
        print(f"    Skills:    {', '.join(job.get('skills') or [])}")
        print()


def main(argv: list[str]) -> int:
    log = _jobs_path().parent / "calls.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(argv) + "\n")

    if argv[:1] == ["--version"]:
        print(f"Hermes Agent v{os.environ.get('FAKE_HERMES_VERSION', '0.17.0')} (fake)")
        return 0
    if argv[:1] != ["cron"]:
        sys.stderr.write("fake hermes: only `cron` is implemented\n")
        return 2
    parser = argparse.ArgumentParser(prog="fake-hermes cron")
    sub = parser.add_subparsers(dest="verb", required=True)
    p_list = sub.add_parser("list")
    p_list.add_argument("--all", action="store_true")
    p_create = sub.add_parser("create")
    p_create.add_argument("schedule")
    p_create.add_argument("prompt", nargs="?")
    p_create.add_argument("--name")
    p_create.add_argument("--deliver")
    p_create.add_argument("--skill", dest="skills", action="append")
    p_edit = sub.add_parser("edit")
    p_edit.add_argument("job_id")
    p_edit.add_argument("--schedule")
    p_edit.add_argument("--prompt")
    p_edit.add_argument("--name")
    p_edit.add_argument("--deliver")
    p_edit.add_argument("--skill", dest="skills", action="append")
    args = parser.parse_args(argv[1:])

    if args.verb == "list":
        _list(args.all)
        return 0
    _maybe_fail(args.verb)
    data = _load()
    if args.verb == "create":
        job = _new_job(args)
        data["jobs"].append(job)
        _save(data)
        print(f"Created job: {job['id']}")
        return 0
    matches = [j for j in data["jobs"] if j["id"] == args.job_id]
    if not matches:
        sys.stderr.write(f"Job not found: {args.job_id}\n")
        return 1
    job = matches[0]
    if args.schedule is not None:
        job["schedule"] = {"kind": "cron", "expr": args.schedule, "display": args.schedule}
        job["schedule_display"] = args.schedule
    if args.prompt is not None:
        job["prompt"] = args.prompt
    if args.name is not None:
        job["name"] = args.name
    if args.deliver is not None:
        job["deliver"] = args.deliver
    if args.skills is not None:
        job["skills"] = list(args.skills)
    _save(data)
    print(f"Updated job: {job['id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
