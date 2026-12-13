"""Market calendar contract and session resolution (HERMES-03b).

Market sessions are decided in America/New_York from a calendar provider,
never from the weekday or from the zone the scheduler fires in. A provider
returns a ``CalendarWindow``: the date range it vouches for and the trading
sessions inside it. A date inside the range with no session is a closed day;
a date outside the range is unknown. The shape follows Alpaca
``GET /v2/calendar`` (``date``, ``open``, ``close`` in New York time) so the
Alpaca adapter (HERMES-04a) can implement the same contract.

Without a provider, or when it fails or breaks the contract, the result is
``degraded``: market-dependent work is unverified, and a weekday cron alone is
not taken as proof that the market is open.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

import yaml

MARKET_TIMEZONE = "America/New_York"
MARKET_TZ = ZoneInfo(MARKET_TIMEZONE)
REGULAR_CLOSE = time(16, 0)
# The longest US equity closure is a few days (holiday + weekend); a week on
# each side always reaches the previous and the next session.
LOOKAROUND = timedelta(days=7)
JOB_KINDS = ("before_open", "after_close")


class CalendarUnavailable(RuntimeError):
    """The provider cannot answer for the requested range."""


class CalendarContractError(ValueError):
    """The provider's data breaks the calendar contract."""


@dataclass(frozen=True)
class Session:
    date: date
    open: datetime  # timezone-aware
    close: datetime  # timezone-aware

    @property
    def early_close(self) -> bool:
        return self.close.astimezone(MARKET_TZ).time() < REGULAR_CLOSE

    def to_dict(self) -> dict:
        return {
            "date": self.date.isoformat(),
            "open": self.open.astimezone(MARKET_TZ).isoformat(),
            "close": self.close.astimezone(MARKET_TZ).isoformat(),
            "early_close": self.early_close,
        }


@dataclass(frozen=True)
class CalendarWindow:
    start: date  # coverage, inclusive
    end: date
    sessions: tuple[Session, ...]


class CalendarProvider(Protocol):
    name: str

    def sessions(self, start: date, end: date) -> CalendarWindow: ...


def validate_window(window: CalendarWindow, start: date, end: date) -> CalendarWindow:
    """Check a provider answer against the contract; return it sorted."""
    if window.start > start or window.end < end:
        raise CalendarContractError(
            f"window {window.start}..{window.end} does not cover the requested {start}..{end}"
        )
    seen: set[date] = set()
    for s in window.sessions:
        if s.open.tzinfo is None or s.close.tzinfo is None:
            raise CalendarContractError(f"session {s.date}: open/close have no timezone")
        if s.date in seen:
            raise CalendarContractError(f"duplicate session for {s.date}")
        seen.add(s.date)
        if not window.start <= s.date <= window.end:
            raise CalendarContractError(f"session {s.date} is outside the window {window.start}..{window.end}")
        o, c = s.open.astimezone(MARKET_TZ), s.close.astimezone(MARKET_TZ)
        if o.date() != s.date or c.date() != s.date:
            raise CalendarContractError(f"session {s.date}: open/close fall on another New York date")
        if o >= c:
            raise CalendarContractError(f"session {s.date}: open {o.time()} is not before close {c.time()}")
    return CalendarWindow(window.start, window.end, tuple(sorted(window.sessions, key=lambda s: s.date)))


def _as_date(value: object, where: str) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise CalendarContractError(f"{where}={value!r} is not a date (YYYY-MM-DD)")


def _as_time(value: object, where: str) -> time:
    if isinstance(value, str):
        try:
            parsed = time.fromisoformat(value)
        except ValueError:
            pass
        else:
            if parsed.tzinfo is not None:
                raise CalendarContractError(
                    f"{where}={value!r}: give New York wall-clock time without an offset"
                )
            return parsed
    raise CalendarContractError(f"{where}={value!r} is not a time (HH:MM, quoted)")


class FixtureCalendarProvider:
    """Calendar read from a YAML file. For tests and offline checks only.

    Format: ``source``, ``market_timezone`` (must be America/New_York),
    ``coverage: {start, end}`` and ``sessions: [{date, open, close}]`` with
    open/close as New York wall-clock times.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._window: CalendarWindow | None = None
        self._source = "unknown"

    @property
    def name(self) -> str:
        if self._window is None:
            try:
                self._load()
            except Exception:  # noqa: BLE001 - a name must never raise; _load reports the error
                pass
        return f"fixture:{self._source}"

    def _load(self) -> CalendarWindow:
        if self._window is not None:
            return self._window
        try:
            data = yaml.safe_load(self.path.read_text())
        except yaml.YAMLError as exc:
            raise CalendarContractError(f"{self.path}: not valid YAML ({exc.__class__.__name__})") from exc
        except UnicodeDecodeError as exc:
            raise CalendarContractError(f"{self.path}: not UTF-8 text") from exc
        if not isinstance(data, Mapping):
            raise CalendarContractError(f"{self.path}: expected a mapping")
        zone = data.get("market_timezone")
        if zone != MARKET_TIMEZONE:
            raise CalendarContractError(f"{self.path}: market_timezone must be {MARKET_TIMEZONE}, got {zone!r}")
        coverage = data.get("coverage")
        if not isinstance(coverage, Mapping):
            raise CalendarContractError(f"{self.path}: coverage {{start, end}} is required")
        start = _as_date(coverage.get("start"), "coverage.start")
        end = _as_date(coverage.get("end"), "coverage.end")
        rows = data.get("sessions")
        if not isinstance(rows, list):
            raise CalendarContractError(f"{self.path}: sessions must be a list")
        sessions = []
        for i, row in enumerate(rows):
            if not isinstance(row, Mapping):
                raise CalendarContractError(f"{self.path}: sessions[{i}] must be a mapping")
            day = _as_date(row.get("date"), f"sessions[{i}].date")
            o = datetime.combine(day, _as_time(row.get("open"), f"sessions[{i}].open"), MARKET_TZ)
            c = datetime.combine(day, _as_time(row.get("close"), f"sessions[{i}].close"), MARKET_TZ)
            sessions.append(Session(day, o, c))
        window = validate_window(CalendarWindow(start, end, tuple(sessions)), start, end)
        self._source = str(data.get("source") or self.path.name)
        self._window = window
        return window

    def coverage(self) -> tuple[date, date]:
        w = self._load()
        return w.start, w.end

    def sessions(self, start: date, end: date) -> CalendarWindow:
        full = self._load()
        if start < full.start or end > full.end:
            raise CalendarUnavailable(
                f"{self.path}: {start}..{end} is outside the fixture coverage {full.start}..{full.end}"
            )
        return CalendarWindow(start, end, tuple(s for s in full.sessions if start <= s.date <= end))


@dataclass(frozen=True)
class MarketSession:
    status: str  # ok | degraded
    reason: str
    checked_at: datetime
    provider: str
    market_date: date
    phase: str  # pre_open | open | after_close | closed_day | unknown
    session: Session | None = None
    last_completed: Session | None = None
    next_session: Session | None = None

    def to_dict(self) -> dict:
        def _s(s: Session | None):
            return s.to_dict() if s else None

        return {
            "status": self.status,
            "reason": self.reason,
            "checked_at": self.checked_at.astimezone(timezone.utc).isoformat(),
            "provider": self.provider,
            "market_timezone": MARKET_TIMEZONE,
            "market_date": self.market_date.isoformat(),
            "phase": self.phase,
            "session": _s(self.session),
            "last_completed": _s(self.last_completed),
            "next_session": _s(self.next_session),
        }


def _require_aware(now: datetime) -> None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("market_session needs a timezone-aware time")


def _name_after(provider: CalendarProvider, fallback: str) -> str:
    """The provider's name after a failed lookup (it may have switched back from an older capture)."""
    try:
        return str(getattr(provider, "name", fallback))
    except Exception:  # noqa: BLE001 - a name is only a label
        return fallback


def market_session(now: datetime, provider: CalendarProvider | None, *, unavailable: str = "") -> MarketSession:
    """Resolve the New York market state at ``now`` from ``provider``.

    For a scheduled job pass the time it was scheduled for, not the time it
    actually ran: Hermes runs a missed job once, late (after a sleep or a
    gateway restart), and resolving at the run time would move an
    after-close review past the session it was meant for.
    """
    _require_aware(now)
    try:
        local = now.astimezone(MARKET_TZ)
    except OverflowError:
        local = now
    today = local.date()

    def degraded(reason: str, name: str) -> MarketSession:
        return MarketSession("degraded", reason, now, name, today, "unknown")

    if provider is None:
        return degraded(unavailable or "market calendar not configured", "none")
    name = provider.__class__.__name__
    try:
        start, end = today - LOOKAROUND, today + LOOKAROUND
        name = str(getattr(provider, "name", name))
        window = validate_window(provider.sessions(start, end), start, end)
        name = str(getattr(provider, "name", name))  # a provider may answer from another source (older capture)
    except CalendarContractError as exc:
        return degraded(f"calendar contract violation: {exc}", _name_after(provider, name))
    except Exception as exc:  # noqa: BLE001 - any provider failure degrades, never guesses
        return degraded(f"calendar unavailable: {exc.__class__.__name__}: {exc}", _name_after(provider, name))

    session = next((s for s in window.sessions if s.date == today), None)
    completed = [s for s in window.sessions if s.close <= now]
    upcoming = [s for s in window.sessions if s.open > now]
    if session is None:
        phase = "closed_day"
    elif now < session.open:
        phase = "pre_open"
    elif now < session.close:
        phase = "open"
    else:
        phase = "after_close"
    if not completed or not upcoming:
        return degraded(f"no previous or next session within {start}..{end}", name)
    return MarketSession(
        "ok", "", now, name, today, phase, session, completed[-1], upcoming[0]
    )


@dataclass(frozen=True)
class JobTarget:
    kind: str
    status: str  # ok | degraded
    processing_session: date | None
    posture_basis: date | None
    note: str

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "status": self.status,
            "processing_session": self.processing_session.isoformat() if self.processing_session else None,
            "posture_basis": self.posture_basis.isoformat() if self.posture_basis else None,
            "note": self.note,
        }


def job_target(kind: str, view: MarketSession) -> JobTarget:
    """Which session a scheduled job works on, and which close it rests on.

    ``before_open``: the session it prepares for (today's, or the next one on
    a closed day) and the posture basis, the latest completed close.
    ``after_close``: today's session once it has closed; otherwise none, and
    the latest completed close is the basis.
    """
    if kind not in JOB_KINDS:
        raise ValueError(f"unknown job kind {kind!r}; expected one of {', '.join(JOB_KINDS)}")
    if view.status != "ok":
        return JobTarget(
            kind,
            "degraded",
            None,
            None,
            f"market session unverified ({view.reason}); a weekday schedule alone does not "
            "establish a trading session",
        )
    basis = view.last_completed.date if view.last_completed else None
    if kind == "before_open":
        if view.phase in ("pre_open", "open"):
            note = "session already open; this run is late" if view.phase == "open" else ""
            if view.session and view.session.early_close:
                note = (note + "; " if note else "") + f"early close at {view.session.close.astimezone(MARKET_TZ):%H:%M} ET"
            return JobTarget(kind, "ok", view.session.date, basis, note)
        nxt = view.next_session
        why = "no session" if view.phase == "closed_day" else "today's session already closed"
        note = f"{why} on {view.market_date}; research only for the next session {nxt.date}"
        return JobTarget(kind, "ok", nxt.date, basis, note)
    if view.phase == "after_close":
        note = "early close" if view.session.early_close else ""
        return JobTarget(kind, "ok", view.session.date, view.session.date, note)
    if view.phase == "closed_day":
        return JobTarget(
            kind,
            "ok",
            None,
            basis,
            f"no session on {view.market_date}; nothing new to review "
            "(resolved at the time given; for a late run give the scheduled time)",
        )
    return JobTarget(kind, "ok", None, basis, f"session on {view.market_date} has not closed yet")


# --- Alpaca calendar captures (issue #26) ----------------------------------------------

CAPTURE_SUBDIR = ("raw", "alpaca", "captures")


class AlpacaCaptureCalendarProvider:
    """Calendar read from a saved Alpaca capture (`hermes-trading alpaca capture`).

    Uses no credentials and no network. The capture's ``calendar`` operation
    must be complete, its one page must match the hash in the manifest, and
    the coverage is the ``start``..``end`` that was requested from
    ``GET /v2/calendar``; a date in that range with no row is a confirmed
    closure. ``source`` is a capture directory, or the captures root, where
    the newest capture with a complete calendar is used.
    """

    def __init__(self, source: Path, *, pick_latest: bool) -> None:
        self.source = Path(source)
        self.pick_latest = pick_latest
        self._window: CalendarWindow | None = None
        self.capture_id: str | None = None
        self.captured_at: str | None = None
        self.environment: str | None = None

    @property
    def name(self) -> str:
        if self._window is None:
            try:
                self._load()
            except Exception:  # noqa: BLE001 - a name must never raise; _load reports the error
                pass
        if self.capture_id is None:
            return "alpaca-capture:unknown"
        return f"alpaca-capture:{self.capture_id} (captured {self.captured_at}, {self.environment})"

    def _complete_captures(self) -> list[Path]:
        """Captures with a complete calendar, newest first (ids start with the UTC start time)."""
        try:
            names = sorted((d.name for d in self.source.iterdir() if d.is_dir()), reverse=True)
        except OSError as exc:
            raise CalendarUnavailable(f"{self.source}: no Alpaca captures ({exc.__class__.__name__})") from exc
        found = []
        for name in names:
            try:
                manifest = json.loads((self.source / name / "manifest.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            op = ((manifest.get("operations") or {}).get("calendar") or {}) if isinstance(manifest, dict) else {}
            if isinstance(op, Mapping) and op.get("status") == "complete" and op.get("complete") is True:
                found.append(self.source / name)
        if not found:
            raise CalendarUnavailable(f"{self.source}: no capture with a complete calendar; run "
                                      "`hermes-trading alpaca capture` with the calendar operation")
        return found

    def _load(self, cap: Path | None = None) -> CalendarWindow:
        if self._window is not None:
            return self._window
        if cap is None:
            cap = self._complete_captures()[0] if self.pick_latest else self.source
        try:
            manifest = json.loads((cap / "manifest.json").read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise CalendarUnavailable(f"{cap}: no manifest.json; not a finished capture") from exc
        except (OSError, ValueError) as exc:
            raise CalendarContractError(f"{cap}/manifest.json is unreadable ({exc.__class__.__name__})") from exc
        if not isinstance(manifest, Mapping):
            raise CalendarContractError(f"{cap}/manifest.json is not an object")
        op = (manifest.get("operations") or {}).get("calendar") or {}
        if op.get("status") != "complete" or op.get("complete") is not True:
            raise CalendarUnavailable(f"capture {cap.name}: calendar was not read completely "
                                      f"(status {op.get('status', 'not requested')})")
        params = op.get("params") or {}
        start = _as_date(params.get("start"), "calendar.params.start")
        end = _as_date(params.get("end"), "calendar.params.end")
        if start > end:
            raise CalendarContractError(f"capture {cap.name}: calendar range {start}..{end} is reversed")
        pages = [f for f in manifest.get("files") or [] if isinstance(f, Mapping) and f.get("operation") == "calendar"]
        if len(pages) != 1:
            raise CalendarContractError(f"capture {cap.name}: expected one calendar page, found {len(pages)}")
        page = pages[0]
        try:
            body = (cap / str(page.get("path"))).read_bytes()
        except OSError as exc:
            raise CalendarContractError(f"capture {cap.name}: calendar page cannot be read") from exc
        if hashlib.sha256(body).hexdigest() != page.get("sha256"):
            raise CalendarContractError(f"capture {cap.name}: calendar page does not match the manifest hash")
        try:
            rows = json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise CalendarContractError(f"capture {cap.name}: calendar page is not JSON") from exc
        if not isinstance(rows, list):
            raise CalendarContractError(f"capture {cap.name}: calendar page is not a list")
        sessions: dict[date, Session] = {}
        for i, row in enumerate(rows):
            if not isinstance(row, Mapping):
                raise CalendarContractError(f"capture {cap.name}: calendar[{i}] is not an object")
            day = _as_date(row.get("date"), f"calendar[{i}].date")
            o = datetime.combine(day, _as_time(row.get("open"), f"calendar[{i}].open"), MARKET_TZ)
            c = datetime.combine(day, _as_time(row.get("close"), f"calendar[{i}].close"), MARKET_TZ)
            if not start <= day <= end:
                raise CalendarContractError(f"capture {cap.name}: session {day} is outside the requested "
                                            f"{start}..{end}")
            if day in sessions:
                kind = "duplicate" if (sessions[day].open, sessions[day].close) == (o, c) else "conflicting"
                raise CalendarContractError(f"capture {cap.name}: {kind} rows for {day}")
            sessions[day] = Session(day, o, c)
        window = validate_window(CalendarWindow(start, end, tuple(sessions.values())), start, end)
        self.capture_id = str(manifest.get("capture_id") or cap.name)
        self.captured_at = str(page.get("received_at") or manifest.get("finished_at"))
        self.environment = str(manifest.get("environment"))
        # Kept with the window: sessions() may report an older capture for one
        # request and must report this one again for the next.
        self._identity = (self.capture_id, self.captured_at, self.environment)
        self._window = window
        return window

    def coverage(self) -> tuple[date, date]:
        w = self._load()
        return w.start, w.end

    def sessions(self, start: date, end: date) -> CalendarWindow:
        full = self._load()
        self.capture_id, self.captured_at, self.environment = self._identity
        if (start < full.start or end > full.end) and self.pick_latest:
            # The newest capture may start too late for a run about an earlier date (a late job):
            # use the newest older capture that covers the whole request, never a mix of captures.
            for cap in self._complete_captures()[1:]:
                older = AlpacaCaptureCalendarProvider(cap, pick_latest=False)
                try:
                    window = older._load(cap)
                except (CalendarUnavailable, CalendarContractError):
                    continue
                if window.start <= start and end <= window.end:
                    self.capture_id, self.captured_at, self.environment = older._identity
                    full = window
                    break
        if start < full.start or end > full.end:
            raise CalendarUnavailable(
                f"capture {self.capture_id}: {start}..{end} is outside its coverage {full.start}..{full.end}"
            )
        return CalendarWindow(start, end, tuple(s for s in full.sessions if start <= s.date <= end))
