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
    display:
      timezone: America/Los_Angeles
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from .broker_config import BrokerConfigError, _config_path, _read_file
from .market_calendar import MARKET_TIMEZONE, CalendarProvider, FixtureCalendarProvider
from .paths import PathConfigError, expand_path

DEFAULT_DISPLAY_TIMEZONE = "America/Los_Angeles"
CALENDAR_PROVIDERS = ("none", "fixture", "alpaca")
HERMES_TIMEZONE_ENV = "HERMES_TIMEZONE"
_MARKET_KEYS = {"timezone", "calendar"}
_CALENDAR_KEYS = {"provider", "fixture"}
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
    return MarketSettings(MARKET_TIMEZONE, display_tz, provider, fixture, source)


def build_calendar_provider(settings: MarketSettings) -> tuple[CalendarProvider | None, str]:
    """The configured provider, or (None, why there is none)."""
    if settings.calendar_provider == "fixture":
        return FixtureCalendarProvider(settings.calendar_fixture), ""
    if settings.calendar_provider == "alpaca":
        return None, "Alpaca calendar needs the broker adapter, which arrives in HERMES-04a"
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


def schedule_zone_check(root: Path, env: Mapping[str, str]) -> ScheduleZone:
    """Compare the zone the presets are written in with the one Hermes uses.

    Hermes v0.17.0 evaluates cron expressions in ``HERMES_TIMEZONE`` if set,
    else the top-level ``timezone`` of the profile config.yaml, else the host
    zone (verified 2026-12-06 in an isolated HERMES_HOME). The gateway loads
    the profile ``.env`` over its environment, so a ``HERMES_TIMEZONE`` there
    wins over the shell. An unknown zone name makes Hermes use the host zone.
    Hermes reads the zone once per process: a change applies to a running
    gateway only after a restart, which this check cannot see.
    """
    from .boundary import read_env_file  # local import: boundary imports doctor_status only

    presets_path = root / "data" / "schedule-presets.yaml"
    presets = _read_yaml(presets_path)
    expected = presets.get("schedule_timezone") if presets else None
    if not isinstance(expected, str):
        return ScheduleZone(None, None, None, f"{presets_path} has no schedule_timezone")
    try:
        valid_zone(expected, "schedule_timezone")
    except MarketConfigError as exc:
        return ScheduleZone(False, expected, None, f"{presets_path}: {exc}")
    config_path = root / "config.yaml"
    if not config_path.is_file():
        return ScheduleZone(None, expected, None, f"no {config_path}; cannot tell which zone Hermes uses")
    config = _read_yaml(config_path) or {}
    restart = "then restart the gateway (Hermes reads the zone once per process)"
    fix = f"run `<profile> config set timezone {expected}` (or set `timezone: {expected}` in {config_path}), {restart}"

    dotenv = root / ".env"
    file_tz = (read_env_file(dotenv, (HERMES_TIMEZONE_ENV,)).get(HERMES_TIMEZONE_ENV) or "").strip()
    shell_tz = (env.get(HERMES_TIMEZONE_ENV) or "").strip()
    if file_tz:
        source, effective = f"{HERMES_TIMEZONE_ENV}={file_tz} in {dotenv}", file_tz
    elif shell_tz:
        source, effective = f"{HERMES_TIMEZONE_ENV}={shell_tz} in this environment", shell_tz
    else:
        raw = config.get("timezone")
        effective = raw.strip() if isinstance(raw, str) else ""
        source = f"profile timezone {effective}" if effective else ""
    if not effective:
        return ScheduleZone(
            False,
            expected,
            None,
            f"{config_path} has no top-level timezone, so Hermes fires the presets in the host zone; "
            f"they are written in {expected}: {fix}",
        )
    try:
        ZoneInfo(effective)
    except (ZoneInfoNotFoundError, ValueError):
        return ScheduleZone(
            False,
            expected,
            effective,
            f"{source} is not a known IANA zone, so Hermes falls back to the host zone; "
            f"set it to {expected}, {restart}",
        )
    if effective != expected:
        how = (
            f"remove or change {HERMES_TIMEZONE_ENV} (it overrides the profile timezone), {restart}"
            if file_tz or shell_tz
            else fix
        )
        return ScheduleZone(
            False, expected, effective, f"{source} differs from the presets' {expected}, so jobs fire at other times: {how}"
        )
    return ScheduleZone(
        True,
        expected,
        effective,
        f"{source} matches the presets; a gateway started before the last change still uses the old zone until restarted",
    )
