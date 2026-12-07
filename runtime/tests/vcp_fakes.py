"""Test-only helpers for the VCP shadow scaffold (HERMES-07).

Nothing here is a market signal. Bars are synthetic, sessions are built by
hand, and ``FakeEvaluator`` stands in for the CTS ``vcp-intraday-entry``
judge, which the pinned CTS revision does not ship yet.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from hermes_trading_runtime.market_calendar import MARKET_TZ, Session

SLOT = timedelta(minutes=5)


def session(day: date, close: time = time(16, 0)) -> Session:
    return Session(
        date=day,
        open=datetime.combine(day, time(9, 30), MARKET_TZ),
        close=datetime.combine(day, close, MARKET_TZ),
    )


def prior_weekdays(day: date, count: int) -> list[date]:
    out: list[date] = []
    d = day
    while len(out) < count:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            out.append(d)
    return sorted(out)


def slots(s: Session, until: datetime | None = None) -> list[datetime]:
    out = []
    t = s.open
    end = s.close if until is None else min(s.close, until)
    while t + SLOT <= end:
        out.append(t)
        t += SLOT
    return out


def bar(start: datetime, price: str = "100", volume: int = 1000) -> dict:
    p = Decimal(price)
    return {
        "t": start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "o": str(p), "h": str(p + 1), "l": str(p - 1), "c": str(p), "v": volume,
    }


def series(bars: Iterable[dict], *, feed: str = "iex", adjustment: str = "raw",
           timeframe: str = "5Min", symbol: str = "TEST") -> dict:
    """The shape ``verified_ohlcv`` returns."""
    return {"provider": "alpaca", "feed": feed, "adjustment": adjustment, "timeframe": timeframe,
            "symbol": symbol, "price_basis": "market_data", "bars": list(bars),
            "sources": ["cap-test"], "windows": [], "start": "", "end": ""}


@dataclass
class Clock:
    now: datetime
    steps: list[timedelta] = field(default_factory=list)

    def __call__(self) -> datetime:
        current = self.now
        if self.steps:
            self.now = self.now + self.steps.pop(0)
        return current

    def advance(self, delta: timedelta) -> None:
        self.now += delta


@dataclass
class FakeEvaluator:
    """Returns canned CTS-shaped results; records each call. Test-only."""

    results: list[dict]
    calls: list[dict] = field(default_factory=list)
    on_call: Callable[[], None] | None = None
    revision: str = "f" * 40

    def evaluate(self, snapshot: dict, *, mode: str, planner=None, screener=None, claim_dir=None):  # noqa: ANN001
        from hermes_trading_runtime.vcp.contract import EvalOutcome

        self.calls.append({"snapshot": snapshot, "mode": mode, "claim_dir": claim_dir})
        if self.on_call:
            self.on_call()
        return EvalOutcome(result=dict(self.results.pop(0)), exit_code=0, stderr="")


@dataclass
class FakeData:
    """Returns (series, as_of, received_at) for every fetch. Test-only."""

    payload: Callable[[], tuple[dict, datetime, datetime]]
    calls: int = 0

    def fetch(self, *, symbol: str, session_date: date, feed: str, adjustment: str):  # noqa: ANN001
        from hermes_trading_runtime.vcp.runner import FetchedBars

        self.calls += 1
        s, as_of, received = self.payload()
        return FetchedBars(series=s, as_of=as_of, received_at=received)
