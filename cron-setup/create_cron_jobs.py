#!/usr/bin/env python3
"""Sync the Hermes cron jobs defined in data/schedule-presets.yaml (HERMES-03a).

This script is the single entry point for cron jobs. It is invoked by
`cron-setup/create_cron_jobs.sh` (a thin wrapper) and reads the schedule,
job name, prompt file, skill list and preset version from the YAML preset
file rather than hard-coding them in shell.

Diff sync, not create-every-time:

- Reads the profile's registered jobs from Hermes' `cron/jobs.json`
  (read-only; the CLI `cron list` does not show prompts) and checks that the
  job ids match `<alias> cron list --all` before changing anything.
- A job is managed when the last line of its prompt is the ownership marker
  `hermes-trading-agent managed job: package=... profile=... preset=...
  preset_version=... cts_revision=... prompt_sha256=...`. Per preset the
  plan is `noop` (identical), `update` (`cron edit` with name, schedule,
  prompt and skills), or `create` (`cron create`).
- A job from before HERMES-03a has no marker. It is adopted (`cron edit`, same
  id) only when exactly one unmarked job has the preset's name and its prompt
  starts with the same line as the preset prompt. Anything less certain is a
  `conflict`: reported, left unchanged, never deleted, and no second job is
  created next to it.
- Never removes, pauses or resumes a job. Unmanaged jobs are untouched.
  Updates keep the job's paused state and its delivery target;
  `HERMES_CRON_DELIVER` applies to new jobs only.
- Safe to re-run after a failure part way: jobs already synced carry the
  marker and are not created again.

Operator-facing behaviour:

- Warns (stderr) when the host's IANA timezone differs from the preset
  timezone, since Hermes v0.14.0 has no per-job `--tz` flag and the cron
  expression fires in the host OS local timezone. The warning is
  non-interactive — the script continues regardless. See
  docs/03-hermes-compatibility-notes.md.
- `HERMES_TRADING_TIMEZONE` is intentionally NOT consulted for the
  scheduler comparison above (per the project docs it is a report-body
  label only and has no effect on the scheduler). It IS consulted for
  expanding `{{TIMEZONE}}` in prompt bodies — see
  `_resolve_report_timezone()`. Override priority for the report label:
  shell env > `<repo-root>/.env` > `data/schedule-presets.yaml:timezone`
  > literal `America/Los_Angeles`.
- `--dry-run` prints the plan and the Hermes CLI invocations and changes
  nothing. `--no-create` only updates existing jobs. `--only <preset>`
  limits the sync.

Exits:
- 0 on success.
- 1 on a configuration error (preset file, lock file, unknown `--only`,
  `$HERMES_PROFILE_CMD` not on PATH).
- 2 if PyYAML is not installed.
- 3 when at least one preset was left unsynced because its jobs are
  ambiguous (the other presets were still synced).
- 4 when jobs.json is unreadable, has an unexpected shape, or does not
  match `cron list --all`. Nothing is changed.
- 5 when a Hermes CLI call fails. Re-run to resume.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.stderr.write(
        "ERROR: PyYAML is required for cron-setup/create_cron_jobs.py. "
        "Install with: python3 -m pip install pyyaml\n"
    )
    sys.exit(2)

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError as exc:  # pragma: no cover - Python <3.9
    sys.stderr.write(f"ERROR: zoneinfo is required (Python 3.9+): {exc}\n")
    sys.exit(2)


ROOT = Path(__file__).resolve().parent.parent
PRESET_FILE = ROOT / "data" / "schedule-presets.yaml"
LOCK_FILE = ROOT / "data" / "compatibility-lock.yaml"
ENV_FILE = ROOT / ".env"
COMPAT_DOC = "docs/03-hermes-compatibility-notes.md"
REPORT_TZ_FALLBACK = "America/Los_Angeles"
PROMPT_TIMEZONE_TOKEN = "{{TIMEZONE}}"


def _emit_warning(lines: list[str]) -> None:
    """Write a multi-line WARNING block to stderr."""
    sys.stderr.write("WARNING: " + lines[0] + "\n")
    for line in lines[1:]:
        sys.stderr.write("         " + line + "\n")


def _zoneinfo_or_none(name: str) -> ZoneInfo | None:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _resolve_host_zone() -> str | None:
    """Return the host IANA zone name, or None when unknown.

    Resolution order:
    1. `TZ` env var when set — accept any string `ZoneInfo` can resolve
       (slash optional). If `ZoneInfo(TZ)` raises, the host zone is
       unknown; do NOT fall through to /etc/localtime (that would mask
       a deliberately bad `TZ`).
    2. `TZ` env var unset — inspect /etc/localtime:
       - Try `os.readlink` first (target is typically un-versioned).
       - Fall back to `Path.resolve()` if it is a regular file.
       - Take everything after the last `/zoneinfo/` segment as the
         IANA name and confirm via `ZoneInfo`.
    3. Otherwise unknown.
    """
    tz_env = os.environ.get("TZ")
    if tz_env is not None:
        return tz_env if _zoneinfo_or_none(tz_env) is not None else None

    localtime = Path("/etc/localtime")
    if not localtime.exists():
        return None

    candidates: list[str] = []
    try:
        candidates.append(os.readlink(localtime))
    except OSError:
        pass
    try:
        candidates.append(str(localtime.resolve()))
    except OSError:
        pass

    for raw in candidates:
        marker = "/zoneinfo/"
        idx = raw.rfind(marker)
        if idx == -1:
            continue
        name = raw[idx + len(marker):]
        if _zoneinfo_or_none(name) is not None:
            return name
    return None


def check_host_timezone(expected_zone: str) -> None:
    """Emit a stderr WARNING when host IANA zone differs from `expected_zone`.

    Does not raise or exit — operator-visible feedback only.
    """
    if _zoneinfo_or_none(expected_zone) is None:
        _emit_warning([
            f"preset timezone '{expected_zone}' is not a recognised IANA zone.",
            "Cron will still be created using the host's local time.",
            f"See {COMPAT_DOC} for context.",
        ])
        return

    host_zone = _resolve_host_zone()
    if host_zone is None:
        _emit_warning([
            "could not verify the host IANA timezone.",
            f"Preset expects '{expected_zone}'; cron expressions will fire "
            "in whatever local time this host actually uses.",
            "Confirm the host TZ before relying on the schedule.",
            f"See {COMPAT_DOC} for context.",
        ])
        return

    if host_zone == expected_zone:
        return

    # Best-effort: also report whether today's UTC offsets happen to
    # match, since a same-offset mismatch (Phoenix vs LA in summer) is the
    # most surprising case.
    now = datetime.now()
    host_offset = now.astimezone(ZoneInfo(host_zone)).utcoffset()
    expected_offset = now.astimezone(ZoneInfo(expected_zone)).utcoffset()
    offset_note = (
        "same UTC offset today, but DST rules differ"
        if host_offset == expected_offset
        else "different UTC offset"
    )
    _emit_warning([
        f"host timezone '{host_zone}' differs from preset timezone "
        f"'{expected_zone}' ({offset_note}).",
        "Hermes v0.14.0 has no per-job --tz flag; cron expressions fire "
        "in the host local timezone.",
        "Either set the host to the preset timezone, or rewrite the cron "
        "expressions in data/schedule-presets.yaml for your host.",
        f"See {COMPAT_DOC} for context.",
    ])


def _read_env_file_value(
    key: str,
    env_path: Path | None = None,
) -> str | None:
    """Minimal stdlib `.env` parser: `KEY=VALUE` per line, `#` comment,
    optional matching surrounding quotes. Returns the value for `key`
    or `None` if the file is missing or the key is absent.

    `env_path=None` resolves to the module-level `ENV_FILE` at call
    time (not at function-definition time), so tests can
    `monkeypatch.setattr(mod, "ENV_FILE", tmp_env)` and the new value
    is honored without re-importing the module.
    """
    if env_path is None:
        env_path = ENV_FILE
    if not env_path.is_file():
        return None
    try:
        text = env_path.read_text(encoding="utf-8")
    except OSError:
        return None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        if k.strip() != key:
            continue
        value = v.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        return value
    return None


def _resolve_report_timezone(
    preset_timezone: str,
    env_path: Path | None = None,
) -> str:
    """Resolve the timezone used to expand `{{TIMEZONE}}` in prompt bodies.

    Priority (highest wins):
    1. Shell env `HERMES_TRADING_TIMEZONE` (non-empty).
    2. `<repo-root>/.env` HERMES_TRADING_TIMEZONE (non-empty).
       `env_path` is threaded for unit tests; default is module-level
       `ENV_FILE`.
    3. `preset_timezone` from data/schedule-presets.yaml.
    4. Literal fallback `America/Los_Angeles` with a one-shot WARNING.

    This routine is INTENTIONALLY separate from `check_host_timezone()`:
    only report-label expansion reads `HERMES_TRADING_TIMEZONE`; the
    scheduler comparison keeps ignoring it (the v0.1.2 separation).
    """
    env_value = os.environ.get("HERMES_TRADING_TIMEZONE", "").strip()
    if env_value:
        return env_value
    file_value = (_read_env_file_value("HERMES_TRADING_TIMEZONE", env_path) or "").strip()
    if file_value:
        return file_value
    if preset_timezone:
        return preset_timezone
    sys.stderr.write(
        "WARNING: no HERMES_TRADING_TIMEZONE (shell env or .env), no preset "
        f"timezone; falling back to {REPORT_TZ_FALLBACK} for report label.\n"
    )
    return REPORT_TZ_FALLBACK


def _expand_prompt_template(body: str, report_timezone: str) -> str:
    return body.replace(PROMPT_TIMEZONE_TOKEN, report_timezone)




# --- presets and the ownership record -------------------------------------------

PACKAGE_ID = "hermes-trading-agent"
MARKER_PREFIX = f"{PACKAGE_ID} managed job: "
MARKER_FIELDS = ("package", "profile", "preset", "preset_version", "cts_revision", "prompt_sha256")
REQUIRED_PRESET_FIELDS = ("version", "name", "schedule", "prompt_file", "skills")

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_CONFLICT = 3
EXIT_STATE = 4
EXIT_CLI = 5


class SyncError(Exception):
    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


def load_presets(path: Path | None = None) -> tuple[str, dict[str, dict]]:
    """Return (expected_timezone, ordered_presets_dict)."""
    path = path or PRESET_FILE
    if not path.exists():
        raise SyncError(f"preset file missing: {path}", EXIT_CONFIG)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    timezone = data.get("timezone")
    presets = data.get("presets") or {}
    if not isinstance(timezone, str) or not timezone:
        raise SyncError(f"top-level 'timezone' missing in {path}", EXIT_CONFIG)
    if not presets:
        raise SyncError(f"no presets defined in {path}", EXIT_CONFIG)
    for slug, preset in presets.items():
        missing = [k for k in REQUIRED_PRESET_FIELDS if k not in preset]
        if missing:
            raise SyncError(f"preset {slug} missing fields: {missing}", EXIT_CONFIG)
        version = preset["version"]
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise SyncError(f"preset {slug}: version must be an integer >= 1", EXIT_CONFIG)
    return timezone, presets


def load_cts_revision(path: Path | None = None) -> str:
    path = path or LOCK_FILE
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        revision = data["claude_trading_skills"]["revision"]
    except (OSError, KeyError, TypeError) as exc:
        raise SyncError(f"cannot read the CTS revision from {path}: {exc}", EXIT_CONFIG) from exc
    if not isinstance(revision, str) or not revision:
        raise SyncError(f"empty CTS revision in {path}", EXIT_CONFIG)
    return revision


def build_marker(profile: str, slug: str, version: int, cts_revision: str, body: str) -> str:
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    values = {
        "package": PACKAGE_ID,
        "profile": profile,
        "preset": slug,
        "preset_version": str(version),
        "cts_revision": cts_revision,
        "prompt_sha256": digest,
    }
    return MARKER_PREFIX + " ".join(f"{k}={values[k]}" for k in MARKER_FIELDS)


def parse_marker(prompt: str) -> dict[str, str] | None:
    """Return the ownership fields from the prompt's last line, or None."""
    lines = prompt.rstrip("\n").splitlines()
    if not lines or not lines[-1].startswith(MARKER_PREFIX):
        return None
    fields: dict[str, str] = {}
    for part in lines[-1][len(MARKER_PREFIX):].split():
        key, sep, value = part.partition("=")
        if not sep:
            return None
        fields[key] = value
    if fields.get("package") != PACKAGE_ID or any(k not in fields for k in MARKER_FIELDS):
        return None
    return fields


@dataclass(frozen=True)
class DesiredJob:
    slug: str
    name: str
    schedule: str
    skills: tuple[str, ...]
    prompt: str
    first_line: str


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def desired_job(slug: str, preset: dict, profile: str, report_timezone: str, cts_revision: str) -> DesiredJob:
    prompt_path = Path(preset["prompt_file"])
    if not prompt_path.is_absolute():
        prompt_path = ROOT / prompt_path
    raw = prompt_path.read_text(encoding="utf-8")
    body = _expand_prompt_template(raw, report_timezone).rstrip("\n")
    marker = build_marker(profile, slug, preset["version"], cts_revision, body)
    return DesiredJob(
        slug=slug,
        name=preset["name"],
        schedule=preset["schedule"],
        skills=tuple(preset["skills"]),
        prompt=f"{body}\n\n{marker}",
        first_line=_first_line(raw),
    )


# --- reading the registered jobs ---------------------------------------------------

_LIST_ID = re.compile(r"^\s+([0-9a-f]{12}) \[")


@dataclass(frozen=True)
class Job:
    id: str
    name: str
    prompt: str
    schedule: str
    skills: tuple[str, ...]
    deliver: str | None
    paused: bool
    marker: dict[str, str] | None


def default_jobs_file(profile: str) -> Path:
    home = os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")
    return Path(home) / "profiles" / profile / "cron" / "jobs.json"


def read_jobs_file(path: Path) -> list[Job]:
    """Parse Hermes' jobs.json read-only. Any unexpected shape is fatal:
    planning against a misread file could re-create or rewrite jobs."""
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SyncError(f"cannot read {path}: {exc}", EXIT_STATE) from exc
    raw_jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(raw_jobs, list):
        raise SyncError(f"{path}: expected an object with a 'jobs' list", EXIT_STATE)
    jobs: list[Job] = []
    for index, raw in enumerate(raw_jobs):
        try:
            schedule = raw["schedule"]
            expr = schedule["expr"] if isinstance(schedule, dict) else None
            fields = (raw["id"], raw["name"], raw["prompt"], expr)
            if not all(isinstance(v, str) for v in fields) or not isinstance(raw["skills"], list):
                raise TypeError("id/name/prompt/schedule.expr must be strings, skills a list")
            enabled = raw["enabled"]
            if not isinstance(enabled, bool):
                raise TypeError("enabled must be a boolean")
        except (KeyError, TypeError) as exc:
            raise SyncError(f"{path}: job #{index} has an unsupported shape ({exc})", EXIT_STATE) from exc
        jobs.append(Job(
            id=raw["id"],
            name=raw["name"],
            prompt=raw["prompt"],
            schedule=expr,
            skills=tuple(raw["skills"]),
            deliver=raw.get("deliver"),
            paused=not enabled,
            marker=parse_marker(raw["prompt"]),
        ))
    return jobs


def cli_job_ids(profile_cmd: str) -> set[str]:
    """Job ids the Hermes CLI reports, paused ones included (`--all`)."""
    try:
        result = subprocess.run(
            [profile_cmd, "cron", "list", "--all"], capture_output=True, text=True, check=False
        )
    except OSError as exc:
        raise SyncError(f"cannot run {profile_cmd} cron list --all: {exc}", EXIT_CLI) from exc
    if result.returncode != 0:
        raise SyncError(
            f"{profile_cmd} cron list --all failed (exit {result.returncode}): {result.stderr.strip()}",
            EXIT_CLI,
        )
    return {m.group(1) for line in result.stdout.splitlines() if (m := _LIST_ID.match(line))}


# --- planning ----------------------------------------------------------------------


@dataclass
class Action:
    kind: str  # create | update | adopt | noop | conflict | skip-create
    desired: DesiredJob
    job: Job | None = None
    changes: tuple[str, ...] = ()
    reason: str = ""
    command: list[str] = field(default_factory=list)


def _differences(job: Job, want: DesiredJob) -> tuple[str, ...]:
    diff = []
    if job.name != want.name:
        diff.append("name")
    if job.schedule != want.schedule:
        diff.append("schedule")
    if job.skills != want.skills:
        diff.append("skills")
    if job.prompt.rstrip("\n") != want.prompt:
        diff.append("prompt")
    return tuple(diff)


def _edit_command(profile_cmd: str, job_id: str, want: DesiredJob) -> list[str]:
    # No --deliver: the operator's delivery target is kept. `cron edit`
    # leaves the paused state alone (verified against Hermes v0.17.0).
    cmd = [profile_cmd, "cron", "edit", job_id, "--name", want.name,
           "--schedule", want.schedule, "--prompt", want.prompt]
    for skill in want.skills:
        cmd.extend(["--skill", skill])
    return cmd


def _create_command(profile_cmd: str, deliver: str, want: DesiredJob) -> list[str]:
    cmd = [profile_cmd, "cron", "create", want.schedule, want.prompt,
           "--name", want.name, "--deliver", deliver]
    for skill in want.skills:
        cmd.extend(["--skill", skill])
    return cmd


def plan(
    desired: list[DesiredJob],
    jobs: list[Job],
    profile: str,
    profile_cmd: str,
    deliver: str,
    allow_create: bool,
) -> list[Action]:
    actions: list[Action] = []
    for want in desired:
        owned = [j for j in jobs if j.marker and j.marker["profile"] == profile and j.marker["preset"] == want.slug]
        if len(owned) > 1:
            ids = ", ".join(j.id for j in owned)
            actions.append(Action("conflict", want, reason=f"{len(owned)} jobs carry this preset's marker ({ids}); keep one and remove the others by hand"))
            continue
        if owned:
            job = owned[0]
            changes = _differences(job, want)
            if not changes:
                actions.append(Action("noop", want, job))
            else:
                actions.append(Action("update", want, job, changes, command=_edit_command(profile_cmd, job.id, want)))
            continue

        same_name = [j for j in jobs if j.marker is None and j.name == want.name]
        if len(same_name) > 1:
            ids = ", ".join(j.id for j in same_name)
            actions.append(Action("conflict", want, reason=f"{len(same_name)} unmanaged jobs are named '{want.name}' ({ids}); none adopted, none removed"))
            continue
        if same_name:
            job = same_name[0]
            if _first_line(job.prompt) != want.first_line:
                actions.append(Action("conflict", want, job, reason=f"unmanaged job {job.id} has this name but an unrecognised prompt; left as is"))
                continue
            actions.append(Action("adopt", want, job, _differences(job, want), command=_edit_command(profile_cmd, job.id, want)))
            continue

        if not allow_create:
            actions.append(Action("skip-create", want, reason="--no-create"))
            continue
        actions.append(Action("create", want, command=_create_command(profile_cmd, deliver, want)))
    return actions


def orphans(jobs: list[Job], profile: str, slugs: set[str]) -> list[Job]:
    return [j for j in jobs if j.marker and j.marker["profile"] == profile and j.marker["preset"] not in slugs]


# --- output and execution ----------------------------------------------------------


def _shell_quote_cmd(cmd: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in cmd)


def _describe(action: Action, deliver: str) -> list[str]:
    lines = [f"# JOB: {action.desired.name}", f"# ACTION: {action.kind}"]
    if action.job is not None:
        state = "paused" if action.job.paused else "active"
        lines.append(f"# JOB_ID: {action.job.id} ({state}, deliver={action.job.deliver})")
    if action.changes:
        lines.append(f"# CHANGES: {', '.join(action.changes)}")
    if action.reason:
        lines.append(f"# REASON: {action.reason}")
    if action.job is not None and action.kind in ("update", "adopt", "noop") and action.job.deliver != deliver:
        lines.append(f"# NOTE: delivery kept at '{action.job.deliver}' (HERMES_CRON_DELIVER={deliver} applies to new jobs only)")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="Show the plan and the Hermes commands; change nothing.")
    parser.add_argument("--no-create", action="store_true", help="Update managed jobs only; do not create missing ones.")
    parser.add_argument("--only", action="append", metavar="PRESET", help="Limit the sync to this preset slug. Repeatable.")
    parser.add_argument("--profile", help="Hermes profile name recorded in the ownership marker and used to find jobs.json. Default: basename of $HERMES_PROFILE_CMD.")
    parser.add_argument("--jobs-file", type=Path, help="Hermes jobs.json to read. Default: $HERMES_HOME/profiles/<profile>/cron/jobs.json.")
    parser.add_argument("--presets", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    try:
        return _run(args)
    except SyncError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return exc.code


def _run(args: argparse.Namespace) -> int:
    expected_tz, presets = load_presets(args.presets)
    if args.only:
        unknown = sorted(set(args.only) - set(presets))
        if unknown:
            raise SyncError(f"unknown preset(s) for --only: {unknown}; known: {sorted(presets)}", EXIT_CONFIG)
        presets = {slug: p for slug, p in presets.items() if slug in args.only}
    check_host_timezone(expected_tz)
    report_timezone = _resolve_report_timezone(expected_tz)
    cts_revision = load_cts_revision()

    profile_cmd = os.environ.get("HERMES_PROFILE_CMD", "trading-research-assistant")
    deliver = os.environ.get("HERMES_CRON_DELIVER") or "local"
    profile = args.profile or Path(profile_cmd).name
    jobs_file = args.jobs_file or default_jobs_file(profile)

    if shutil.which(profile_cmd) is None:
        raise SyncError(
            f"Profile command '{profile_cmd}' not found. Install with --alias or set HERMES_PROFILE_CMD.",
            EXIT_CONFIG,
        )

    jobs = read_jobs_file(jobs_file)
    if jobs_file.exists() or not args.dry_run:
        listed = cli_job_ids(profile_cmd)
        on_file = {j.id for j in jobs}
        if listed != on_file:
            raise SyncError(
                f"{jobs_file} does not match `{profile_cmd} cron list --all` "
                f"(file: {len(on_file)} jobs, CLI: {len(listed)}). Pass --profile / --jobs-file "
                "for the profile this command manages. Nothing was changed.",
                EXIT_STATE,
            )
    else:
        sys.stderr.write(f"NOTE: {jobs_file} not found; planning against an empty job list.\n")

    desired = [desired_job(slug, p, profile, report_timezone, cts_revision) for slug, p in presets.items()]
    actions = plan(desired, jobs, profile, profile_cmd, deliver, allow_create=not args.no_create)

    print(f"# PROFILE: {profile}  JOBS_FILE: {jobs_file}  CTS: {cts_revision}  MODE: {'dry-run' if args.dry_run else 'apply'}")
    for action in actions:
        for line in _describe(action, deliver):
            print(line)
        if action.command and args.dry_run:
            print(_shell_quote_cmd(action.command))
    if not args.only:
        for job in orphans(jobs, profile, set(presets)):
            print(f"# ORPHAN: {job.id} '{job.name}' preset={job.marker['preset']} is no longer defined; left as is")

    if not args.dry_run:
        for action in actions:
            if not action.command:
                continue
            print(f"{action.kind.capitalize()}: {action.desired.name}", flush=True)
            result = subprocess.run(action.command, check=False)
            if result.returncode != 0:
                raise SyncError(
                    f"`{profile_cmd} cron {action.command[2]}` failed for {action.desired.name} "
                    f"(exit {result.returncode}). Re-run this script: jobs already synced are detected "
                    "by their marker and not created twice.",
                    EXIT_CLI,
                )

    counts = {kind: sum(1 for a in actions if a.kind == kind) for kind in ("create", "update", "adopt", "noop", "skip-create", "conflict")}
    print("# SUMMARY: " + " ".join(f"{k}={v}" for k, v in counts.items()))
    if counts["conflict"]:
        sys.stderr.write("WARNING: some presets were not synced because their jobs are ambiguous; see # REASON lines.\n")
        return EXIT_CONFLICT
    if not args.dry_run:
        print(f"Done. Run: {profile_cmd} cron list --all")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
