"""Build the CTS ``vcp-intraday-entry`` input snapshot from verified bars (HERMES-07).

Input is one ``verified_ohlcv`` series (HERMES-04b: one feed, one adjustment,
one timeframe) and calendar sessions from the market calendar contract
(HERMES-03b). The snapshot follows the CTS input contract
(``references/input-contract.md``, schema_version 1.0):

* only completed regular-session 5-minute bars: a bar counts when its end
  (start + 5 min) is at or before both ``as_of`` and ``received_at``. A bar the
  provider returned before its end is provisional and dropped, whatever the
  clock boundary says;
* the current session from its open up to the last completed bar, with no
  missing slot, and nothing at or after the session's own close (half days
  included);
* the 20 most recent *full* sessions before it (early closes do not count),
  each with every regular slot. A missing slot makes the result
  ``DATA_INSUFFICIENT``; an older day is never substituted and nothing is
  interpolated;
* timestamps with the New York offset taken from the calendar session, so
  DST is never guessed.

This is a pre-check: CTS checks the same contract again and stays the judge.
"""
from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from ..market_calendar import MARKET_TZ, Session

SCHEMA_VERSION = "1.0"
SLOT = timedelta(minutes=5)
TIMEFRAME = "5Min"
REFERENCE_SESSIONS = 20
SOURCE_MAX = 128  # CTS input contract limit for the source label


@dataclass(frozen=True)
class FrozenLevels:
    """Levels frozen before the open. Copied verbatim; never adjusted during the session."""

    pivot: str
    stop: str
    max_entry: str
    frozen_at: str

    def to_dict(self) -> dict:
        return {"pivot": self.pivot, "stop": self.stop, "max_entry": self.max_entry, "frozen_at": self.frozen_at}


@dataclass
class SnapshotResult:
    status: str  # READY | DATA_INSUFFICIENT | INVALID
    reason: str | None = None
    snapshot: dict | None = None
    problems: list[str] = field(default_factory=list)
    reference_sessions: list[str] = field(default_factory=list)
    dropped_provisional: int = 0


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must carry a UTC offset")
    return value


def _ny(value: datetime) -> str:
    return value.astimezone(MARKET_TZ).isoformat()


def _number(text: object) -> int | float:
    try:
        d = Decimal(str(text))
    except InvalidOperation as exc:
        raise ValueError(f"not a number: {text!r}") from exc
    if not d.is_finite():
        raise ValueError(f"not a finite number: {text!r}")
    return int(d) if d == d.to_integral_value() else float(d)


def _slots(s: Session) -> list[datetime]:
    out, t = [], s.open
    while t + SLOT <= s.close:
        out.append(t)
        t += SLOT
    return out


def _parse_bar_time(raw: object) -> datetime:
    text = str(raw)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def build_snapshot(
    *,
    symbol: str,
    session: Session,
    calendar_sessions: Sequence[Session],
    series: dict,
    levels: FrozenLevels,
    as_of: datetime,
    received_at: datetime,
    expected_feed: str,
    expected_adjustment: str,
) -> SnapshotResult:
    _aware(as_of, "as_of")
    _aware(received_at, "received_at")
    for key, want, reason in (("feed", expected_feed, "FEED_MISMATCH"),
                              ("adjustment", expected_adjustment, "ADJUSTMENT_MISMATCH"),
                              ("timeframe", TIMEFRAME, "TIMEFRAME_MISMATCH")):
        if series.get(key) != want:
            return SnapshotResult("INVALID", reason, problems=[f"{key} is {series.get(key)!r}, session uses {want!r}"])
    if series.get("symbol") not in (None, symbol):
        return SnapshotResult("INVALID", "SYMBOL_MISMATCH", problems=[f"series is for {series.get('symbol')!r}"])
    if received_at < as_of:
        return SnapshotResult("INVALID", "RECEIVED_BEFORE_AS_OF",
                              problems=[f"received_at {_ny(received_at)} is before as_of {_ny(as_of)}"])

    by_start: dict[datetime, dict] = {}
    for row in series.get("bars") or []:
        try:
            start = _parse_bar_time(row["t"])
            _aware(start, "bar t")
            values = tuple(_number(row[k]) for k in ("o", "h", "l", "c", "v"))
        except (KeyError, TypeError, ValueError) as exc:
            return SnapshotResult("INVALID", "MALFORMED_BAR", problems=[f"bar {row!r:.120}: {exc}"])
        prior = by_start.get(start)
        if prior is not None:
            if tuple(_number(prior[k]) for k in ("o", "h", "l", "c", "v")) != values:
                # CTS fails closed on this too; never let the order of rows pick a value.
                return SnapshotResult("INVALID", "CONFLICTING_DUPLICATE_BAR",
                                      problems=[f"two different bars for {_ny(start)}"])
            continue
        by_start[start] = row

    cutoff = min(as_of, received_at)
    result = SnapshotResult("READY")

    # Current session: open .. last completed slot, stopping at its own close.
    current: list[datetime] = []
    for start in _slots(session):
        if start + SLOT > cutoff:
            if start in by_start:
                result.dropped_provisional += 1
            continue
        current.append(start)
    missing_now = [s for s in current if s not in by_start]
    if missing_now:
        result.status, result.reason = "DATA_INSUFFICIENT", "SESSION_SLOT_MISSING"
        result.problems.append(f"{symbol} {session.date} slot {_ny(missing_now[0])} is missing")
        return result

    prior_full = [s for s in calendar_sessions if s.date < session.date and not s.early_close]
    prior_full.sort(key=lambda s: s.date)
    reference = prior_full[-REFERENCE_SESSIONS:]
    if len(reference) < REFERENCE_SESSIONS:
        result.status, result.reason = "DATA_INSUFFICIENT", "REFERENCE_SESSIONS_UNAVAILABLE"
        result.problems.append(f"only {len(reference)} full sessions before {session.date} in the calendar")
        return result
    ref_starts: list[datetime] = []
    for s in reference:
        for start in _slots(s):
            if start not in by_start:
                result.status, result.reason = "DATA_INSUFFICIENT", "REFERENCE_SLOT_MISSING"
                result.problems.append(f"reference session {s.date} slot {_ny(start)} is missing")
                return result
            ref_starts.append(start)
    result.reference_sessions = [s.date.isoformat() for s in reference]

    bars = []
    for start in ref_starts + current:
        row = by_start[start]
        bars.append({
            "start": _ny(start),
            "open": _number(row["o"]), "high": _number(row["h"]), "low": _number(row["l"]),
            "close": _number(row["c"]), "volume": _number(row["v"]),
        })
    # CTS accepts a source label of up to 128 characters; capture IDs are
    # summarised by count and a short hash, not listed.
    captures = sorted(series.get("sources") or [])
    digest = hashlib.sha256("\n".join(captures).encode()).hexdigest()[:12]
    source = (f"{series.get('provider')} {expected_feed}/{expected_adjustment} {TIMEFRAME} RTH; "
              f"{len(captures)} capture(s) {digest}")
    result.snapshot = {
        "schema_version": SCHEMA_VERSION,
        "symbol": symbol,
        "session": session.date.isoformat(),
        "source": source[:SOURCE_MAX],
        "frozen_at": levels.frozen_at,
        "as_of": _ny(as_of),
        "received_at": _ny(received_at),
        "pivot": _number(levels.pivot),
        "stop": _number(levels.stop),
        "max_entry": _number(levels.max_entry),
        "bars": bars,
    }
    return result
