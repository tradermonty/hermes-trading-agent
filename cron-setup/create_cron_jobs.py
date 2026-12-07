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
- A job from before HERMES-03a has no marker. With `--adopt-legacy` it is
  adopted (`cron edit`, same id) only when exactly one unmarked job has the
  preset's name or prompt first line, and it has both; without the flag the
  plan is `skip-adopt`. Anything less certain is a `conflict`: reported,
  left unchanged, never deleted, and no second job is created next to it.
  Conflicts too: a managed prompt edited by hand since the last sync (its
  body no longer matches the marker's `prompt_sha256`), a marker for another
  profile, marker text that is not the last line, and a job marked for a
  preset slug that is no longer defined but looks like this preset.
- Never removes, pauses or resumes a job. Unmanaged jobs are untouched.
  Updates keep the job's paused state and its delivery target;
  `HERMES_CRON_DELIVER` applies to new jobs only.
- Safe to re-run after a failure part way: jobs already synced carry the
  marker and are not created again. Apply runs hold a lock file in the
  profile directory so two syncs cannot create the same job.

Operator-facing behaviour:

- Two zones from data/schedule-presets.yaml, kept apart (HERMES-03b):
  `schedule_timezone` is the zone the cron expressions are written in;
  `display_timezone` is the default report label.
- Warns (stderr) when a zone Hermes will evaluate the cron expressions in
  differs from `schedule_timezone`. Hermes v0.17.0 has no per-job `--tz`
  flag. The gateway, which fires jobs, uses the top-level `timezone` of
  the profile config.yaml, else `HERMES_TIMEZONE` (profile `.env` over the
  environment), else the host OS local timezone. The CLI (`cron create` /
  `cron edit`, which store the next run) checks `HERMES_TIMEZONE` before
  config. Both are checked. A running gateway keeps its zone until
  restarted; this check cannot see that. The warning is
  non-interactive — the script continues regardless. See
  docs/03-hermes-compatibility-notes.md.
- `HERMES_TRADING_TIMEZONE` is intentionally NOT consulted for the
  scheduler comparison above (it is a report-body label only and has no
  effect on the scheduler). It IS consulted for expanding `{{TIMEZONE}}`
  in prompt bodies — see `_resolve_report_timezone()`. Override priority
  for the report label: shell env > `<repo-root>/.env` >
  `data/schedule-presets.yaml:display_timezone` > literal
  `America/Los_Angeles`.
- `--dry-run` prints the plan and the Hermes CLI invocations and changes
  nothing. `--no-create` only updates existing jobs. `--only <preset>`
  limits the sync.

Exits:
- 0 on success.
- 1 on a configuration error (preset file, lock file, unknown `--only`,
  `$HERMES_PROFILE_CMD` not on PATH, Hermes version not verified).
- 2 if PyYAML is not installed.
- 3 when at least one preset was left unsynced because its jobs are
  ambiguous, or an old job was not taken over (`skip-adopt`, no
  `--adopt-legacy`). The other presets were still synced. Look-alike jobs next to
  a managed one are a stderr WARNING with exit 0.
- 4 when jobs.json is unreadable, has an unexpected shape, or does not
  match `cron list --all`, or (apply) the profile directory is missing or
  another sync holds the lock. Nothing is changed.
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


def _profile_config_timezone(profile_dir: Path | None) -> tuple[str | None, Path | None]:
    """Top-level `timezone` of the profile config.yaml, if any."""
    if profile_dir is None:
        return None, None
    path = profile_dir / "config.yaml"
    if not path.is_file():
        return None, None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return None, path
    value = data.get("timezone") if isinstance(data, dict) else None
    return (value.strip() or None) if isinstance(value, str) else None, path


RESTART_NOTE = "then restart the gateway: Hermes reads its zone once per process."


def _hermes_zones(dotenv: str | None, shell: str | None, config: str | None):
    """(gateway, cli) zone as (name or "", source); "" means the host zone.

    Hermes v0.17.0: both processes load the profile `.env` over their
    environment. The CLI (`cron create` / `cron edit`, which store
    next_run_at) then uses HERMES_TIMEZONE, else config `timezone`. The
    gateway (which fires jobs and recomputes next_run_at) first copies a
    non-empty config `timezone` into HERMES_TIMEZONE (gateway/run.py), so
    config wins there. An unknown zone name means the host zone. Mirrors
    `market_settings.hermes_zones` in the runtime.
    """
    if dotenv is not None:
        var, var_src = dotenv.strip(), "HERMES_TIMEZONE in the profile .env"
    else:
        var, var_src = (shell or "").strip(), "HERMES_TIMEZONE in this environment"
    conf = (config or "").strip()

    def resolve(first, second):
        name, src = first if first[0] else second
        if not name:
            return "", "nothing set"
        if _zoneinfo_or_none(name) is None:
            return "", f"{src}={name} is not a recognised IANA zone"
        return name, src

    return resolve((conf, "profile timezone"), (var, var_src)), resolve((var, var_src), (conf, "profile timezone"))


def check_scheduler_timezone(expected_zone: str, profile_dir: Path | None) -> None:
    """Warn when Hermes will not evaluate the presets in `expected_zone`.

    Checks the gateway (fires jobs) and the CLI (stores next_run_at on
    create/edit) separately; see `_hermes_zones`. Verified against Hermes
    v0.17.0 source and an isolated HERMES_HOME on 2026-12-06. Reads settings
    only: a running gateway keeps the zone it started with until restarted.
    """
    if _zoneinfo_or_none(expected_zone) is None:
        _emit_warning([
            f"preset schedule_timezone '{expected_zone}' is not a recognised IANA zone.",
            f"See {COMPAT_DOC} for context.",
        ])
        return
    dotenv = profile_dir / ".env" if profile_dir is not None else None
    file_zone = _read_env_file_value("HERMES_TIMEZONE", dotenv) if dotenv else None
    profile_zone, config_path = _profile_config_timezone(profile_dir)
    (gw, gw_src), (cli, cli_src) = _hermes_zones(file_zone, os.environ.get("HERMES_TIMEZONE"), profile_zone)
    if not gw and not cli:
        check_host_timezone(expected_zone, config_path, gw_src if gw_src != "nothing set" else "")
        return
    host = _resolve_host_zone()
    gw_zone, cli_zone = gw or host, cli or host
    lines = []
    if gw_zone != expected_zone:
        lines.append(f"the gateway fires jobs in '{gw_zone or 'unknown host zone'}' ({gw_src if gw else 'host zone: ' + gw_src}).")
    if cli_zone != expected_zone:
        lines.append(
            f"`cron create` / `cron edit` store the next run in '{cli_zone or 'unknown host zone'}' "
            f"({cli_src if cli else 'host zone: ' + cli_src}); until the gateway recomputes it, "
            "a job may fire once at that time."
        )
    if not lines:
        return
    fix = f"Run `<profile> config set timezone {expected_zone}`"
    if "HERMES_TIMEZONE" in cli_src and cli_zone != expected_zone:
        fix = f"Remove HERMES_TIMEZONE (profile .env, shell) or set it to {expected_zone}; " + fix[0].lower() + fix[1:]
    _emit_warning([
        f"presets are written in schedule_timezone '{expected_zone}', but",
        *lines,
        f"{fix}, {RESTART_NOTE} See {COMPAT_DOC}.",
    ])


def check_host_timezone(expected_zone: str, config_path: Path | None = None, why: str = "") -> None:
    """Emit a stderr WARNING when host IANA zone differs from `expected_zone`.

    Used when neither HERMES_TIMEZONE nor a profile `timezone` is set, so
    Hermes falls back to the host zone. Does not raise or exit.
    """
    pin = (
        f"Pin it with `<profile> config set timezone {expected_zone}`"
        + (f" ({config_path} has no top-level timezone)" if config_path and not why else "")
        + f", {RESTART_NOTE}"
    )
    if _zoneinfo_or_none(expected_zone) is None:
        _emit_warning([
            f"preset schedule_timezone '{expected_zone}' is not a recognised IANA zone.",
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
            pin,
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
        f"host timezone '{host_zone}' differs from preset schedule_timezone "
        f"'{expected_zone}' ({offset_note}).",
        (f"{why}, so" if why else "No HERMES_TIMEZONE and no profile timezone, so")
        + " Hermes fires cron expressions in the host local timezone.",
        pin,
        f"See {COMPAT_DOC} for context.",
    ])


def _read_env_file_value(
    key: str,
    env_path: Path | None = None,
) -> str | None:
    """`key` from a `.env` file the way python-dotenv (and so Hermes) reads it.

    Returns None if the file is missing or the key is absent, "" for an
    empty assignment. Last assignment wins; an `export ` prefix is allowed;
    matching quotes are stripped; an unquoted value ends at ` #`.
    Mirrors `market_settings.dotenv_value` in the runtime.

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
        text = env_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        if k.strip() != key:
            continue
        value = v.strip()
        if len(value) >= 2 and value[0] in ("'", '"') and value[0] in value[1:]:
            value = value[1:value.index(value[0], 1)]
        else:
            value = value.split(" #", 1)[0].strip()
        found = value
    return found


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
    3. `preset_timezone`: `display_timezone` from data/schedule-presets.yaml.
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


@dataclass(frozen=True)
class PresetZones:
    schedule: str  # zone the cron expressions are written in
    display: str  # default report label


MARKET_SESSIONS = ("before_open", "after_close", "none")


def load_presets(path: Path | None = None) -> tuple[PresetZones, dict[str, dict]]:
    """Return (zones, ordered_presets_dict)."""
    path = path or PRESET_FILE
    if not path.exists():
        raise SyncError(f"preset file missing: {path}", EXIT_CONFIG)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    presets = data.get("presets") or {}
    if "timezone" in data:
        raise SyncError(
            f"{path}: top-level 'timezone' was split into 'schedule_timezone' (the zone the cron "
            "expressions are written in) and 'display_timezone' (the report label) in HERMES-03b",
            EXIT_CONFIG,
        )
    zones = {}
    for key in ("schedule_timezone", "display_timezone"):
        value = data.get(key)
        if not isinstance(value, str) or not value:
            raise SyncError(f"top-level '{key}' missing in {path}", EXIT_CONFIG)
        zones[key] = value
    if not presets:
        raise SyncError(f"no presets defined in {path}", EXIT_CONFIG)
    for slug, preset in presets.items():
        if not isinstance(slug, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
            raise SyncError(f"preset slug {slug!r} must be lowercase letters, digits and hyphens", EXIT_CONFIG)
        missing = [k for k in REQUIRED_PRESET_FIELDS if k not in preset]
        if missing:
            raise SyncError(f"preset {slug} missing fields: {missing}", EXIT_CONFIG)
        version = preset["version"]
        if not isinstance(version, int) or isinstance(version, bool) or version < 1:
            raise SyncError(f"preset {slug}: version must be an integer >= 1", EXIT_CONFIG)
        if preset.get("market_session", "none") not in MARKET_SESSIONS:
            raise SyncError(
                f"preset {slug}: market_session must be one of {', '.join(MARKET_SESSIONS)}", EXIT_CONFIG
            )
    return PresetZones(zones["schedule_timezone"], zones["display_timezone"]), presets


def load_cts_revision(path: Path | None = None) -> str:
    path = path or LOCK_FILE
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        revision = data["claude_trading_skills"]["revision"]
    except (OSError, KeyError, TypeError) as exc:
        raise SyncError(f"cannot read the CTS revision from {path}: {exc}", EXIT_CONFIG) from exc
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{7,64}", revision):
        raise SyncError(f"CTS revision in {path} must be a hex commit id, got {revision!r}", EXIT_CONFIG)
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


def _split_marker(prompt: str) -> tuple[str, str]:
    """(body, last line). rpartition on "\n" only, so the body round-trips
    byte-for-byte (str.splitlines would also split on \f, \x1c, \u2028 ...)."""
    body, _, last = prompt.rstrip("\n").rpartition("\n")
    return body.rstrip("\n"), last


def parse_marker(prompt: str) -> dict[str, str] | None:
    """Return the ownership fields from the prompt's last line, or None."""
    _, last = _split_marker(prompt)
    last = last.rstrip()
    if not last.startswith(MARKER_PREFIX):
        return None
    fields: dict[str, str] = {}
    for part in last[len(MARKER_PREFIX):].split(" "):
        key, sep, value = part.partition("=")
        if not sep or not value:
            return None
        fields[key] = value
    if fields.get("package") != PACKAGE_ID or any(k not in fields for k in MARKER_FIELDS):
        return None
    return fields


def _marker_body_hash(prompt: str) -> str:
    """sha256 of the prompt without its marker line, as build_marker hashed it."""
    body, _ = _split_marker(prompt)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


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
    schedule: str | None
    skills: tuple[str, ...]
    deliver: str | None
    paused: bool
    marker: dict[str, str] | None
    # False when a field the sync would compare or edit is missing or has an
    # unexpected type (for example a non-cron schedule). Such a job is never
    # edited; it can only block or be reported.
    complete: bool = True
    # The marker prefix appears somewhere in the prompt even though the last
    # line is not a valid marker: a hand edit moved or damaged it.
    damaged_marker: bool = False
    damaged_preset: str | None = None


_DAMAGED_PRESET = re.compile(re.escape(MARKER_PREFIX) + r".*?\bpreset=([a-z0-9][a-z0-9-]*)")


def hermes_root() -> Path:
    """The Hermes root directory, as `hermes -p <profile>` resolves it.

    Mirrors Hermes v0.17.0 `hermes_constants.get_default_hermes_root()`
    (POSIX). HERMES_HOME is the root outside a profile but the selected
    profile directory inside one (`hermes -p`, a profile wrapper, or a
    terminal opened by the agent), so it cannot be used as the root as is:
    - unset: ~/.hermes
    - under ~/.hermes (the root itself or ~/.hermes/profiles/<name>): ~/.hermes
    - elsewhere, with a parent directory named `profiles`: that parent's parent
    - elsewhere otherwise (Docker/custom, e.g. /opt/data): HERMES_HOME itself
    """
    native = Path.home() / ".hermes"
    env_home = os.environ.get("HERMES_HOME", "")
    if not env_home:
        return native
    env_path = Path(env_home)
    try:
        env_path.resolve().relative_to(native.resolve())
        return native
    except ValueError:
        pass
    if env_path.parent.name == "profiles":
        return env_path.parent.parent
    return env_path


def default_jobs_file(profile: str) -> Path:
    """`<profile dir>/cron/jobs.json`, with the profile directory resolved like
    Hermes `hermes_cli/profiles.get_profile_dir()`: the name is normalised
    like `normalize_profile_name()` (any case of `default` is the root, other
    names are lower-cased), then `<root>/profiles/<name>`. See docs/03 (FIX-R4)."""
    root = hermes_root()
    name = profile.strip()
    profile_dir = root if name.casefold() == "default" else root / "profiles" / name.lower()
    return profile_dir / "cron" / "jobs.json"


def read_jobs_file(path: Path) -> list[Job]:
    """Parse Hermes' jobs.json read-only.

    The file shape and job ids must be as expected (otherwise exit 4: a
    misread file could re-create or rewrite jobs). Other jobs may have shapes
    the sync does not edit (non-cron schedules, missing fields); they are
    read leniently and marked incomplete. A managed (marked) job must be
    complete."""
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
        if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]:
            raise SyncError(f"{path}: job #{index} has no string id", EXIT_STATE)
        name, prompt, skills, enabled = raw.get("name"), raw.get("prompt"), raw.get("skills"), raw.get("enabled")
        if not isinstance(name, str) or not isinstance(prompt, str):
            # Every job has a name and a prompt in the verified format. If
            # they are missing, the file format changed: planning on it
            # would miss every managed job and create duplicates.
            raise SyncError(f"{path}: job {raw['id']} has no string name/prompt; unsupported jobs.json format", EXIT_STATE)
        schedule = raw.get("schedule")
        expr = schedule.get("expr") if isinstance(schedule, dict) else None
        complete = (
            isinstance(name, str) and isinstance(prompt, str) and isinstance(expr, str)
            and isinstance(skills, list) and all(isinstance(s, str) for s in skills)
            and isinstance(enabled, bool)
        )
        prompt_text = prompt if isinstance(prompt, str) else ""
        marker = parse_marker(prompt_text)
        if marker is not None and not complete:
            raise SyncError(f"{path}: managed job {raw['id']} has an unsupported shape", EXIT_STATE)
        jobs.append(Job(
            id=raw["id"],
            name=name if isinstance(name, str) else "",
            prompt=prompt_text,
            schedule=expr if isinstance(expr, str) else None,
            skills=tuple(skills) if isinstance(skills, list) else (),
            deliver=raw.get("deliver") if isinstance(raw.get("deliver"), str) else None,
            paused=enabled is False,
            marker=marker,
            complete=complete,
            damaged_marker=marker is None and MARKER_PREFIX in prompt_text,
            damaged_preset=(m.group(1) if marker is None and (m := _DAMAGED_PRESET.search(prompt_text)) else None),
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


_SAFE_TOKEN = re.compile(r"[A-Za-z0-9._-]+")
LOCK_NAME = ".hermes-trading-agent-cron-sync.lock"


def _acquire_lock(profile_dir: Path):
    """Hold an exclusive lock for the apply run, so two syncs cannot both
    plan `create` from the same jobs.json snapshot."""
    # The lock file is left in place on purpose: removing it would race with
    # a second run that already opened it.
    try:
        import fcntl
    except ImportError as exc:  # pragma: no cover - non-POSIX
        raise SyncError("file locking (fcntl) is unavailable on this platform", EXIT_STATE) from exc
    path = profile_dir / LOCK_NAME
    try:
        handle = open(path, "a+", encoding="utf-8")
    except OSError as exc:
        raise SyncError(f"cannot open the sync lock {path}: {exc}", EXIT_STATE) from exc
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise SyncError(f"another cron sync holds {path}; wait for it and re-run", EXIT_STATE) from exc
    return handle


def _check_first_lines(desired: list["DesiredJob"]) -> None:
    """Legacy matching uses the prompt's first line, so it must be non-empty
    and unique across presets."""
    seen: dict[str, str] = {}
    for want in desired:
        if not want.first_line:
            raise SyncError(f"preset {want.slug}: prompt file has no non-empty line", EXIT_CONFIG)
        if want.first_line in seen:
            raise SyncError(f"presets {seen[want.first_line]} and {want.slug} share the prompt first line {want.first_line!r}", EXIT_CONFIG)
        seen[want.first_line] = want.slug


VERIFIED_HERMES_MINOR = ((0, 17),)
_HERMES_VERSION = re.compile(r"Hermes Agent v(\d+)\.(\d+)\.(\d+)")


def hermes_version(profile_cmd: str) -> tuple[int, int, int] | None:
    try:
        result = subprocess.run([profile_cmd, "--version"], capture_output=True, text=True, check=False)
    except OSError:
        return None
    match = _HERMES_VERSION.search(result.stdout)
    return tuple(int(g) for g in match.groups()) if match else None  # type: ignore[return-value]


def check_hermes_version(profile_cmd: str, dry_run: bool, allow_unverified: bool) -> None:
    """The sync relies on cron edit / list --all / jobs.json behavior verified
    on Hermes v0.17.0 (docs/03). Refuse to write on any other minor version."""
    version = hermes_version(profile_cmd)
    if version is not None and version[:2] in VERIFIED_HERMES_MINOR:
        return
    shown = "unknown" if version is None else ".".join(map(str, version))
    verified = ", ".join(f"{a}.{b}.x" for a, b in VERIFIED_HERMES_MINOR)
    message = (f"Hermes version {shown} from `{profile_cmd} --version`; the cron sync is verified "
               f"on {verified} only (docs/03-hermes-compatibility-notes.md).")
    if dry_run:
        # NOTE, not WARNING: a dry run writes nothing, and the host-TZ
        # warning tests expect a quiet stderr for `HERMES_PROFILE_CMD=true`.
        sys.stderr.write(f"NOTE: {message} An apply run would refuse to write.\n")
        return
    if allow_unverified:
        _emit_warning([message, "Continuing: --allow-unverified-hermes."])
        return
    raise SyncError(message + " Check `cron edit` keeps paused state and delivery on your version, "
                    "then re-run with --allow-unverified-hermes.", EXIT_CONFIG)


# --- planning ----------------------------------------------------------------------


@dataclass
class Action:
    kind: str  # create | update | adopt | noop | conflict | skip-create | skip-adopt
    desired: DesiredJob
    job: Job | None = None
    changes: tuple[str, ...] = ()
    reason: str = ""
    command: list[str] = field(default_factory=list)
    warning: str = ""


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
    overwrite_edited: bool = False,
    adopt_legacy: bool = False,
    known_slugs: set[str] | None = None,
) -> list[Action]:
    """One Action per desired preset. `known_slugs` is every preset in the
    YAML (also under --only), so a job marked for a slug that no longer
    exists can be recognised as a renamed preset's job."""
    known = known_slugs if known_slugs is not None else {w.slug for w in desired}
    actions: list[Action] = []
    for want in desired:
        # jobs.json is per profile, so the marker's profile field does not
        # decide ownership; a mismatch is reported instead of re-creating.
        owned = [j for j in jobs if j.marker and j.marker["preset"] == want.slug]
        # Other jobs that look like this preset (same name or same prompt
        # first line): unmarked jobs (an operator may have renamed an old
        # one), jobs whose marker was moved or damaged, and jobs marked for
        # a preset slug that is no longer defined (a renamed preset).
        strays = [
            j for j in jobs
            if (j.marker is None or j.marker["preset"] not in known)
            and (j.name == want.name or _first_line(j.prompt) == want.first_line
                 or (j.damaged_marker and j.damaged_preset == want.slug))
        ]
        if len(owned) > 1:
            ids = ", ".join(j.id for j in owned)
            actions.append(Action("conflict", want, reason=f"{len(owned)} jobs carry this preset's marker ({ids}); keep one and remove the others by hand"))
            continue
        if owned:
            job = owned[0]
            if job.marker["profile"] != profile:
                actions.append(Action("conflict", want, job, reason=f"job {job.id} is marked for profile '{job.marker['profile']}', this run manages '{profile}'; pass --profile {job.marker['profile']} if that is the same profile"))
                continue
            if _marker_body_hash(job.prompt) != job.marker["prompt_sha256"] and not overwrite_edited:
                actions.append(Action("conflict", want, job, reason=f"the prompt of job {job.id} was edited after the last sync; re-run with --only {want.slug} --overwrite-edited to replace the edit, or keep it and leave this preset unsynced"))
                continue
            changes = _differences(job, want)
            warning = ""
            if strays:
                ids = ", ".join(j.id for j in strays)
                warning = f"other job(s) {ids} look like this preset and may run it twice; review and remove by hand if they are leftovers"
            if not changes:
                actions.append(Action("noop", want, job, warning=warning))
            else:
                actions.append(Action("update", want, job, changes, command=_edit_command(profile_cmd, job.id, want), warning=warning))
            continue

        damaged = [j for j in strays if j.damaged_marker]
        if damaged:
            ids = ", ".join(j.id for j in damaged)
            actions.append(Action("conflict", want, reason=f"job(s) {ids} contain this package's marker text but not as a valid last line (edited by hand?); left as is and no second job created. Restore the marker as the last line, or remove the job"))
            continue
        renamed = [j for j in strays if j.marker is not None]
        if renamed:
            ids = ", ".join(f"{j.id} (preset={j.marker['preset']})" for j in renamed)
            actions.append(Action("conflict", want, reason=f"job(s) {ids} are marked for a preset no longer in the YAML but look like this one (renamed preset?); left as is and no second job created. Remove the old job by hand, then re-run"))
            continue
        if len(strays) > 1:
            ids = ", ".join(j.id for j in strays)
            actions.append(Action("conflict", want, reason=f"{len(strays)} unmanaged jobs match this preset by name or prompt ({ids}); none adopted, none removed"))
            continue
        if strays:
            job = strays[0]
            if not job.complete or job.name != want.name or _first_line(job.prompt) != want.first_line:
                actions.append(Action("conflict", want, job, reason=f"unmanaged job {job.id} matches this preset by name or prompt but not both (or has a shape the sync does not edit); left as is and no second job created"))
                continue
            changes = _differences(job, want)
            if not adopt_legacy:
                actions.append(Action("skip-adopt", want, job, changes, reason=f"job {job.id} looks like this preset from before HERMES-03a; re-run with --adopt-legacy to take it over (same id; its prompt, schedule and skills are replaced, pause state and delivery are kept)"))
                continue
            actions.append(Action("adopt", want, job, changes, command=_edit_command(profile_cmd, job.id, want)))
            continue

        if not allow_create:
            actions.append(Action("skip-create", want, reason="--no-create"))
            continue
        actions.append(Action("create", want, command=_create_command(profile_cmd, deliver, want)))
    return actions


def orphans(jobs: list[Job], slugs: set[str]) -> list[Job]:
    return [j for j in jobs if j.marker and j.marker["preset"] not in slugs]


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
    if action.warning:
        lines.append(f"# WARNING: {action.warning}")
    if action.job is not None and action.kind in ("update", "adopt", "noop") and action.job.deliver != deliver:
        lines.append(f"# NOTE: delivery kept at '{action.job.deliver}' (HERMES_CRON_DELIVER={deliver} applies to new jobs only)")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="Show the plan and the Hermes commands; change nothing.")
    parser.add_argument("--no-create", action="store_true", help="Update managed jobs only; do not create missing ones.")
    parser.add_argument("--only", action="append", metavar="PRESET", help="Limit the sync to this preset slug. Repeatable.")
    parser.add_argument("--profile", help="Hermes profile name recorded in the ownership marker and used to find jobs.json. Default: basename of $HERMES_PROFILE_CMD.")
    parser.add_argument("--jobs-file", type=Path, help="Hermes jobs.json to read. Default: <Hermes root>/profiles/<profile>/cron/jobs.json (<Hermes root>/cron/jobs.json for the default profile), with the root found the way Hermes finds it (HERMES_HOME may be the root or a profile directory).")
    parser.add_argument("--adopt-legacy", action="store_true", help="Take over jobs registered before HERMES-03a that match a preset uniquely (same id; prompt, schedule and skills are replaced).")
    parser.add_argument("--overwrite-edited", action="store_true", help="Replace managed prompts that were edited by hand since the last sync (reported as conflicts otherwise).")
    parser.add_argument("--allow-unverified-hermes", action="store_true", help="Apply on a Hermes version other than the verified one.")
    parser.add_argument("--presets", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    try:
        return _run(args)
    except SyncError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return exc.code


def _run(args: argparse.Namespace) -> int:
    zones, presets = load_presets(args.presets)
    all_presets = dict(presets)
    if args.only:
        unknown = sorted(set(args.only) - set(presets))
        if unknown:
            raise SyncError(f"unknown preset(s) for --only: {unknown}; known: {sorted(presets)}", EXIT_CONFIG)
        presets = {slug: p for slug, p in presets.items() if slug in args.only}
    report_timezone = _resolve_report_timezone(zones.display)
    cts_revision = load_cts_revision()

    profile_cmd = os.environ.get("HERMES_PROFILE_CMD", "trading-research-assistant")
    deliver = os.environ.get("HERMES_CRON_DELIVER") or "local"
    profile = args.profile or Path(profile_cmd).name
    if not _SAFE_TOKEN.fullmatch(profile) or profile in (".", ".."):
        raise SyncError(f"profile name {profile!r} must match {_SAFE_TOKEN.pattern} (it is written into the marker)", EXIT_CONFIG)
    jobs_file = args.jobs_file or default_jobs_file(profile)

    if shutil.which(profile_cmd) is None:
        raise SyncError(
            f"Profile command '{profile_cmd}' not found. Install with --alias or set HERMES_PROFILE_CMD.",
            EXIT_CONFIG,
        )

    check_hermes_version(profile_cmd, args.dry_run, args.allow_unverified_hermes)
    profile_dir = jobs_file.parent.parent
    check_scheduler_timezone(zones.schedule, profile_dir)
    if not args.dry_run and (jobs_file.name != "jobs.json" or jobs_file.parent.name != "cron"):
        raise SyncError(f"--jobs-file must be <profile>/cron/jobs.json for an apply run, got {jobs_file}", EXIT_STATE)
    if not args.dry_run and not profile_dir.is_dir():
        raise SyncError(
            f"profile directory {profile_dir} (from {jobs_file}) does not exist. Pass --profile / "
            "--jobs-file for the profile this command manages. Nothing was changed.",
            EXIT_STATE,
        )
    lock = None if args.dry_run else _acquire_lock(profile_dir)
    try:
        return _sync(args, presets, all_presets, profile, profile_cmd, deliver, jobs_file,
                     report_timezone, cts_revision)
    finally:
        if lock is not None:
            lock.close()


def _sync(args, presets, all_presets, profile, profile_cmd, deliver, jobs_file, report_timezone, cts_revision) -> int:
    jobs = read_jobs_file(jobs_file)
    listed = cli_job_ids(profile_cmd)
    on_file = {j.id for j in jobs}
    if listed != on_file:
        raise SyncError(
            f"{jobs_file} does not match `{profile_cmd} cron list --all` "
            f"(file: {len(on_file)} jobs, CLI: {len(listed)}). Pass --profile / --jobs-file "
            "for the profile this command manages. Nothing was changed.",
            EXIT_STATE,
        )
    if not jobs_file.exists():
        sys.stderr.write(f"NOTE: {jobs_file} not found and the CLI lists no jobs; planning against an empty job list.\n")

    all_desired = [desired_job(slug, p, profile, report_timezone, cts_revision) for slug, p in all_presets.items()]
    _check_first_lines(all_desired)
    desired = [d for d in all_desired if d.slug in presets]
    actions = plan(desired, jobs, profile, profile_cmd, deliver, allow_create=not args.no_create,
                   overwrite_edited=args.overwrite_edited, adopt_legacy=args.adopt_legacy,
                   known_slugs=set(all_presets))

    print(f"# PROFILE: {profile}  JOBS_FILE: {jobs_file}  CTS: {cts_revision}  MODE: {'dry-run' if args.dry_run else 'apply'}")
    for action in actions:
        for line in _describe(action, deliver):
            print(line)
        if action.command and args.dry_run:
            print(_shell_quote_cmd(action.command))
    if not args.only:
        for job in orphans(jobs, set(presets)):
            print(f"# ORPHAN: {job.id} '{job.name}' preset={job.marker['preset']} is no longer defined; left as is (remove it by hand if the preset was dropped or renamed)")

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

    counts = {kind: sum(1 for a in actions if a.kind == kind) for kind in ("create", "update", "adopt", "noop", "skip-create", "skip-adopt", "conflict")}
    print("# SUMMARY: " + " ".join(f"{k}={v}" for k, v in counts.items()))
    if counts["conflict"]:
        sys.stderr.write("WARNING: some presets were not synced because their jobs are ambiguous; see # REASON lines.\n")
        return EXIT_CONFLICT
    if any(a.warning for a in actions):
        # Not an error exit: the presets are synced; the operator decides
        # whether the look-alike jobs are leftovers.
        sys.stderr.write("WARNING: other jobs look like managed presets; see # WARNING lines.\n")
    if counts["skip-adopt"]:
        sys.stderr.write("NOTE: jobs from before HERMES-03a were not taken over, so those presets are not synced; see # REASON lines (--adopt-legacy).\n")
        return EXIT_CONFLICT
    if not args.dry_run:
        print(f"Done. Run: {profile_cmd} cron list --all")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
