"""Run one fixed CTS scanner per batch. Only the scanner receives an FMP key."""
from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import os
import re
import shutil
import signal
from bisect import bisect_left, bisect_right
from contextlib import nullcontext, suppress
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import rally_engine
import skillrun

ET = ZoneInfo("America/New_York")
WARMUP = 140  # minimum history for a screenable name in the upstream skill
SCRIPTS = ("screen_failed_rally.py", "failed_rally.py", "fmp_data.py")


class SourceError(Exception):
    """Only stable codes cross the API boundary. Never expose a tool's stderr."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _assets() -> Path:
    base = (skillrun.REPO / "skills/failed-rally-screener").absolute()
    paths = [base / "scripts" / name for name in SCRIPTS]
    paths.extend([base / "assets/sessions.csv", base / "assets/universe.csv", base / "SKILL.md"])
    if (not skillrun.PY.is_file() or not os.access(skillrun.PY, os.X_OK)
            or not base.resolve().is_relative_to(skillrun.REPO.resolve())
            or any(not f.is_file() or not f.resolve().is_relative_to(base.resolve()) for f in paths)):
        raise SourceError("skill_missing")
    return base


def _calendar(path: Path) -> list[str]:
    now = datetime.now(ET)
    sessions = []
    with path.open(encoding="utf-8-sig", newline="") as src:
        for row in csv.DictReader(src):
            day = date.fromisoformat(row["date"])
            close = datetime.combine(day, time.fromisoformat(row["close_et"]), ET)
            if close <= now:
                sessions.append(day.isoformat())
    if len(sessions) < WARMUP + 2 or sessions != sorted(set(sessions)):
        raise SourceError("skill_missing")
    return sessions


def _prices() -> Path:
    return skillrun.RUN / "failed-rally-prices.csv"


def available() -> dict:
    try:
        assets = _assets() / "assets"
        sessions = _calendar(assets / "sessions.csv")
        universe = _symbols(assets / "universe.csv")
        if "SPY" not in universe:
            raise SourceError("skill_missing")
    except (OSError, ValueError, KeyError, TypeError, csv.Error, SourceError):
        sessions = []
        universe = set()
    return dict(ready=bool(sessions), requested=len(universe), fmp=bool(os.environ.get("FMP_API_KEY", "").strip()),
                csv=_prices().is_file() and not _prices().is_symlink(),
                earliest=sessions[WARMUP] if sessions else "", latest=sessions[-1] if sessions else "")


def _digest(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _script_hash(base: Path) -> str:
    # This also works for installations without .git and detects local modifications.
    return hashlib.sha256("".join(_digest(base / "scripts" / n) for n in SCRIPTS).encode()).hexdigest()


async def _screen(work: Path, base: Path, first_year: int, end: str, source: str) -> None:
    args = ["--as-of", end, "--out", "screen", "--sessions", "sessions.csv",
            "--universe", "universe.csv"]
    env = {"HOME": str(work), "PATH": os.defpath, "LANG": "en_US.UTF-8"}
    if source == "FMP":
        key = os.environ.get("FMP_API_KEY", "").strip()
        if not key:
            raise SourceError("fmp_missing")
        env["FMP_API_KEY"] = key
        if os.environ.get("SSL_CERT_FILE"):
            env["SSL_CERT_FILE"] = os.environ["SSL_CERT_FILE"]
        args += ["--fmp", "--start-year", str(first_year)]
    else:
        if not _prices().is_file() or _prices().is_symlink():
            raise SourceError("csv_missing")
        await asyncio.to_thread(shutil.copyfile, _prices(), work / "input.csv")
        args += ["--prices", "input.csv"]
    proc = await asyncio.create_subprocess_exec(
        str(skillrun.PY.absolute()), "-B", "-E", "-s", str(base / "scripts" / SCRIPTS[0]), *args,
        cwd=work, env=env, start_new_session=True, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(skillrun.LIMIT):
            if await proc.wait():
                raise SourceError("screen_failed")
    except TimeoutError:
        raise SourceError("timeout") from None
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()


def _symbols(path: Path) -> set[str]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return {row["symbol"] for row in csv.DictReader(f)}


def _check_prices(work: Path, eligible: set[str], source: str, warmup: str, last: str) -> None:
    """CTS exports clean bars only in FMP mode. Give the engine the same subset in CSV mode."""
    prices = work / "screen/prices.csv"
    raw = work / "input.csv" if source == "CSV" else prices
    spy_history = False
    with raw.open(encoding="utf-8-sig", newline="") as src:
        target = prices.open("w", encoding="utf-8", newline="") if source == "CSV" else nullcontext()
        with target as dst:
            if dst:
                writer = csv.writer(dst)
                writer.writerow(["symbol", "date", "open", "close"])
            reader = csv.DictReader(src, strict=True)
            fields = reader.fieldnames or []
            # pandas takes the first duplicate column, DictReader the last.
            if len(fields) != len(set(fields)) or not {"symbol", "date", "open", "close"} <= set(fields):
                raise SourceError("invalid_output")
            for row in reader:
                if None in row:
                    raise SourceError("invalid_output")
                name = row["symbol"].strip().upper()
                if name not in eligible or row["date"] > last:
                    continue
                if name == "SPY" and row["date"] == warmup:
                    spy_history = True
                if dst:
                    writer.writerow([name, row["date"], row["open"], row["close"]])
    if not spy_history:
        raise SourceError("coverage")


def _load(work: Path, sessions: list[str], start: str, end: str, source: str, sha: str):
    out = work / "screen"
    summary = json.loads((out / "summary.json").read_text("utf-8"))
    eligible = _symbols(out / "status.csv")
    excluded = _symbols(out / "excluded.csv")
    universe = _symbols(work / "universe.csv")
    lo = bisect_left(sessions, start)
    last = sessions[bisect_right(sessions, end) - 1]
    cutoff = date.fromisoformat(end)
    friday = cutoff - timedelta(days=(cutoff.weekday() - 4) % 7)
    expected = dict(source=source, cutoff=end, last_session=last, week_cutoff=str(friday), requested=len(universe),
                    valid=len(eligible), excluded=len(excluded),
                    input_sha256=_digest(work / "input.csv" if source == "CSV" else out / "prices.csv"),
                    universe_sha256=_digest(work / "universe.csv"), sessions_sha256=_digest(work / "sessions.csv"))
    if (any(summary.get(k) != v for k, v in expected.items())
            or any(not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,19}", sym) for sym in universe)
            or eligible & excluded or eligible | excluded != universe or "SPY" not in eligible
            or not _symbols(out / "signals.csv").issubset(eligible)):
        raise SourceError("invalid_output")
    _check_prices(work, eligible, source, sessions[lo - WARMUP], last)
    data = rally_engine.load_data(out, sessions, start, end)
    return data, dict(expected, first_session=sessions[lo], excluded_symbols=sorted(excluded), skill_sha=sha)


def _iso(value: str) -> bool:
    try:
        return date.fromisoformat(value).isoformat() == value
    except (TypeError, ValueError):
        return False


async def prepare(work: Path, start: str, end: str, source: str):
    """Snapshot one immutable set of calendar, universe, prices and historical events."""
    work = work.absolute()
    try:
        base = _assets()
        for name in ("sessions.csv", "universe.csv"):
            shutil.copyfile(base / "assets" / name, work / name)
        sessions = _calendar(work / "sessions.csv")
        if (source not in ("CSV", "FMP") or not _iso(start) or not _iso(end)
                or start < sessions[WARMUP] or end > sessions[-1]
                or bisect_right(sessions, end) - bisect_left(sessions, start) < 2):
            raise SourceError("invalid_range")
        sha = _script_hash(base)
        # Include enough history for the 26-week anchor and its subsequent life.
        first_year = max(int(start[:4]) - 2, int(sessions[0][:4]))
        await _screen(work, base, first_year, end, source)
        if sha != _script_hash(base):  # a concurrent skills refresh must not mislabel the run
            raise SourceError("invalid_output")
        return await asyncio.to_thread(_load, work, sessions, start, end, source, sha)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, csv.Error):
        raise SourceError("invalid_output") from None
