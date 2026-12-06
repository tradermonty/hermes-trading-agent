"""Synthetic example and the CLI surface (run in-process and as a subprocess)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from hermes_trading_runtime.cli import main
from hermes_trading_runtime.example import SYNTHETIC_LABEL, run_example


def test_example_is_labelled_synthetic_and_needs_no_keys(env):
    result = run_example()
    assert result["label"] == SYNTHETIC_LABEL
    assert result["output_type"] == "journal"
    assert result["trades"] == 5
    assert 0 <= result["win_rate"] <= 1
    assert all(t.startswith("SYN-") for t in result["tickers"])
    assert "next_human_action" in result


def test_cli_example_save_writes_only_under_state_dir(env, home: Path, monkeypatch, capsys):
    for key in list(os.environ):
        if key.startswith(("HERMES_", "ALPACA_", "CLAUDE_TRADING")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    state = home / "st"
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(state))
    assert main(["example", "--save", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    saved = Path(out["saved_to"])
    assert saved.parent == state / "examples"
    assert json.loads(saved.read_text())["label"] == SYNTHETIC_LABEL
    written = [p for p in home.rglob("*") if p.is_file()]
    assert all(state in p.parents for p in written), written


def test_cli_doctor_json(monkeypatch, home: Path, capsys):
    monkeypatch.setenv("HOME", str(home))
    for key in ("HERMES_TRADING_STATE_DIR", "CLAUDE_TRADING_SKILLS_REPO", "HERMES_TRADING_PROFILE_ROOT"):
        monkeypatch.delenv(key, raising=False)
    assert main(["doctor", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["exit_code"] == 0


def test_cli_state_init_reports_created_then_existing(monkeypatch, home: Path, capsys):
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(home / "s"))
    assert main(["state", "init"]) == 0
    assert "created" in capsys.readouterr().out
    assert main(["state", "init"]) == 0
    assert "nothing to create" in capsys.readouterr().out


def test_cli_bad_state_dir_exits_2(monkeypatch, home: Path, capsys):
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", "relative")
    assert main(["state", "init"]) == 2
    assert "HERMES_TRADING_STATE_DIR" in capsys.readouterr().err


def test_module_entry_point_runs_outside_the_repo(tmp_path: Path, home: Path):
    """`python -m hermes_trading_runtime` from a directory unrelated to the repo."""
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if "PYTHONPATH" in os.environ:
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    proc = subprocess.run(
        [sys.executable, "-m", "hermes_trading_runtime", "version"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "hermes-trading-runtime" in proc.stdout
