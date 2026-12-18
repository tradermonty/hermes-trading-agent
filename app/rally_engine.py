"""Replay CTS Failed Rally events against adjusted daily bars, with no broker access.

All percentages in results are percentage points. Funding uses entry notional and
calendar days (ACT/365). Costs apply to the actual value of each leg. The price
series already incorporates dividends when using the skill's FMP source.
"""
from __future__ import annotations

import csv
import math
import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import pairwise
from pathlib import Path
from statistics import fmean, stdev

INITIAL = 100_000.0
HOLDS = (3, 5, 10, 15, 20)
RULES = ("day", "week")


@dataclass
class _Data:
    start: str
    dates: list[str]
    ordinals: list[int]
    bars: dict[tuple[str, str], tuple[float, float]]
    entries: dict[tuple[str, int], list[tuple[str, str]]]


def _rows(path: Path, required: set[str]):
    with path.open(encoding="utf-8-sig", newline="") as src:
        reader = csv.DictReader(src, strict=True)
        fields = reader.fieldnames or []
        if len(set(fields)) != len(fields) or not required.issubset(fields):
            raise ValueError(f"Invalid {path.name} schema")
        for row in reader:
            if None in row or any(not row[key] for key in required):
                raise ValueError(f"Malformed {path.name} row")
            if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,19}", row["symbol"]):
                raise ValueError(f"Invalid ticker in {path.name}")
            yield row


def _day(value: str) -> date:
    d = date.fromisoformat(value)
    if d.isoformat() != value:
        raise ValueError("Expected YYYY-MM-DD")
    return d


def load_data(directory: Path, sessions: list[str], start: str, end: str) -> _Data:
    """Read the full, untruncated outputs once. Keep the signal and release dates distinct."""
    if _day(start) >= _day(end) or sessions != sorted(set(sessions)):
        raise ValueError("Invalid dates or session ordering")
    if any(_day(day).weekday() > 4 for day in sessions):
        raise ValueError("Unexpected weekend session")
    dates = [d for d in sessions if start <= d <= end]
    if len(dates) < 2:
        raise ValueError("At least two sessions are required")
    calendar = set(sessions)
    bars = {}
    for row in _rows(directory / "prices.csv", {"symbol", "date", "open", "close"}):
        day = row["date"]
        _day(day)
        if day < start or day > end:
            continue
        key = (row["symbol"], day)
        if day not in calendar or key in bars:
            raise ValueError("Unexpected or duplicate price date")
        prices = float(row["open"]), float(row["close"])
        if not all(math.isfinite(v) and v > 0 for v in prices):
            raise ValueError("Expected finite positive prices")
        bars[key] = prices
    if {d for _, d in bars} != set(dates):
        raise ValueError("Missing price coverage for the requested period")

    entries = defaultdict(list)
    seen = set()
    for row in _rows(directory / "signals.csv", {"symbol", "rule", "heat", "signal", "release"}):
        symbol, rule = row["symbol"], row["rule"]
        signal, release = row["signal"], row["release"]
        if rule not in RULES or row["heat"].lower() not in {"true", "false"}:
            raise ValueError("Invalid signal type or heat flag")
        _day(release)
        if row["heat"].lower() != "true" or not start <= release <= end:
            continue
        # On a holiday Friday, the last session can be Thursday but the
        # weekly event is unavailable until Friday. Never enter at the signal close.
        stamp = _day(signal)
        available = stamp if rule == "day" else stamp + timedelta(days=4 - stamp.weekday())
        idx = bisect_right(sessions, release)
        if not idx or sessions[idx - 1] != signal or release != available.isoformat():
            raise ValueError("Invalid signal or release date")
        if signal >= start and (symbol, signal) not in bars:
            raise ValueError("Missing signal bar")
        event = (rule, symbol, release)
        if event in seen:
            raise ValueError("Duplicate signal")
        seen.add(event)
        entry = bisect_right(dates, release)
        if entry < len(dates):
            entries[rule, entry].append((symbol, release))
    return _Data(start, dates, [_day(d).toordinal() for d in dates], bars, dict(entries))


@dataclass
class _Short:
    release: str
    index: int
    price: float
    notional: float


def simulate(data: _Data, rule: str, hold: int, cost_bps: float, borrow_pct: float) -> dict:
    """Exit at the open H sessions after entry, or at the last close for truncated trades."""
    if rule not in RULES or type(hold) is not int or hold not in HOLDS:
        raise ValueError("Unsupported Failed Rally variant")
    if any(type(x) not in (int, float) or not math.isfinite(x) or x < 0
           for x in (cost_bps, borrow_pct)):
        raise ValueError("Expected nonnegative finite costs")
    fee = cost_bps / 10_000
    dates, days = data.dates, data.ordinals
    book: dict[str, _Short] = {}
    nav, dd, trades = [], [], []
    settled = peak = INITIAL
    skipped = 0

    def bar(symbol: str, i: int) -> tuple[float, float]:
        if (symbol, dates[i]) not in data.bars:
            raise ValueError(f"Missing price for {symbol} on {dates[i]}")
        return data.bars[symbol, dates[i]]

    def mark(symbol: str, i: int, *, closing: bool, forced: bool = False) -> float:
        """Full P&L from entry. Only realized P&L moves into the settled balance."""
        pos = book[symbol]
        opening, close = bar(symbol, i)
        price = opening if closing and not forced else close
        value = pos.notional * (price / pos.price)
        fees = (pos.notional + (value if closing else 0)) * fee
        borrow = pos.notional * (borrow_pct / 100) * (days[i] - days[pos.index]) / 365
        pnl = pos.notional - value - fees - borrow
        if closing:
            trades.append(dict(
                symbol=symbol, release=pos.release, entry=dates[pos.index], exit=dates[i],
                entry_price=pos.price, exit_price=price, notional=pos.notional,
                fees=fees, borrow=borrow, pnl=pnl, return_pct=pnl / pos.notional * 100,
                forced=forced,
            ))
        return pnl

    for i, day in enumerate(dates):
        for symbol, pos in list(book.items()):
            if i - pos.index == hold:
                settled += mark(symbol, i, closing=True)
                del book[symbol]
        # Prior close sizing and deterministic symbol order, independent of today's prices.
        size = (nav[-1] if nav else INITIAL) * 0.10
        for symbol, release in sorted(data.entries.get((rule, i), [])):
            if symbol in book or len(book) >= 8:
                skipped += 1
                continue
            book[symbol] = _Short(release, i, bar(symbol, i)[0], size)
        final = i == len(dates) - 1
        balance = settled + math.fsum(mark(s, i, closing=final, forced=final) for s in book)
        if not math.isfinite(balance) or balance <= 0:
            raise ValueError(f"Invalid or exhausted portfolio on {day}")
        nav.append(balance)
        peak = max(peak, balance)
        dd.append((balance / peak - 1) * 100)

    if not math.isclose(nav[-1], INITIAL + math.fsum(t["pnl"] for t in trades), abs_tol=1e-6):
        raise ValueError("Portfolio and trade P&L disagree")
    bottom = dd.index(min(dd))
    peak_date = trough_date = recovery_date = None
    if dd[bottom] < 0:
        # A holiday release on the requested start date can enter at the first open.
        peak_date = max((dates[i] for i in range(bottom) if dd[i] == 0), default=data.start)
        trough_date = dates[bottom]
        recovery_date = next((dates[i] for i in range(bottom + 1, len(dd)) if dd[i] == 0), None)
    # Anchor all variants on the same date, even if the requested start was a holiday.
    base = _day(data.start).toordinal()
    marks = [INITIAL] + nav if base < days[0] else nav
    returns = [b / a - 1 for a, b in pairwise(marks)]
    volatility = stdev(returns) if len(returns) > 1 else 0
    metrics = dict(
        cagr=((nav[-1] / INITIAL) ** (365.25 / (days[-1] - base)) - 1) * 100,
        max_dd=dd[bottom], peak_date=peak_date, trough_date=trough_date,
        recovery_date=recovery_date,
        sharpe=fmean(returns) * math.sqrt(252) / volatility if volatility else None,
        win_rate=sum(t["pnl"] > 0 for t in trades) * 100 / len(trades) if trades else None,
        expectancy=fmean(t["return_pct"] for t in trades) if trades else None,
        trade_count=len(trades), skipped=skipped, final_nav=nav[-1],
    )
    return dict(rule=rule, hold=hold, metrics=metrics, dates=dates, nav=nav, dd=dd, trades=trades)
