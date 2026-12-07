"""HERMES-07 acceptance: CTS run directly and through Hermes give the same verdict.

Opt-in. Set ``HERMES_VCP_CTS_REPO`` to a claude-trading-skills checkout that
ships ``skills/vcp-intraday-entry`` and ``examples/vcp-intraday-entry``; the
CLI needs ``pandas-market-calendars`` in this Python. The pinned CTS
revision does not ship the skill yet, so CI skips this test and the shadow
capability stays BLOCKED_UPSTREAM. Running it against an unpinned revision
checks the contract only; it does not enable anything.

Offline ``signal`` mode only: the fixture is synthetic and old, so live mode
would be STALE by design.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, datetime, time
from pathlib import Path

import pytest

from hermes_trading_runtime.market_calendar import MARKET_TZ, Session
from hermes_trading_runtime.vcp.contract import CLI_RELPATH, CtsCliEvaluator, is_notification_candidate
from hermes_trading_runtime.vcp.snapshot import FrozenLevels, build_snapshot

FIXTURE = Path("examples") / "vcp-intraday-entry" / "confirmed.json"
HALF_DAYS = {date(2025, 11, 28)}


def _repo() -> Path:
    raw = os.environ.get("HERMES_VCP_CTS_REPO", "").strip()
    if not raw:
        pytest.skip("HERMES_VCP_CTS_REPO is not set (the pinned CTS does not ship vcp-intraday-entry yet)")
    repo = Path(raw)
    if not (repo / CLI_RELPATH).is_file() or not (repo / FIXTURE).is_file():
        pytest.skip(f"{repo} has no {CLI_RELPATH} or {FIXTURE}")
    try:
        import pandas_market_calendars  # noqa: F401
    except ImportError:
        pytest.skip("the CTS CLI needs pandas-market-calendars in this Python")
    return repo


def _sessions(packet: dict) -> list[Session]:
    days = sorted({datetime.fromisoformat(b["start"]).astimezone(MARKET_TZ).date() for b in packet["bars"]})
    return [Session(d, datetime.combine(d, time(9, 30), MARKET_TZ),
                    datetime.combine(d, time(13, 0) if d in HALF_DAYS else time(16, 0), MARKET_TZ)) for d in days]


def _series(packet: dict) -> dict:
    bars = [{"t": b["start"], "o": str(b["open"]), "h": str(b["high"]), "l": str(b["low"]),
             "c": str(b["close"]), "v": b["volume"]} for b in packet["bars"]]
    return {"provider": "synthetic", "feed": "iex", "adjustment": "raw", "timeframe": "5Min",
            "symbol": packet["symbol"], "bars": bars, "sources": ["cts-example"]}


def _strip(result: dict) -> dict:
    return {k: v for k, v in result.items() if k not in ("source",)}


def test_direct_cts_and_hermes_snapshot_agree():
    repo = _repo()
    packet = json.loads((repo / FIXTURE).read_text())
    direct = subprocess.run([sys.executable, str(repo / CLI_RELPATH), "--input", str(repo / FIXTURE)],
                            capture_output=True, text=True, check=False, timeout=60)
    assert direct.returncode == 0, direct.stderr
    direct_result = json.loads(direct.stdout)

    sessions = _sessions(packet)
    today = sessions[-1]
    assert today.date.isoformat() == packet["session"]
    as_of = datetime.fromisoformat(packet["as_of"])
    built = build_snapshot(
        symbol=packet["symbol"], session=today, calendar_sessions=sessions, series=_series(packet),
        levels=FrozenLevels(str(packet["pivot"]), str(packet["stop"]), str(packet["max_entry"]), packet["frozen_at"]),
        as_of=as_of, received_at=as_of, expected_feed="iex", expected_adjustment="raw",
    )
    assert built.status == "READY", built.problems
    via_hermes = CtsCliEvaluator(repo / CLI_RELPATH).evaluate(built.snapshot, mode="signal")
    assert via_hermes.exit_code == 0, via_hermes.stderr

    assert _strip(via_hermes.result) == _strip(direct_result)
    assert direct_result["status"] == "CONFIRMED"
    # Offline CONFIRMED is never a notification, even though the CLI exited 0.
    assert not is_notification_candidate(via_hermes.result, mode="signal")
    assert not is_notification_candidate(via_hermes.result, mode="live")


def test_malformed_input_is_reported_not_raised():
    repo = _repo()
    out = CtsCliEvaluator(repo / CLI_RELPATH).evaluate({"schema_version": "1.0"}, mode="signal")
    assert out.exit_code == 2
    assert out.result["status"] == "INVALID_INPUT"
    assert not is_notification_candidate(out.result, mode="live")
