"""Time zones and the market calendar setting (HERMES-03b).

Three zones, kept apart:

* market: America/New_York, fixed. Sessions, closes and "today" for market
  work are New York dates. ``market.timezone`` may only restate it.
* display: how times are shown to the user (``display.timezone``), default
  America/Los_Angeles. Changing it never moves a schedule or a session.
* schedule: the zone the cron expressions in data/schedule-presets.yaml are
  written in. Hermes evaluates them in its own ``timezone`` setting (profile
  config.yaml, overridden by ``HERMES_TIMEZONE``), else the host zone; see
  ``schedule_zone_check``.

The settings live in the runtime config file read by ``broker_config``
(``HERMES_TRADING_CONFIG``, default ~/trading-research/config.yaml)::

    market:
      timezone: America/New_York
      calendar:
        provider: none | fixture | alpaca
        fixture: /path/to/calendar.yaml   # provider: fixture only
        capture: <capture id or /abs/dir> # provider: alpaca only; default the newest
                                          # capture with a complete calendar
    display:
      timezone: America/Los_Angeles
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from .broker_config import BrokerConfigError, _config_path, _read_file
from .market_calendar import (
    CAPTURE_SUBDIR,
    MARKET_TIMEZONE,
    AlpacaCaptureCalendarProvider,
    CalendarProvider,
    FixtureCalendarProvider,
)
from .paths import PathConfigError, expand_path, resolve_paths

DEFAULT_DISPLAY_TIMEZONE = "America/Los_Angeles"
CALENDAR_PROVIDERS = ("none", "fixture", "alpaca")
HERMES_TIMEZONE_ENV = "HERMES_TIMEZONE"
_MARKET_KEYS = {"timezone", "calendar"}
_CALENDAR_KEYS = {"provider", "fixture", "capture"}
_DISPLAY_KEYS = {"timezone"}

__all__ = [
    "MARKET_TIMEZONE",
    "DEFAULT_DISPLAY_TIMEZONE",
    "MarketConfigError",
    "MarketSettings",
    "load_market_settings",
    "build_calendar_provider",
    "schedule_zone_check",
]


class MarketConfigError(ValueError):
    """The time or market calendar settings are invalid."""


@dataclass(frozen=True)
class MarketSettings:
    market_timezone: str
    display_timezone: str
    calendar_provider: str
    calendar_fixture: Path | None
    source: str
    calendar_capture: Path | None = None  # alpaca: a capture dir, or the captures root
    calendar_pick_latest: bool = False


def _section(data: Mapping, key: str, allowed: set[str], where: str) -> Mapping:
    value = data.get(key)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise MarketConfigError(f"{where} must be a mapping")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise MarketConfigError(f"{where}: unknown keys {', '.join(map(str, unknown))}")
    return value


def valid_zone(name: object, where: str) -> str:
    if not isinstance(name, str) or not name.strip():
        raise MarketConfigError(f"{where}={name!r} must be an IANA timezone name")
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise MarketConfigError(f"{where}={name!r} is not a known IANA timezone") from exc
    return name


def load_market_settings(env: Mapping[str, str]) -> MarketSettings:
    path, explicit = _config_path(env)
    data: Mapping = {}
    source = "default"
    try:
        if path is not None and path.is_file():
            data = _read_file(path)
            source = f"file:{path}"
        elif explicit:
            raise MarketConfigError(f"{path} does not exist")
    except BrokerConfigError as exc:
        raise MarketConfigError(str(exc)) from exc
    market = _section(data, "market", _MARKET_KEYS, "market")
    calendar = _section(market, "calendar", _CALENDAR_KEYS, "market.calendar")
    display = _section(data, "display", _DISPLAY_KEYS, "display")

    market_tz = market.get("timezone", MARKET_TIMEZONE)
    if market_tz != MARKET_TIMEZONE:
        raise MarketConfigError(
            f"market.timezone={market_tz!r}: US equity sessions are decided in {MARKET_TIMEZONE}; "
            "use display.timezone to change how times are shown"
        )
    display_tz = valid_zone(display.get("timezone", DEFAULT_DISPLAY_TIMEZONE), "display.timezone")
    provider = calendar.get("provider", "none")
    if provider not in CALENDAR_PROVIDERS:
        raise MarketConfigError(
            f"market.calendar.provider={provider!r}; expected one of {', '.join(CALENDAR_PROVIDERS)}"
        )
    fixture = None
    if provider == "fixture":
        raw = calendar.get("fixture")
        if not isinstance(raw, str) or not raw.strip():
            raise MarketConfigError("market.calendar.provider=fixture needs market.calendar.fixture (a path)")
        try:
            fixture = expand_path(raw, env, "market.calendar.fixture")
        except PathConfigError as exc:
            raise MarketConfigError(str(exc)) from exc
    elif "fixture" in calendar:
        raise MarketConfigError("market.calendar.fixture is only used with provider: fixture")
    capture, latest = None, False
    if provider == "alpaca":
        raw = calendar.get("capture")
        try:
            if raw is None:
                capture, latest = resolve_paths(env).state_dir.joinpath(*CAPTURE_SUBDIR), True
            elif not isinstance(raw, str) or not raw.strip():
                raise MarketConfigError("market.calendar.capture must be a capture id or an absolute directory")
            elif "/" in raw or raw.startswith(("~", "$")):
                capture = expand_path(raw, env, "market.calendar.capture")
            else:
                capture = resolve_paths(env).state_dir.joinpath(*CAPTURE_SUBDIR, raw)
        except PathConfigError as exc:
            raise MarketConfigError(str(exc)) from exc
    elif "capture" in calendar:
        raise MarketConfigError("market.calendar.capture is only used with provider: alpaca")
    return MarketSettings(MARKET_TIMEZONE, display_tz, provider, fixture, source, capture, latest)


def build_calendar_provider(settings: MarketSettings) -> tuple[CalendarProvider | None, str]:
    """The configured provider, or (None, why there is none)."""
    if settings.calendar_provider == "fixture":
        return FixtureCalendarProvider(settings.calendar_fixture), ""
    if settings.calendar_provider == "alpaca":
        return AlpacaCaptureCalendarProvider(settings.calendar_capture, pick_latest=settings.calendar_pick_latest), ""
    return None, "market calendar not configured (market.calendar.provider)"


@dataclass(frozen=True)
class ScheduleZone:
    ok: bool | None  # None: could not be determined
    expected: str | None
    effective: str | None
    detail: str


def _read_yaml(path: Path) -> Mapping | None:
    try:
        data = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError):
        return None
    return data if isinstance(data, Mapping) else None


def dotenv_value(path: Path, key: str) -> str | None:
    """``key`` from a dotenv file the way python-dotenv reads it, or None if absent.

    Last assignment wins; ``export`` prefix allowed; quotes stripped; an
    unquoted value ends at `` #``. An empty value is returned as "" (it still
    overrides the process environment in Hermes).
    """
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    found: str | None = None
    for raw in lines:
        line = raw.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        if name.strip() != key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] in "'\"" and value[0] in value[1:]:
            value = value[1 : value.index(value[0], 1)]
        else:
            value = value.split(" #", 1)[0].strip()
        found = value
    return found


def host_zone(env: Mapping[str, str]) -> str | None:
    """The host IANA zone: ``TZ`` if set (None when unresolvable), else /etc/localtime."""
    tz = env.get("TZ")
    if tz is not None:
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):
            return None
        return tz
    localtime = Path("/etc/localtime")
    candidates = []
    try:
        candidates.append(os.readlink(localtime))
    except OSError:
        pass
    try:
        candidates.append(str(localtime.resolve()))
    except OSError:
        pass
    for raw in candidates:
        idx = raw.rfind("/zoneinfo/")
        if idx == -1:
            continue
        name = raw[idx + len("/zoneinfo/"):]
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            continue
        return name
    return None


def _known(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def hermes_zones(dotenv: str | None, shell: str | None, config: str | None) -> tuple[tuple[str, str], tuple[str, str]]:
    """(gateway, cli) zone as (name or "", where it came from), Hermes v0.17.0.

    Both processes load the profile ``.env`` over their environment. The CLI
    (``cron create`` / ``cron edit``, which store ``next_run_at``) then uses
    ``HERMES_TIMEZONE``, else config ``timezone``. The gateway (which fires
    jobs and recomputes ``next_run_at``) first copies a non-empty config
    ``timezone`` into ``HERMES_TIMEZONE`` (gateway/run.py), so config wins
    there. An empty or unknown name means the host zone ("").
    """
    if dotenv is not None:
        var, var_src = dotenv.strip(), "HERMES_TIMEZONE in the profile .env"
    else:
        var, var_src = (shell or "").strip(), "HERMES_TIMEZONE in this environment"
    conf = (config or "").strip()

    def resolve(first: tuple[str, str], second: tuple[str, str]) -> tuple[str, str]:
        name, src = first if first[0] else second
        if not name:
            return "", "host zone (nothing set)"
        if not _known(name):
            return "", f"host zone ({src}={name} is not a known zone)"
        return name, src

    gateway = resolve((conf, "profile timezone"), (var, var_src))
    cli = resolve((var, var_src), (conf, "profile timezone"))
    return gateway, cli


def schedule_zone_check(root: Path, env: Mapping[str, str]) -> ScheduleZone:
    """Compare the zone the presets are written in with the ones Hermes uses.

    Read from settings only (profile ``.env`` and ``config.yaml``, this
    environment, the host zone); see ``hermes_zones`` for the order. Hermes
    reads its zone once per process: a running gateway keeps the zone it
    started with until restarted, which this check cannot see. A
    managed-scope overlay pinning ``timezone`` is not read.
    """
    presets_path = root / "data" / "schedule-presets.yaml"
    presets = _read_yaml(presets_path)
    expected = presets.get("schedule_timezone") if presets else None
    if not isinstance(expected, str):
        return ScheduleZone(None, None, None, f"{presets_path} has no schedule_timezone")
    if not _known(expected):
        return ScheduleZone(False, expected, None, f"{presets_path}: schedule_timezone={expected!r} is not a known IANA zone")
    config_path = root / "config.yaml"
    if not config_path.is_file():
        return ScheduleZone(None, expected, None, f"no {config_path}; cannot tell which zone Hermes uses")
    # Hermes reads an empty file as {} and ignores a file it cannot parse
    # (HERMES_TIMEZONE still applies), so do the same and say so.
    parse_note = ""
    try:
        loaded = yaml.safe_load(config_path.read_text())
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        loaded, parse_note = {}, f"{config_path} does not parse, so Hermes ignores its timezone; "
    config = loaded if isinstance(loaded, Mapping) else {}
    raw = config.get("timezone")
    conf = raw if isinstance(raw, str) else None
    (gw, gw_src), (cli, cli_src) = hermes_zones(dotenv_value(root / ".env", HERMES_TIMEZONE_ENV), env.get(HERMES_TIMEZONE_ENV), conf)
    host = host_zone(env)
    gw_zone = gw or host
    cli_zone = cli or host
    restart = "then restart the gateway (Hermes reads the zone once per process)"
    fix = f"run `<profile> config set timezone {expected}` (or set `timezone: {expected}` in {config_path}), {restart}"
    problems = []
    if gw_zone != expected:
        problems.append(f"the gateway fires jobs in {gw_zone or 'an unknown host zone'} ({gw_src})")
    if cli_zone != expected:
        problems.append(
            f"`cron create` / `cron edit` store the next run in {cli_zone or 'an unknown host zone'} ({cli_src})"
        )
    if problems:
        how = fix
        if "HERMES_TIMEZONE" in cli_src and cli_zone != expected:
            how = f"remove HERMES_TIMEZONE or set it to {expected}; " + fix
        return ScheduleZone(
            False, expected, gw_zone,
            parse_note + f"presets are written in {expected}, but " + "; ".join(problems) + f": {how}",
        )
    if parse_note:
        return ScheduleZone(False, expected, gw_zone, parse_note + f"the zone in effect ({gw_zone}) matches the presets; fix the file")
    return ScheduleZone(
        True, expected, gw_zone,
        f"{gw_src} {gw_zone} matches the presets; a gateway started before the last change keeps its old zone until restarted",
    )
