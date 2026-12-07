"""HERMES-07: `hermes-trading vcp ...` shows the capability off and handles the outbox."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import make_cts, make_profile
from hermes_trading_runtime.cli import main
from hermes_trading_runtime.vcp.shadow_store import ShadowStore


@pytest.fixture
def cli_env(monkeypatch, home: Path, tmp_path: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(("HERMES_", "ALPACA_", "CLAUDE_TRADING")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    state_dir = home / "st"
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(state_dir))
    monkeypatch.setenv("CLAUDE_TRADING_SKILLS_REPO", str(make_cts(tmp_path / "cts", ["trader-memory-core"])))
    monkeypatch.setenv("HERMES_TRADING_PROFILE_ROOT", str(make_profile(tmp_path / "profile")))
    return state_dir


def run(capsys, *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_status_says_blocked_upstream_and_creates_nothing(cli_env, capsys):
    code, out, _ = run(capsys, "vcp", "status", "--json")
    data = json.loads(out)
    assert code == 0
    assert data["capability"] == "BLOCKED_UPSTREAM"
    assert data["active_sessions"] == [] and data["alerts"] == {}
    assert not cli_env.exists()
    code, out, _ = run(capsys, "vcp", "status")
    assert "BLOCKED_UPSTREAM" in out and "never orders" in out


def _seed_alert(state: Path, deliver_by: datetime) -> str:
    store = ShadowStore(state, now=lambda: datetime.now(timezone.utc))
    sid = store.add_session(symbol="TEST", session_date="2026-12-07", session_open="x", session_close="y",
                            plan_id="p", plan_hash="h", planner_path="a", screener_path="b", levels_json="{}",
                            cts_skill="vcp-intraday-entry", cts_revision="r", feed="iex", adjustment="raw",
                            end_condition="e")
    store.record_evaluation(sid, {"origin": "cts", "mode": "live", "status": "ALERT_READY", "started_at": "s",
                                  "decided_at": "d", "notify_candidate": 1, "result_json": "{}"},
                            alert={"event_id": "e" * 64, "signal_start": "t", "deliver_by": deliver_by.isoformat(),
                                   "payload_json": json.dumps({"event_id": "e" * 64})}, end_reason="ALERT_ISSUED")
    store.close()
    return sid


def test_deliver_then_ack(cli_env, capsys):
    _seed_alert(cli_env, datetime.now(timezone.utc) + timedelta(minutes=5))
    code, out, _ = run(capsys, "vcp", "deliver", "--json")
    assert code == 0 and json.loads(out) == {"expired": 0, "delivered": 1, "failed": 0, "skipped": 0}
    assert (cli_env / "outbox" / "vcp" / f"{'e' * 64}.json").is_file()
    code, _, _ = run(capsys, "vcp", "ack", "e" * 64, "--by", "operator")
    assert code == 0
    code, _, err = run(capsys, "vcp", "ack", "e" * 64, "--by", "operator")
    assert code == 2 and "ACKED" in err


def test_deliver_expires_late_alerts(cli_env, capsys):
    _seed_alert(cli_env, datetime.now(timezone.utc) - timedelta(seconds=1))
    code, out, _ = run(capsys, "vcp", "deliver", "--json")
    assert json.loads(out)["expired"] == 1
    assert not (cli_env / "outbox" / "vcp").exists() or not any((cli_env / "outbox" / "vcp").iterdir())


def test_stop_unknown_or_ended_session_is_refused(cli_env, capsys):
    code, _, err = run(capsys, "vcp", "stop", "vcps-nope")
    assert code == 2 and "no session" in err
    sid = _seed_alert(cli_env, datetime.now(timezone.utc))
    code, _, err = run(capsys, "vcp", "stop", sid)
    assert code == 2 and "ENDED" in err


def test_bad_vcp_settings_are_refused(cli_env, capsys, tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("strategies:\n  vcp_intraday:\n    enabled: true\n    mode: live\n")
    monkeypatch.setenv("HERMES_TRADING_CONFIG", str(cfg))
    code, _, err = run(capsys, "vcp", "status")
    assert code == 2 and "shadow" in err
