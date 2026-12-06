"""HERMES-04a: `hermes-trading alpaca` commands and installs without the [alpaca] extra."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import require_alpaca

from hermes_trading_runtime import alpaca_cli
from hermes_trading_runtime.cli import main
from hermes_trading_runtime.doctor import Status, run_doctor


def _env(monkeypatch, tmp_path: Path, config: str | None = None) -> Path:
    for key in list(os.environ):
        if key.startswith(("HERMES_", "ALPACA_", "APCA_")) or key == "CLAUDE_TRADING_SKILLS_REPO":
            monkeypatch.delenv(key, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(tmp_path / "state"))
    if config is not None:
        path = tmp_path / "config.yaml"
        path.write_text(config)
        monkeypatch.setenv("HERMES_TRADING_CONFIG", str(path))
    return tmp_path / "state"


def test_capture_operations_match_the_adapter():
    require_alpaca()
    from hermes_trading_runtime.adapters.alpaca import OBSERVE_OPERATIONS

    assert ("account", *alpaca_cli.CAPTURE_OPERATIONS) == OBSERVE_OPERATIONS


def test_capture_without_credentials_file_requests_nothing(monkeypatch, tmp_path, capsys):
    require_alpaca()
    state = _env(monkeypatch, tmp_path)
    assert main(["alpaca", "capture"]) == 1
    out = capsys.readouterr().out
    assert "status: not_configured" in out
    assert "credentials_file is not set" in out
    assert not list(state.rglob("manifest.json"))


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_capture_with_unreadable_credentials_says_run_as_broker_user(monkeypatch, tmp_path, capsys):
    require_alpaca()
    creds = tmp_path / "alpaca.env"
    creds.write_text("APCA_API_KEY_ID=x\nAPCA_API_SECRET_KEY=y\n")
    creds.chmod(0o000)
    try:
        _env(monkeypatch, tmp_path, f"broker:\n  provider: alpaca\n  environment: paper\n  access: read\n"
                                    f"  credentials_file: {creds}\n")
        assert main(["alpaca", "capture", "--json"]) == 1
        data = json.loads(capsys.readouterr().out)
        assert data["status"] == "not_configured"
        assert "broker adapter's user" in data["detail"]
        assert data["capture_dir"] is None
    finally:
        creds.chmod(0o600)


def test_load_credentials_accepts_one_pair_only(tmp_path):
    require_alpaca()
    from hermes_trading_runtime.adapters.alpaca import CredentialsError, load_credentials

    good = tmp_path / "a.env"
    good.write_text("# comment\nexport APCA_API_KEY_ID='KEYID'\nAPCA_API_SECRET_KEY=\"SEC\"\n")
    creds = load_credentials(good)
    assert (creds.key_id, creds.secret_key) == ("KEYID", "SEC")
    assert "KEYID" not in repr(creds) and "SEC" not in repr(creds)
    clash = tmp_path / "b.env"
    clash.write_text("APCA_API_KEY_ID=K1\nALPACA_API_KEY=K2\nAPCA_API_SECRET_KEY=S\n")
    with pytest.raises(CredentialsError) as exc:
        load_credentials(clash)
    assert "K1" not in str(exc.value) and "K2" not in str(exc.value)
    missing = tmp_path / "c.env"
    missing.write_text("APCA_API_KEY_ID=K\n")
    with pytest.raises(CredentialsError):
        load_credentials(missing)


def test_normalize_unknown_capture_is_usage_error(monkeypatch, tmp_path, capsys):
    require_alpaca()
    _env(monkeypatch, tmp_path)
    monkeypatch.setenv("CLAUDE_TRADING_SKILLS_REPO", str(tmp_path))
    assert main(["alpaca", "normalize", "--capture", "nope"]) == 2
    assert "no such capture" in capsys.readouterr().err


def test_doctor_reports_alpaca_observe_without_reading_keys(monkeypatch, tmp_path):
    require_alpaca()
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    check = {c.name: c for c in run_doctor(env).checks}["capability:alpaca_observe"]
    assert check.status is Status.NOT_CONFIGURED
    assert "credentials_file is not set" in check.detail


SCRIPT = """
import sys
sys.modules["alpaca"] = None
sys.modules["requests"] = None
from hermes_trading_runtime.cli import main
code = main(sys.argv[1:])
print("EXIT", code)
"""


@pytest.mark.parametrize("argv, expected", [(["version"], 0), (["alpaca", "capture"], 2)])
def test_runtime_works_without_the_alpaca_extra(tmp_path, argv, expected):
    env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "HERMES_TRADING_STATE_DIR": str(tmp_path / "state"),
           "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    proc = subprocess.run([sys.executable, "-c", SCRIPT, *argv], capture_output=True, text=True, env=env, timeout=60)
    assert f"EXIT {expected}" in proc.stdout, proc.stderr
    if argv[0] == "alpaca":
        assert "[alpaca] extra" in proc.stderr
