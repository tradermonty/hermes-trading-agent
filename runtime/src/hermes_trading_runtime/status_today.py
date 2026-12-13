"""Are today's scheduled briefs usable? `hermes-trading status today` (Practice 03, issue #27).

Compares the expected morning and evening runs (the presets whose
``market_session`` is ``before_open`` or ``after_close``) with what Hermes
recorded for the matching managed cron jobs: ``<profile>/cron/jobs.json``
(``last_run_at``, ``last_status``, ``fire_claim``, ``enabled``) and the run
output files ``<profile>/cron/output/<job id>/<YYYY-MM-DD_HH-MM-SS>.md``.

Read only: it does not run, retry or deliver a job, does not write anything,
and shows no prompt text, error text, credentials or account numbers. Hermes
keeps only the latest status of a job, so the latest run decides the state
and an earlier success never hides a later failure; when that record cannot
be read, the state is ``unobservable``, never ``missed``.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import market_calendar, market_settings
from .schedule_job import PRESETS_FILE, JobError, parse_cron, profile_root, _matches

import yaml

FORMAT = "hermes-status-today/v1"
STATES = ("success", "failure", "running", "not_yet_due", "missed", "not_applicable", "unobservable")
# A run that has not been recorded this long after its fire time is missed (scheduler tick plus agent run time).
GRACE = timedelta(minutes=45)
MARKER = "hermes-trading-agent managed job: "
_RUN_FILE = re.compile(r"(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})\.md")
_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def fires_on(expr: str, zone: str, day: date) -> list[datetime]:
    """Fire times of ``expr`` on the local ``day`` in ``zone`` (UTC, ascending)."""
    fields = parse_cron(expr)
    tz = ZoneInfo(zone)
    start = datetime.combine(day, datetime.min.time(), tz).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tz).astimezone(timezone.utc)
    out, step = [], start
    while step < end:
        if _matches(fields, step.astimezone(tz)):
            out.append(step)
        step += timedelta(minutes=1)
    return out


def _time(value: object, zone: ZoneInfo) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=zone)


def _preset_of(job: Mapping) -> str | None:
    prompt = job.get("prompt")
    if not isinstance(prompt, str):
        return None
    last = prompt.rstrip("\n").rpartition("\n")[2]
    if not last.startswith(MARKER):
        return None
    fields = dict(part.split("=", 1) for part in last[len(MARKER):].split(" ") if "=" in part)
    return fields.get("preset")


def _runs(output_dir: Path, zone: ZoneInfo) -> list[tuple[str, datetime]]:
    """(run id, started) from output file names, oldest first. Hermes names them in its own zone."""
    try:
        names = [p.name for p in output_dir.iterdir() if p.is_file()]
    except OSError:
        return []
    runs = []
    for name in names:
        m = _RUN_FILE.fullmatch(name)
        if m:
            when = datetime.fromisoformat(f"{m[1]}T{m[2]}:{m[3]}:{m[4]}").replace(tzinfo=zone)
            runs.append((name[:-3], when))
    return sorted(runs, key=lambda r: r[1])


def _load_jobs(path: Path) -> tuple[list[dict] | None, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"{path} does not exist (no cron jobs registered for this profile, or another profile)"
    except (OSError, ValueError) as exc:
        return None, f"{path} cannot be read ({exc.__class__.__name__})"
    jobs = data.get("jobs") if isinstance(data, dict) else data
    if not isinstance(jobs, list):
        return None, f"{path} has no jobs list"
    return [j for j in jobs if isinstance(j, dict)], ""


def status_today(env: Mapping[str, str], *, root: Path | None = None, at: datetime | None = None,
                 jobs_file: Path | None = None, alias: str = "<profile>") -> dict:
    root = profile_root(env, root)
    now = at or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise JobError("--at needs a UTC offset")
    data = yaml.safe_load((root / PRESETS_FILE).read_text(encoding="utf-8")) or {}
    zone_name = str(data.get("schedule_timezone"))
    zone = ZoneInfo(zone_name)
    local_day = now.astimezone(zone).date()
    jobs_path = jobs_file or root / "cron" / "jobs.json"
    jobs, jobs_problem = _load_jobs(jobs_path)
    zone_check = market_settings.schedule_zone_check(root, env)
    notes = []
    if zone_check.ok is False:
        notes.append(f"scheduler zone differs from {zone_name}: {zone_check.detail}; expected times may be wrong")

    try:
        settings = market_settings.load_market_settings(env)
        provider, why = market_settings.build_calendar_provider(settings)
    except market_settings.MarketConfigError as exc:
        provider, why = None, f"market settings invalid: {exc}"

    rows = []
    for slug, preset in (data.get("presets") or {}).items():
        kind = preset.get("market_session")
        if kind not in market_calendar.JOB_KINDS:
            continue
        row: dict = {"preset": slug, "name": preset.get("name"), "job_kind": kind, "schedule": preset["schedule"],
                     "job_id": None, "expected_at": None, "run_ids_today": [], "last_run_at": None,
                     "last_status": None, "last_success_at": None, "delivery_problem": False}
        fires = fires_on(preset["schedule"], zone_name, local_day)
        row["expected_at"] = [f.isoformat() for f in fires]
        if fires:
            view = market_calendar.market_session(fires[0], provider, unavailable=why)
            target = market_calendar.job_target(kind, view)
            row["session"] = {"status": target.status, "processing_session": target.to_dict()["processing_session"],
                              "note": target.note}
        matches = [j for j in jobs or [] if _preset_of(j) == slug]
        if jobs is None:
            row.update(state="unobservable", reason=jobs_problem)
        elif not matches:
            row.update(state="unobservable", reason=f"no managed job for {slug} in {jobs_path.name}; "
                                                    "run tracking is unavailable for it")
        elif len(matches) > 1:
            row.update(state="unobservable", reason=f"{len(matches)} managed jobs claim {slug}")
        else:
            _judge(row, matches[0], fires, now, zone, jobs_path.parent / "output")
        row["next_command"] = _next_command(row, alias, root)
        rows.append(row)
    worst = next((s for s in ("failure", "missed", "unobservable", "running", "not_yet_due") if
                  any(r["state"] == s for r in rows)), "success" if rows else "unobservable")
    if rows and all(r["state"] == "not_applicable" for r in rows):
        worst = "not_applicable"
    return {
        "format": FORMAT, "checked_at": now.astimezone(timezone.utc).isoformat(), "schedule_timezone": zone_name,
        "local_date": local_day.isoformat(), "overall": worst,
        "usable": all(r["state"] in ("success", "not_applicable", "not_yet_due") for r in rows) and bool(rows),
        "jobs_file": {"path": str(jobs_path), "readable": jobs is not None,
                      "modified_at": _mtime(jobs_path)},
        "jobs": rows, "notes": notes,
        "read_only": "Reads cron records only; runs, retries and delivers nothing.",
    }


def _mtime(path: Path) -> str | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
    except OSError:
        return None


def _judge(row: dict, job: Mapping, fires: list[datetime], now: datetime, zone: ZoneInfo, output_root: Path) -> None:
    job_id = job.get("id")
    row["job_id"] = job_id if isinstance(job_id, str) and _JOB_ID.fullmatch(job_id) else None
    last_run = _time(job.get("last_run_at"), zone)
    status = job.get("last_status") if job.get("last_status") in ("ok", "error") else None
    row["last_run_at"] = last_run.isoformat() if last_run else None
    row["last_status"] = status
    row["last_success_at"] = row["last_run_at"] if status == "ok" else None
    row["delivery_problem"] = bool(job.get("last_delivery_error"))
    runs = _runs(output_root / row["job_id"], zone) if row["job_id"] else []
    enabled = job.get("enabled", True) is not False and job.get("state") != "paused"
    if not enabled:
        row.update(state="not_applicable", reason="job is paused or disabled")
        return
    if not fires:
        row.update(state="not_applicable", reason="no scheduled run today")
        return
    due = fires[0]
    row["run_ids_today"] = [rid for rid, started in runs if started >= due - timedelta(minutes=1)]
    created = _time(job.get("created_at"), zone)
    claim = job.get("fire_claim") if isinstance(job.get("fire_claim"), dict) else None
    claimed = _time(claim.get("at"), zone) if claim else None
    if claimed and claimed >= due - timedelta(minutes=1) and (last_run is None or last_run < claimed):
        row.update(state="running", reason=f"claimed at {claimed.isoformat()}; no result yet")
    elif last_run and last_run >= due - timedelta(minutes=1):
        row.update(state="success" if status == "ok" else "failure",
                   reason="latest run today" + ("" if status else "; status not recorded"))
        if status is None:
            row["state"] = "unobservable"
    elif now < due:
        row.update(state="not_yet_due", reason=f"due at {due.isoformat()}")
    elif created and created > due:
        row.update(state="not_applicable", reason="job was registered after today's fire time")
    elif now < due + GRACE:
        row.update(state="not_yet_due", reason=f"fired at {due.isoformat()}; no result yet, within "
                                               f"{int(GRACE.total_seconds() // 60)} min")
    else:
        row.update(state="missed", reason=f"no run recorded since {due.isoformat()}")
    if row["last_status"] == "error" and row["state"] != "failure":
        row["reason"] += "; the previous run failed"


def _next_command(row: dict, alias: str, root: Path) -> str | None:
    state = row["state"]
    if state == "failure":
        path = (f"cron/output/{row['job_id']}/{row['run_ids_today'][-1]}.md" if row["run_ids_today"] and row["job_id"]
                else "cron/output/<job id>/")
        return f"{alias} cron list --all   # then read {root / path}"
    if state in ("missed", "running"):
        return f"{alias} cron list --all   # is the gateway running? next run and state"
    if state == "unobservable":
        return f"hermes-trading doctor --profile-root {root}"
    return None


def render(data: dict) -> str:
    lines = [f"# Scheduled briefs today ({data['local_date']}, {data['schedule_timezone']}): {data['overall']}",
             f"Usable: {'yes' if data['usable'] else 'no'}. Checked {data['checked_at']}; "
             f"jobs file {'read' if data['jobs_file']['readable'] else 'unreadable'}"
             + (f", modified {data['jobs_file']['modified_at']}" if data["jobs_file"]["modified_at"] else "") + ".", ""]
    for r in data["jobs"]:
        lines.append(f"## {r['name'] or r['preset']}: {r['state']}")
        lines.append(f"- {r['reason']}")
        if r.get("session"):
            s = r["session"]
            lines.append(f"- Session: {s['processing_session'] or 'none'} ({s['status']})"
                         + (f"; {s['note']}" if s["note"] else ""))
        if r["run_ids_today"]:
            lines.append(f"- Runs today: {', '.join(r['run_ids_today'])} (job {r['job_id']})")
        lines.append(f"- Last run: {r['last_run_at'] or 'none recorded'}"
                     + (f" ({r['last_status']})" if r["last_status"] else "")
                     + f"; last success: {r['last_success_at'] or 'unknown'}")
        if r["delivery_problem"]:
            lines.append("- The last delivery failed (see the job's delivery settings).")
        if r["next_command"]:
            lines.append(f"- Next: `{r['next_command']}`")
        lines.append("")
    lines += [f"Note: {n}" for n in data["notes"]]
    lines.append(data["read_only"])
    return "\n".join(lines) + "\n"
