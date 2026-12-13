"""`portfolio check`: position concentration from a dated snapshot (issue #29).

All data is synthetic (SYN-* symbols, fake account ids); nothing touches a network.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime
from pathlib import Path

import pytest

from hermes_trading_runtime import portfolio_check as pc
from hermes_trading_runtime.cli import main

NOW = datetime.fromisoformat("2026-12-11T16:30:00-05:00")
OBSERVED = "2026-12-11T16:05:00-05:00"
BASE = {
    "as_of": OBSERVED,
    "source": "synthetic",
    "account": {"id": "SYN-ACCT-0001", "currency": "USD", "equity": 100000, "cash": 40000},
    "positions": [
        {"symbol": "SYN-A", "qty": 100, "market_value": 35000},
        {"symbol": "SYN-B", "qty": 50, "market_value": 25000},
    ],
}


def _write(tmp_path: Path, data: dict, name: str = "snap.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data))
    return path


def _run(tmp_path: Path, data: dict, cap="25", **kw) -> dict:
    return pc.check(pc.load_snapshot(_write(tmp_path, data)), cap_pct=cap, as_of=kw.pop("as_of", NOW), **kw)


def _row(data: dict, symbol: str) -> dict:
    return next(r for r in data["positions"] if r["symbol"] == symbol)


def _with(**changes) -> dict:
    data = copy.deepcopy(BASE)
    for key, value in changes.items():
        if key in ("equity", "cash", "currency"):
            data["account"][key] = value
        else:
            data[key] = value
    return data


# --- the table ------------------------------------------------------------------------


@pytest.mark.parametrize(("value", "check", "weight", "excess"), [
    (35000, "above_cap", "35", "10"),          # the issue's example
    (25000, "within_cap", "25", "0"),          # exactly at the cap is allowed
    (25001, "above_cap", "25", "0"),           # 25.001% is above before rounding; shown rounded
    (24999, "within_cap", "25", "0"),          # 24.999% is within, also shown rounded
])
def test_threshold_table(tmp_path: Path, value, check, weight, excess):
    data = _run(tmp_path, _with(positions=[{"symbol": "SYN-A", "qty": 1, "market_value": value}]))
    row = _row(data, "SYN-A")
    assert (row["check"], row["weight_pct"], row["excess_pp"]) == (check, weight, excess)


def test_example_report(tmp_path: Path):
    data = _run(tmp_path, BASE)
    assert data["status"] == "above_cap" and data["above_cap"] == ["SYN-A"]
    assert _row(data, "SYN-B")["check"] == "within_cap"
    assert data["cash"]["pct_of_equity"] == "40"
    assert data["securities"]["market_value"] == "60000.00"
    md = pc.render_markdown(data)
    assert "SYN-A: 35% vs cap 25% (above_cap, 10 pp above" in md
    assert "ETF overlap" in md and "leverage-adjusted" in md
    assert "SYN-ACCT-0001" not in md and "SYN-ACCT-0001" not in json.dumps(data)


def test_no_cap_shows_weights_only(tmp_path: Path):
    data = _run(tmp_path, BASE, cap=None)
    assert data["status"] == "weights_only"
    assert {r["check"] for r in data["positions"]} == {"no_cap"}
    assert _row(data, "SYN-A")["weight_pct"] == "35"


def test_cash_only(tmp_path: Path):
    data = _run(tmp_path, _with(positions=[], cash=100000))
    assert data["status"] == "within_cap" and data["positions"] == []
    assert data["cash"]["pct_of_equity"] == "100"
    assert "None (cash only)" in pc.render_markdown(data)


@pytest.mark.parametrize(("equity", "text"), [(0, "positive equity"), (-5, "positive equity"),
                                               (None, "missing")])
def test_nonpositive_or_missing_equity_withholds_everything(tmp_path: Path, equity, text):
    data = _run(tmp_path, _with(equity=equity))
    assert data["status"] == "withheld"
    assert any(text in i for i in data["account_issues"])
    assert all(r["check"] == "withheld" and "weight_pct" not in r for r in data["positions"])


def test_currency_mismatch(tmp_path: Path):
    positions = copy.deepcopy(BASE["positions"])
    positions[1]["currency"] = "CAD"
    data = _run(tmp_path, _with(positions=positions))
    assert _row(data, "SYN-B")["check"] == "withheld" and "CAD" in _row(data, "SYN-B")["reasons"][0]
    assert _row(data, "SYN-A")["check"] == "above_cap"
    eur = _run(tmp_path, _with(currency="EUR"))
    assert eur["status"] == "withheld"


def test_missing_value(tmp_path: Path):
    positions = copy.deepcopy(BASE["positions"])
    positions[1]["market_value"] = None
    data = _run(tmp_path, _with(positions=positions))
    assert _row(data, "SYN-B")["check"] == "withheld"
    assert data["securities"]["market_value"] is None
    assert data["status"] == "above_cap"   # SYN-A is still checked


def test_partly_withheld_status_when_nothing_is_above(tmp_path: Path):
    positions = [{"symbol": "SYN-A", "qty": 1, "market_value": 10000}, {"symbol": "SYN-B", "qty": 1}]
    assert _run(tmp_path, _with(positions=positions))["status"] == "partly_withheld"


def test_duplicate_positions(tmp_path: Path):
    positions = [{"symbol": "SYN-A", "qty": 1, "market_value": 10000},
                 {"symbol": "syn-a", "qty": 1, "market_value": 10000}]
    data = _run(tmp_path, _with(positions=positions))
    assert [r["check"] for r in data["positions"]] == ["withheld", "withheld"]
    assert "more than once" in data["positions"][0]["reasons"][0]


def test_shorts_are_withheld(tmp_path: Path):
    positions = [{"symbol": "SYN-S", "qty": -10, "market_value": -5000},
                 {"symbol": "SYN-T", "qty": 10, "market_value": 5000, "side": "short"}]
    data = _run(tmp_path, _with(positions=positions))
    assert all("short" in " ".join(r["reasons"]) for r in data["positions"])


def test_stale_data(tmp_path: Path):
    data = _run(tmp_path, BASE, as_of=datetime.fromisoformat("2026-12-14T09:00:00-05:00"))
    assert data["status"] == "withheld"
    assert "stale" in data["account_issues"][0]
    fresh = _run(tmp_path, BASE, as_of=datetime.fromisoformat("2026-12-14T09:00:00-05:00"), max_age_hours=72)
    assert fresh["status"] == "above_cap"


def test_inconsistent_and_future_timestamps(tmp_path: Path):
    positions = copy.deepcopy(BASE["positions"])
    positions[1]["as_of"] = "2026-12-11T15:00:00-05:00"
    data = _run(tmp_path, _with(positions=positions))
    assert _row(data, "SYN-B")["check"] == "withheld" and "not within 5 min" in _row(data, "SYN-B")["reasons"][0]
    future = _run(tmp_path, BASE, as_of=datetime.fromisoformat("2026-12-11T12:00:00-05:00"))
    assert future["status"] == "withheld"
    naive = _run(tmp_path, _with(as_of="2026-12-11T16:05:00"))
    assert naive["status"] == "withheld"


@pytest.mark.parametrize(("data", "message"), [
    ({**BASE, "extra": 1}, "unknown field"),
    ({**BASE, "positions": {}}, "must be a list"),
    ({**BASE, "account": {**BASE["account"], "password": "x"}}, "unknown field"),
])
def test_bad_files(tmp_path: Path, data, message):
    with pytest.raises(pc.PortfolioError, match=message):
        pc.load_snapshot(_write(tmp_path, data))


@pytest.mark.parametrize("cap", ["0", "-1", "101", "abc"])
def test_bad_cap(tmp_path: Path, cap):
    with pytest.raises(pc.PortfolioError, match="cap-pct"):
        _run(tmp_path, BASE, cap=cap)


def test_deterministic(tmp_path: Path):
    assert json.dumps(_run(tmp_path, BASE), sort_keys=True) == json.dumps(_run(tmp_path, BASE), sort_keys=True)


# --- Alpaca capture -------------------------------------------------------------------


def _capture(tmp_path: Path, *, positions_status="complete", tamper=False, positions_at=OBSERVED) -> Path:
    cap = tmp_path / "cap-1"
    cap.mkdir()
    account = json.dumps({"id": "syn-account-uuid-1234", "currency": "USD", "equity": "100000",
                          "cash": "40000"}).encode()
    positions = json.dumps([{"symbol": "SYN-A", "qty": "100", "side": "long", "market_value": "35000"}]).encode()
    (cap / "account-001.json").write_bytes(account)
    (cap / "positions-001.json").write_bytes(positions)
    files = [{"path": "account-001.json", "operation": "account", "sha256": hashlib.sha256(account).hexdigest(),
              "received_at": OBSERVED},
             {"path": "positions-001.json", "operation": "positions",
              "sha256": hashlib.sha256(positions).hexdigest(), "received_at": positions_at}]
    manifest = {"capture_id": "cap-1", "environment": "paper", "status": "complete", "files": files,
                "operations": {"positions": {"status": positions_status, "complete": positions_status == "complete"}}}
    (cap / "manifest.json").write_text(json.dumps(manifest))
    if tamper:
        (cap / "positions-001.json").write_bytes(positions.replace(b"35000", b"1"))
    return cap


def test_capture_is_read(tmp_path: Path):
    data = pc.check(pc.load_capture(_capture(tmp_path)), cap_pct="25", as_of=NOW)
    assert _row(data, "SYN-A")["check"] == "above_cap"
    assert data["provenance"]["kind"] == "alpaca_capture" and data["account"]["id"] == "…1234"


@pytest.mark.parametrize(("kw", "message"), [({"positions_status": "partial"}, "not read completely"),
                                             ({"tamper": True}, "does not match the hash")])
def test_bad_capture_is_refused(tmp_path: Path, kw, message):
    with pytest.raises(pc.PortfolioError, match=message):
        pc.load_capture(_capture(tmp_path, **kw))


def test_capture_with_far_apart_reads_withholds(tmp_path: Path):
    data = pc.check(pc.load_capture(_capture(tmp_path, positions_at="2026-12-11T16:20:00-05:00")),
                    cap_pct="25", as_of=NOW)
    assert _row(data, "SYN-A")["check"] == "withheld"


# --- CLI ------------------------------------------------------------------------------


def test_cli(tmp_path: Path, capsys):
    path = str(_write(tmp_path, BASE))
    assert main(["portfolio", "check", "--snapshot", path, "--cap-pct", "25", "--as-of", NOW.isoformat()]) == 0
    assert "SYN-A: 35% vs cap 25%" in capsys.readouterr().out
    assert main(["portfolio", "check", "--snapshot", path, "--as-of", NOW.isoformat(), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "weights_only"
    assert main(["portfolio", "check", "--snapshot", path, "--max-age-hours", "0"]) == 2
    assert main(["portfolio", "check", "--snapshot", str(tmp_path / "missing.json")]) == 2
