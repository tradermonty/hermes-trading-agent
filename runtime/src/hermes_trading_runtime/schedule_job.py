"""Which session a scheduled brief works on: `hermes-trading market job <preset>` (issue #26, step 2).

The pre-market and after-close cron prompts call this first. Hermes passes a
job neither its scheduled time nor its target session, and it runs a missed
job once, late. So the scheduled time is derived from the preset's own cron
expression in ``schedule_timezone``: the latest fire time at or before the
run. The session is then resolved at that time in America/New_York with the
configured market calendar, so a Friday after-close job that runs on Saturday
still covers Friday.

The scheduled time is trusted only when it can be: Hermes must evaluate the
schedule in the zone the presets are written in, and the run must not be more
than ``MAX_LATENESS`` (72 h) after the fire time it maps to. Otherwise the result is
``withheld`` and the brief withholds date-dependent conclusions; an explicit
``--scheduled`` time overrides the derivation. The exit code is 0 for ok,
degraded and withheld alike: read ``status``.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from . import market_calendar, market_settings
from .market_calendar import MARKET_TZ

PRESETS_FILE = Path("data") / "schedule-presets.yaml"
# A weekday job missed on Friday can run as late as the next Monday; beyond three days the run cannot be
# told apart from a later scheduled one.
MAX_LATENESS = timedelta(hours=72)
SEARCH_BACK = timedelta(days=8)


class JobError(ValueError):
    """Bad preset, profile root or times (exit 2)."""


# --- cron expressions (the five fields used by the presets) ---------------------------


def _field(text: str, low: int, high: int, name: str) -> set[int]:
    values: set[int] = set()
    for part in text.split(","):
        step = 1
        if "/" in part:
            part, raw_step = part.split("/", 1)
            if not raw_step.isdigit() or int(raw_step) < 1:
                raise JobError(f"cron {name} step {raw_step!r} is not a positive number")
            step = int(raw_step)
        if part == "*":
            first, last = low, high
        elif part.isdigit() and step > 1:  # "5/15": from 5 to the end, every 15
            first, last = int(part), high
        elif "-" in part:
            a, b = part.split("-", 1)
            if not (a.isdigit() and b.isdigit()):
                raise JobError(f"cron {name} range {part!r} is not numeric")
            first, last = int(a), int(b)
        elif part.isdigit():
            first = last = int(part)
        else:
            raise JobError(f"cron {name} value {part!r} is not supported")
        if not low <= first <= last <= high:
            raise JobError(f"cron {name} {part!r} is outside {low}-{high}")
        values.update(range(first, last + 1, step))
    return values


def parse_cron(expr: str) -> tuple[set[int], ...]:
    parts = expr.split()
    if len(parts) != 5:
        raise JobError(f"cron expression {expr!r} must have five fields")
    minute, hour, dom, month, dow = parts
    dows = {d % 7 for d in _field(dow, 0, 7, "day-of-week")}  # 7 is Sunday too
    return (_field(minute, 0, 59, "minute"), _field(hour, 0, 23, "hour"), _field(dom, 1, 31, "day-of-month"),
            # Vixie cron: a field starting with "*" (also "*/2") counts as unrestricted for the OR rule.
            _field(month, 1, 12, "month"), dows, (dom.startswith("*"), dow.startswith("*")))  # type: ignore[return-value]


def _matches(fields, local: datetime) -> bool:  # noqa: ANN001
    minutes, hours, doms, months, dows, (any_dom, any_dow) = fields
    if local.minute not in minutes or local.hour not in hours or local.month not in months:
        return False
    dom_ok, dow_ok = local.day in doms, (local.isoweekday() % 7) in dows
    if any_dom or any_dow:  # standard cron: when both are restricted, either may match
        return dom_ok and dow_ok
    return dom_ok or dow_ok


def latest_fire(expr: str, zone: str, at: datetime) -> datetime | None:
    """The latest time at or before ``at`` that ``expr`` fires, evaluated in ``zone``."""
    fields = parse_cron(expr)
    tz = ZoneInfo(zone)
    step = at.astimezone(timezone.utc).replace(second=0, microsecond=0)
    stop = step - SEARCH_BACK
    while step >= stop:
        local = step.astimezone(tz)
        if _matches(fields, local):
            return step
        step -= timedelta(minutes=1)
    return None


# --- presets -----------------------------------------------------------------------------


def profile_root(env: Mapping[str, str], given: Path | None) -> Path:
    """--profile-root, else HERMES_TRADING_PROFILE_ROOT, else HERMES_HOME when it holds the presets."""
    from .paths import PROFILE_ROOT_ENV, PathConfigError, expand_path

    if given is not None:
        root = given
    else:
        try:
            raw = (env.get(PROFILE_ROOT_ENV) or "").strip()
            root = expand_path(raw, env, PROFILE_ROOT_ENV) if raw else None
            if root is None and (env.get("HERMES_HOME") or "").strip():
                root = expand_path(env["HERMES_HOME"].strip(), env, "HERMES_HOME")
        except PathConfigError as exc:
            raise JobError(str(exc)) from exc
    if root is None or not (root / PRESETS_FILE).is_file():
        raise JobError(f"no {PRESETS_FILE} found; pass --profile-root (the installed profile or repo root)")
    return root


def load_preset(root: Path, slug: str) -> tuple[dict, str]:
    try:
        data = yaml.safe_load((root / PRESETS_FILE).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise JobError(f"{root / PRESETS_FILE}: unreadable ({exc.__class__.__name__})") from exc
    presets = (data or {}).get("presets") or {}
    if slug not in presets:
        raise JobError(f"unknown preset {slug!r}; known: {', '.join(sorted(presets))}")
    preset = presets[slug]
    kind = preset.get("market_session")
    if kind not in market_calendar.JOB_KINDS:
        raise JobError(f"preset {slug} has market_session {kind!r}; only before_open and after_close jobs "
                       "depend on a session")
    zone = data.get("schedule_timezone")
    try:
        ZoneInfo(str(zone))
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise JobError(f"schedule_timezone {zone!r} is not an IANA zone") from exc
    return preset, str(zone)


# --- the anchor ------------------------------------------------------------------------------


def job_anchor(env: Mapping[str, str], slug: str, *, root: Path | None = None, run_at: datetime | None = None,
               scheduled: datetime | None = None) -> dict:
    root = profile_root(env, root)
    preset, zone = load_preset(root, slug)
    kind = preset["market_session"]
    run = run_at or datetime.now(timezone.utc)
    for label, value in (("run time", run), ("scheduled time", scheduled)):
        if value is not None and value.tzinfo is None:
            raise JobError(f"{label} needs a UTC offset")
    trust_notes: list[str] = []
    withheld: str | None = None
    if scheduled is not None:
        source = "explicit"
        if scheduled > run:
            raise JobError("the scheduled time is after the run time")
    else:
        source = "derived from the preset schedule"
        scheduled = latest_fire(preset["schedule"], zone, run)
        zone_check = market_settings.schedule_zone_check(root, env)
        if zone_check.ok is False:
            withheld = (f"Hermes may fire this job in another zone ({zone_check.detail}); the scheduled time "
                        "cannot be derived")
        elif zone_check.ok is None:
            trust_notes.append(f"scheduler zone not verified: {zone_check.detail}")
        if scheduled is None:
            withheld = withheld or f"no fire time of {preset['schedule']!r} in the {SEARCH_BACK.days} days before the run"
        elif run - scheduled > MAX_LATENESS:
            withheld = withheld or (f"the run is {(run - scheduled).total_seconds() / 3600:.1f} h after the latest "
                                    f"fire time; cannot tell which run this is")
    base = {
        "preset": slug, "job_kind": kind, "schedule": preset["schedule"], "schedule_timezone": zone,
        "run_at": run.astimezone(timezone.utc).isoformat(),
        "scheduled_at": scheduled.astimezone(timezone.utc).isoformat() if scheduled else None,
        "scheduled_at_source": source,
        "lateness_minutes": int((run - scheduled).total_seconds() // 60) if scheduled else None,
        "trust_notes": trust_notes,
    }
    if withheld:
        return {**base, "status": "withheld",
                "reason": withheld + "; date-dependent conclusions are withheld. Pass --scheduled to anchor it.",
                "market_timezone": market_calendar.MARKET_TIMEZONE, "session": None, "target": None,
                "target_session": None, "last_completed_close": None, "provider": None}
    settings = market_settings.load_market_settings(env)
    provider, why = market_settings.build_calendar_provider(settings)
    view = market_calendar.market_session(scheduled, provider, unavailable=why)
    target = market_calendar.job_target(kind, view)
    status, reason = view.status, view.reason
    # The basis is the latest close at or before the scheduled time, and scheduled <= run, so it had
    # always finished when the job ran: an unfinished close is never used.
    last = view.last_completed
    return {
        **base, "status": status, "reason": reason, "market_timezone": market_calendar.MARKET_TIMEZONE,
        "provider": view.provider, "session": view.to_dict(), "target": target.to_dict(),
        "target_session": target.to_dict()["processing_session"],
        "last_completed_close": last.close.astimezone(MARKET_TZ).isoformat() if last else None,
    }


def render(data: dict) -> str:
    lines = [f"preset:          {data['preset']} ({data['job_kind']}, {data['schedule']} {data['schedule_timezone']})",
             f"status:          {data['status']}" + (f" ({data['reason']})" if data["reason"] else ""),
             f"run at:          {data['run_at']}",
             f"scheduled at:    {data['scheduled_at'] or 'unknown'} ({data['scheduled_at_source']}"
             + (f", {data['lateness_minutes']} min late" if data["lateness_minutes"] is not None else "") + ")"]
    if data["target"]:
        t = data["target"]
        lines += [f"target session:  {t['processing_session'] or 'none'}",
                  f"posture basis:   {t['posture_basis'] or 'unknown'}"
                  + (f" (close {data['last_completed_close']})" if data["last_completed_close"] else ""),
                  f"calendar:        {data['provider']}"]
        if t["note"]:
            lines.append(f"note:            {t['note']}")
    lines += [f"trust note:      {n}" for n in data["trust_notes"]]
    return "\n".join(lines) + "\n"
