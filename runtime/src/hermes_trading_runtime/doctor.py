"""`hermes-trading doctor`: key-free diagnosis of the runtime install.

The default run reads local files only. It does not read broker credentials
and opens no network connection; connection checks run only with
``network=True`` and only for connections that are configured. A passing
doctor does not authorize order execution.
"""
from __future__ import annotations

import importlib.metadata
import json
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import MIN_PYTHON, PACKAGE_NAME, __version__, boundary, cts
from .broker_config import BrokerConfigError, load_broker_settings
from .doctor_status import Status  # re-exported: doctor.Status stays the public name
from .market_calendar import CalendarContractError
from .market_data_settings import (
    FEED_PROFILES,
    FEEDS,
    MarketDataConfigError,
    load_market_data_settings,
)
from .market_settings import (
    MarketConfigError,
    build_calendar_provider,
    load_market_settings,
    schedule_zone_check,
)
from .paths import (
    PROFILE_ROOT_ENV,
    PathConfigError,
    expand_path,
    protected_roots,
    resolve_paths,
    state_dir_conflict,
)
from .state import probe_writable

CTS_ENV = "CLAUDE_TRADING_SKILLS_REPO"


STATUS_LEGEND = {
    Status.OK: "available",
    Status.WARN: "works, but differs from the tested setup",
    Status.NOT_CONFIGURED: "not set up; optional unless you need this capability",
    Status.UPSTREAM_PENDING: "waiting on claude-trading-skills to ship the required skill",
    Status.CONNECTION_FAILED: "configured, but the connection check failed",
    Status.ERROR: "local problem that needs fixing",
}
FAILING = {Status.ERROR, Status.CONNECTION_FAILED}

# capability -> CTS skills it needs. None = needs nothing beyond this package.
CAPABILITIES: dict[str, tuple[str, ...] | None] = {
    "synthetic_example": None,
    "trade_memory": ("trader-memory-core",),
    "performance_review": ("trade-performance-coach",),
    "vcp_intraday": ("vcp-intraday-entry",),
}

Probe = Callable[[], object]


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    detail: str


@dataclass
class DoctorReport:
    checks: list[Check] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return 1 if any(c.status in FAILING for c in self.checks) else 0

    def to_dict(self) -> dict:
        return {
            "runtime_version": __version__,
            "exit_code": self.exit_code,
            "checks": [
                {"name": c.name, "status": c.status.value, "detail": c.detail} for c in self.checks
            ],
            "status_legend": {s.value: text for s, text in STATUS_LEGEND.items()},
            "note": "doctor does not authorize order execution",
        }


def _python_check() -> Check:
    found = ".".join(map(str, sys.version_info[:3]))
    need = ".".join(map(str, MIN_PYTHON))
    if sys.version_info[:2] >= MIN_PYTHON:
        return Check("python", Status.OK, f"Python {found} (requires >= {need})")
    return Check("python", Status.ERROR, f"Python {found}; the runtime requires >= {need}")


def _install_check() -> Check:
    location = Path(__file__).resolve().parent
    try:
        dist_version = importlib.metadata.version(PACKAGE_NAME)
    except importlib.metadata.PackageNotFoundError:
        return Check(
            "install",
            Status.WARN,
            f"{PACKAGE_NAME} {__version__} imported from {location} but not installed; "
            "install it with pip so it runs outside a source checkout",
        )
    if dist_version != __version__:
        return Check(
            "install",
            Status.ERROR,
            f"installed metadata says {dist_version} but the imported code is {__version__} ({location})",
        )
    return Check("install", Status.OK, f"{PACKAGE_NAME} {__version__} at {location}")


def _profile_root(env: Mapping[str, str], profile_root: Path | None) -> Path | None:
    if profile_root is not None:
        return profile_root
    raw = (env.get(PROFILE_ROOT_ENV) or "").strip()
    return expand_path(raw, env, PROFILE_ROOT_ENV) if raw else None


def _lock_check(root: Path | None) -> tuple[Check, cts.ProfileLock | None]:
    if root is None:
        return (
            Check(
                "profile_lock",
                Status.NOT_CONFIGURED,
                f"no profile root (--profile-root or {PROFILE_ROOT_ENV}); "
                "runtime version and CTS pin are not compared",
            ),
            None,
        )
    try:
        lock = cts.load_profile_lock(root)
    except cts.CtsError as exc:
        return Check("profile_lock", Status.ERROR, str(exc)), None
    if lock.runtime_version is None:
        return Check("profile_lock", Status.ERROR, f"{lock.path} has no runtime.version"), lock
    if lock.runtime_version != __version__:
        return (
            Check(
                "profile_lock",
                Status.ERROR,
                f"profile expects runtime {lock.runtime_version}, installed runtime is {__version__}; "
                f"reinstall the runtime from {root / 'runtime'}",
            ),
            lock,
        )
    return Check("profile_lock", Status.OK, f"runtime {__version__} matches {lock.path}"), lock


def _path_checks(env: Mapping[str, str], root: Path | None) -> list[Check]:
    try:
        paths = resolve_paths(env)
        protected = protected_roots(env, root)
    except PathConfigError as exc:
        return [Check("state_dir", Status.ERROR, str(exc))]
    checks = []
    conflict = state_dir_conflict(paths.state_dir, protected)
    if conflict:
        checks.append(Check("state_dir", Status.ERROR, conflict))
    else:
        ok, detail = probe_writable(paths.state_dir)
        source = paths.sources["state_dir"]
        checks.append(
            Check("state_dir", Status.OK if ok else Status.ERROR, f"{detail} [{source}]")
        )
    ticket = paths.ticket_dir
    ticket_src = paths.sources["ticket_dir"]
    ticket_conflict = state_dir_conflict(ticket, protected)
    if ticket_conflict:
        checks.append(Check("ticket_dir", Status.ERROR, ticket_conflict))
    elif ticket.exists() and not ticket.is_dir():
        checks.append(Check("ticket_dir", Status.ERROR, f"{ticket} exists and is not a directory"))
    else:
        where = "exists" if ticket.is_dir() else "not created yet"
        checks.append(Check("ticket_dir", Status.OK, f"{ticket} ({where}) [{ticket_src}]"))
    return checks


def _cts_check(
    env: Mapping[str, str], lock: cts.ProfileLock | None, strict: bool
) -> tuple[Check, cts.CtsCheckout | None]:
    raw = (env.get(CTS_ENV) or "").strip()
    if not raw:
        return Check("cts", Status.NOT_CONFIGURED, f"{CTS_ENV} is not set"), None
    try:
        path = expand_path(raw, env, CTS_ENV)
        checkout = cts.load_checkout(path)
    except (PathConfigError, cts.CtsError) as exc:
        return Check("cts", Status.ERROR, str(exc)), None
    summary = f"{len(checkout.skill_ids)} skills at {path}"
    pinned = lock.cts_revision if lock else None
    if checkout.revision is None:
        if pinned:
            status = Status.ERROR if strict else Status.WARN
            note = f"revision unknown (not a git checkout); cannot compare with tested pin {pinned}"
        else:
            status, note = Status.OK, "revision unknown (not a git checkout)"
        return Check("cts", status, f"{summary}; {note}"), checkout
    if pinned and checkout.revision != pinned:
        status = Status.ERROR if strict else Status.WARN
        return (
            Check("cts", status, f"{summary}; revision {checkout.revision} differs from tested pin {pinned}"),
            checkout,
        )
    pin_note = "matches tested pin" if pinned else "no pin to compare"
    return Check("cts", Status.OK, f"{summary}; revision {checkout.revision} ({pin_note})"), checkout


def _capability_checks(
    checkout: cts.CtsCheckout | None,
    cts_status: Status,
    env: Mapping[str, str] | None = None,
    lock: cts.ProfileLock | None = None,
) -> list[Check]:
    checks = []
    for name, needs in CAPABILITIES.items():
        label = f"capability:{name}"
        if name == "vcp_intraday" and env is not None and checkout is not None:
            checks.append(_vcp_check(label, checkout, lock, env))
        elif needs is None:
            checks.append(Check(label, Status.OK, "built in; needs no API keys"))
        elif checkout is None:
            why = "CTS checkout unusable" if cts_status is Status.ERROR else f"{CTS_ENV} is not set"
            checks.append(Check(label, Status.NOT_CONFIGURED, f"needs {', '.join(needs)}; {why}"))
        else:
            missing = [s for s in needs if s not in checkout.skill_ids]
            if missing:
                checks.append(
                    Check(label, Status.UPSTREAM_PENDING, f"{', '.join(missing)} not in the CTS skills index")
                )
            else:
                checks.append(Check(label, Status.OK, f"uses {', '.join(needs)}"))
    return checks


_VCP_STATUS = {
    "AVAILABLE": Status.OK,
    "BLOCKED_UPSTREAM": Status.UPSTREAM_PENDING,
    "UNPINNED": Status.WARN,
    "DISABLED": Status.NOT_CONFIGURED,
    "NOT_CONFIGURED": Status.NOT_CONFIGURED,
}


def _vcp_check(label: str, checkout: cts.CtsCheckout, lock: cts.ProfileLock | None, env: Mapping[str, str]) -> Check:
    """VCP shadow monitoring (HERMES-07): on only with the skill at the pinned CTS revision."""
    from .vcp.contract import check_availability
    from .vcp.settings import VcpConfigError, load_vcp_settings

    try:
        settings = load_vcp_settings(env)
    except VcpConfigError as exc:
        return Check(label, Status.ERROR, f"strategies.vcp_intraday: {exc}")
    try:
        feed_configured = load_market_data_settings(env).configured
    except MarketDataConfigError:
        feed_configured = False  # the market_data check reports the error itself
    av = check_availability(checkout, lock, settings, feed_configured=feed_configured)
    return Check(label, _VCP_STATUS[av.capability.value], f"{av.capability.value}: {av.reason}; shadow only, no orders")


def _alpaca_observe_check(settings, boundary_status: Status | None) -> Check:  # noqa: ANN001 - BrokerSettings | None
    """Can the read-only Alpaca adapter run? Never reads keys or contacts Alpaca."""
    name = "capability:alpaca_observe"
    try:
        sdk = importlib.metadata.version("alpaca-py")
    except importlib.metadata.PackageNotFoundError:
        return Check(name, Status.NOT_CONFIGURED,
                     "alpaca-py is not installed; install hermes-trading-runtime[alpaca] where captures run")
    if settings is None:
        return Check(name, Status.NOT_CONFIGURED, f"alpaca-py {sdk} installed; skipped: broker_config is invalid")
    if settings.credentials_file is None:
        return Check(name, Status.NOT_CONFIGURED,
                     f"alpaca-py {sdk} installed; broker.credentials_file is not set, so no capture can run")
    where = "credential_boundary OK" if boundary_status is Status.OK else "see credential_boundary"
    return Check(
        name,
        Status.OK if boundary_status is Status.OK else Status.WARN,
        f"alpaca-py {sdk} installed; read-only captures run as the broker adapter's user "
        f"(`hermes-trading alpaca capture`); {where}. Doctor reads no keys and did not contact Alpaca",
    )


def _broker_checks(env: Mapping[str, str], root: Path | None) -> list[Check]:
    """Broker settings and the credential boundary. Reports names, never values."""
    checks: list[Check] = []
    settings = None
    try:
        settings = load_broker_settings(env, root)
    except BrokerConfigError as exc:
        checks.append(Check("broker_config", Status.ERROR, str(exc)))
    else:
        detail = f"{settings.summary()} [{settings.source}]"
        if settings.warnings:
            checks.append(Check("broker_config", Status.WARN, detail + "; " + "; ".join(settings.warnings)))
        else:
            checks.append(Check("broker_config", Status.OK, detail))

    exposures = []
    names = boundary.exposed_secret_env_names(env)
    if names:
        exposures.append(f"set in this environment: {', '.join(names)}")
    unchecked = []
    if root is not None:
        scan = boundary.scan_profile_config(root)
        if scan.problem:
            unchecked.append(scan.problem)
        if scan.names:
            exposures.append(
                f"{root / 'config.yaml'} passes or sets {', '.join(scan.names)} "
                "(terminal.env_passthrough or an mcp_servers env)"
            )
        in_env = boundary.profile_env_secret_names(root)
        if in_env:
            exposures.append(f"{root / '.env'} assigns {', '.join(in_env)}")
    try:
        hermes_home = protected_roots(env, None)
    except PathConfigError:
        hermes_home = []
    for home_dir in hermes_home:
        in_global = boundary.env_file_secret_names(home_dir / ".env")
        if in_global:
            exposures.append(f"{home_dir / '.env'} assigns {', '.join(in_global)}")
    if exposures:
        checks.append(
            Check(
                "credential_exposure",
                Status.ERROR,
                "broker keys can reach the research agent (" + "; ".join(exposures) + "); "
                "move them to broker.credentials_file (see docs/10-runtime-integration.md)",
            )
        )
    elif unchecked:
        checks.append(Check("credential_exposure", Status.WARN, "could not check: " + "; ".join(unchecked)))
    else:
        scope = (
            "environment, Hermes .env and profile files"
            if root is not None
            else "environment and Hermes .env (no profile root given)"
        )
        checks.append(Check("credential_exposure", Status.OK, f"no broker keys in the research {scope}"))

    boundary_status = None
    if settings is not None:
        result = boundary.check_credentials_file(settings.credentials_file)
        boundary_status = result.status
        checks.append(Check("credential_boundary", result.status, result.detail))
    else:
        checks.append(
            Check("credential_boundary", Status.NOT_CONFIGURED, "skipped: broker_config is invalid")
        )
    checks.append(_alpaca_observe_check(settings, boundary_status))
    return checks


def _time_checks(env: Mapping[str, str], root: Path | None) -> list[Check]:
    """Display / market / schedule zones and the market calendar. Local files only."""
    checks: list[Check] = []
    try:
        settings = load_market_settings(env)
    except MarketConfigError as exc:
        checks.append(Check("time_zones", Status.ERROR, str(exc)))
        checks.append(Check("market_calendar", Status.NOT_CONFIGURED, "skipped: time settings are invalid"))
    else:
        checks.append(
            Check(
                "time_zones",
                Status.OK,
                f"display {settings.display_timezone}; market {settings.market_timezone} [{settings.source}]",
            )
        )
        checks.append(_calendar_check(settings))
    if root is None:
        checks.append(
            Check("schedule_timezone", Status.NOT_CONFIGURED, "no profile root; scheduler zone not compared")
        )
    else:
        zone = schedule_zone_check(root, env)
        status = {True: Status.OK, False: Status.WARN, None: Status.NOT_CONFIGURED}[zone.ok]
        checks.append(Check("schedule_timezone", status, zone.detail))
    return checks


def _calendar_check(settings) -> Check:
    degraded = "market-session work is reported as degraded; a weekday schedule is not a session check"
    provider, reason = build_calendar_provider(settings)
    if provider is None:
        # A provider that was asked for but cannot work yet is not "nothing set".
        status = Status.NOT_CONFIGURED if settings.calendar_provider == "none" else Status.WARN
        return Check("market_calendar", status, f"{reason}; {degraded}")
    if settings.calendar_provider == "alpaca":
        return _alpaca_calendar_check(provider, degraded)
    try:
        start, end = provider.coverage()
    except (CalendarContractError, OSError, ValueError) as exc:
        return Check("market_calendar", Status.ERROR, f"fixture calendar {settings.calendar_fixture}: {exc}")
    return Check(
        "market_calendar",
        Status.WARN,
        f"{provider.name} at {settings.calendar_fixture} covers {start}..{end}; "
        "for tests and offline checks, not a live calendar",
    )



def _alpaca_calendar_check(provider, degraded: str, today=None) -> Check:  # noqa: ANN001 - AlpacaCaptureCalendarProvider
    """Coverage, source capture and capture time of the saved Alpaca calendar. Reads files only."""
    from .market_calendar import LOOKAROUND, MARKET_TZ, CalendarUnavailable

    try:
        start, end = provider.coverage()
    except CalendarUnavailable as exc:
        return Check("market_calendar", Status.WARN, f"Alpaca calendar capture: {exc}; {degraded}")
    except (CalendarContractError, OSError, ValueError) as exc:
        return Check("market_calendar", Status.ERROR, f"Alpaca calendar capture rejected: {exc}; {degraded}")
    detail = f"{provider.name} covers {start}..{end}"
    day = today or datetime.now(MARKET_TZ).date()
    if not start <= day - LOOKAROUND or not day + LOOKAROUND <= end:
        return Check("market_calendar", Status.WARN,
                     f"{detail}; today's lookups need {day - LOOKAROUND}..{day + LOOKAROUND}, so results are "
                     "degraded until a newer capture (`hermes-trading alpaca capture`)")
    return Check("market_calendar", Status.OK, detail + " (saved capture; no network)")


ENTITLEMENT_MAX_AGE_DAYS = 7


def _market_data_checks(env: Mapping[str, str]) -> list[Check]:
    """Market data feed setting and the last saved entitlement check. Local files only.

    Market data is never required for holdings, orders or account captures, so
    nothing here is reported as failing when the feed is not set or not
    entitled; only an invalid setting is an error.
    """
    try:
        settings = load_market_data_settings(env)
    except MarketDataConfigError as exc:
        return [
            Check("market_data", Status.ERROR, f"{exc}; account captures and holdings review do not read this section"),
            Check("market_data_entitlement", Status.NOT_CONFIGURED, "skipped: market_data is invalid"),
        ]
    if settings.feed is None:
        return [
            Check(
                "market_data",
                Status.NOT_CONFIGURED,
                "market_data.feed is not set: holdings review, orders and account captures work without it; "
                f"VCP monitoring and bar captures stay off until a feed ({', '.join(FEEDS)}) is chosen "
                f"[{settings.source}]",
            ),
            Check("market_data_entitlement", Status.NOT_CONFIGURED, "skipped: no feed configured"),
        ]
    note = FEED_PROFILES[settings.feed]["note"]
    adjustment = "" if settings.adjustment else "; bars need market_data.adjustment (or --adjustment)"
    checks = [Check("market_data", Status.OK, f"{settings.summary()}: {note}{adjustment} [{settings.source}]")]
    checks.append(_entitlement_check(env, settings))
    return checks


def _owner_note(path: Path) -> str:
    """Who owns an unreadable file, as far as this user can tell."""
    try:
        uid = path.stat().st_uid
    except OSError:
        return "not readable by this user (a directory on the way is closed; likely the broker adapter's)"
    if uid == os.geteuid():
        return "owned by this user but not readable (check its mode)"
    try:
        import pwd

        who = pwd.getpwuid(uid).pw_name
    except (ImportError, KeyError):
        who = f"uid {uid}"
    return f"owned by another user ({who}) and not readable here"


def _entitlement_check(env: Mapping[str, str], settings) -> Check:  # noqa: ANN001 - MarketDataSettings
    name = "market_data_entitlement"
    how = "run `hermes-trading alpaca market-data check` as the broker adapter's user"
    try:
        state_dir = resolve_paths(env).state_dir
    except PathConfigError as exc:
        return Check(name, Status.NOT_CONFIGURED, f"skipped: {exc}")
    path = state_dir / "raw" / "alpaca" / "market-data" / "entitlement.json"
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Check(name, Status.NOT_CONFIGURED,
                     f"feed {settings.feed} not checked yet in {state_dir}; {how}. Doctor reads no keys. "
                     "The result is private to the user who ran the check: run doctor as that user to see it")
    except PermissionError:
        return Check(name, Status.WARN, f"{path} is {_owner_note(path)}; "
                                        "run doctor as the user who ran the check to see the saved result")
    except (OSError, ValueError) as exc:
        return Check(name, Status.WARN, f"{path} is unreadable ({exc.__class__.__name__}); {how}")
    if not isinstance(saved, dict):
        return Check(name, Status.WARN, f"{path} is not a JSON object; {how}")
    when = saved.get("checked_at") or "?"
    if saved.get("feed") != settings.feed:
        return Check(name, Status.WARN, f"last check ({when}) was for feed {saved.get('feed')!r}, "
                                        f"the setting is now {settings.feed}; {how}")
    age_days = None
    try:
        checked = datetime.fromisoformat(str(saved.get("checked_at")).replace("Z", "+00:00"))
        if checked.tzinfo is not None:
            age = (datetime.now(timezone.utc) - checked).total_seconds() / 86400
            # More than 5 minutes in the future (beyond clock skew) is not a usable check time.
            age_days = max(age, 0.0) if age >= -300 / 86400 else None
    except (ValueError, TypeError):
        pass
    outcome = saved.get("outcome")
    scope = f"latest bars on feed {settings.feed} ({saved.get('credentials_environment') or '?'} keys), checked {when}"
    if outcome == "entitled":
        stale = age_days is None or age_days > ENTITLEMENT_MAX_AGE_DAYS
        detail = f"entitled to {scope}; Paper access is not proof of real-time SIP data"
        return Check(name, Status.WARN if stale else Status.OK,
                     detail + (f"; check time unknown or older than {ENTITLEMENT_MAX_AGE_DAYS} days, {how}"
                               if stale else ""))
    if outcome == "not_entitled":
        return Check(name, Status.WARN, f"NOT entitled to {scope}; nothing falls back to another feed. "
                                        "Change market_data.feed or the data subscription")
    return Check(name, Status.WARN, f"last check did not settle it ({outcome}) for {scope}: {saved.get('detail')}")


def _network_checks(network: bool, probes: Mapping[str, Probe]) -> list[Check]:
    if not network:
        return [Check("network", Status.NOT_CONFIGURED, "not requested; key-free mode (use --network)")]
    if not probes:
        return [Check("network", Status.NOT_CONFIGURED, "no connections configured to check")]
    checks = []
    for name, probe in probes.items():
        try:
            probe()
        except Exception as exc:  # noqa: BLE001 - any probe failure is a failed connection
            checks.append(
                Check(f"network:{name}", Status.CONNECTION_FAILED, f"{exc.__class__.__name__}: {exc}")
            )
        else:
            checks.append(Check(f"network:{name}", Status.OK, "connection check passed"))
    return checks


def run_doctor(
    env: Mapping[str, str] | None = None,
    *,
    profile_root: Path | None = None,
    network: bool = False,
    probes: Mapping[str, Probe] | None = None,
    strict: bool = False,
) -> DoctorReport:
    env = dict(os.environ) if env is None else env
    report = DoctorReport()
    report.checks.append(_python_check())
    report.checks.append(_install_check())
    try:
        root = _profile_root(env, profile_root)
    except PathConfigError as exc:
        report.checks.append(Check("profile_lock", Status.ERROR, str(exc)))
        root, lock = None, None
    else:
        lock_check, lock = _lock_check(root)
        report.checks.append(lock_check)
    report.checks.extend(_path_checks(env, root))
    cts_check, checkout = _cts_check(env, lock, strict)
    report.checks.append(cts_check)
    report.checks.extend(_capability_checks(checkout, cts_check.status, env, lock))
    report.checks.extend(_broker_checks(env, root))
    report.checks.extend(_time_checks(env, root))
    report.checks.extend(_market_data_checks(env))
    report.checks.extend(_network_checks(network, probes or {}))
    return report


def render_text(report: DoctorReport) -> str:
    width = max(len(c.name) for c in report.checks)
    lines = [f"hermes-trading-runtime {__version__} doctor", ""]
    for c in report.checks:
        lines.append(f"  {c.status.value:<17} {c.name:<{width}}  {c.detail}")
    lines.append("")
    used = {c.status for c in report.checks}
    for status, text in STATUS_LEGEND.items():
        if status in used:
            lines.append(f"  {status.value}: {text}")
    lines.append("")
    lines.append("Result: " + ("FAIL" if report.exit_code else "PASS"))
    lines.append("Note: a passing doctor does not authorize order execution.")
    return "\n".join(lines)
