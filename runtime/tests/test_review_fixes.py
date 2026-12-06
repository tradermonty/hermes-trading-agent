"""Regression tests for review findings on HERMES-02a."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from hermes_trading_runtime.cli import main
from hermes_trading_runtime.doctor import Status, run_doctor
from hermes_trading_runtime.paths import PathConfigError, protected_roots, resolve_paths


def _by_name(report):
    return {c.name: c for c in report.checks}


@pytest.mark.parametrize("lock_text", ["- a\n", "claude_trading_skills: abc\n", "runtime: [1]\n"])
def test_malformed_lock_is_an_error_not_a_crash(env, tmp_path: Path, lock_text: str):
    (tmp_path / "p" / "data").mkdir(parents=True)
    (tmp_path / "p" / "data" / "compatibility-lock.yaml").write_text(lock_text)
    report = run_doctor(env, profile_root=tmp_path / "p")
    assert _by_name(report)["profile_lock"].status is Status.ERROR


def test_unquoted_numeric_lock_version_is_rejected(env, profile_factory):
    profile = profile_factory()
    lock = profile / "data" / "compatibility-lock.yaml"
    text = lock.read_text()
    assert "version: 0.1.0" in text
    lock.write_text(text.replace("version: 0.1.0", "version: 1.10"))
    check = _by_name(run_doctor(env, profile_root=profile))["profile_lock"]
    assert check.status is Status.ERROR
    assert "string" in check.detail


def test_malformed_skills_index_is_an_error_not_a_crash(env, tmp_path: Path):
    cts = tmp_path / "cts"
    cts.mkdir()
    (cts / "skills-index.yaml").write_text("- a\n- b\n")
    env["CLAUDE_TRADING_SKILLS_REPO"] = str(cts)
    assert _by_name(run_doctor(env))["cts"].status is Status.ERROR


def test_cts_without_revision_but_with_pin_is_a_warning(env, profile_factory, cts_factory):
    env["CLAUDE_TRADING_SKILLS_REPO"] = str(cts_factory(["trader-memory-core"]))
    report = run_doctor(env, profile_root=profile_factory())
    assert _by_name(report)["cts"].status is Status.WARN


@pytest.mark.parametrize("value", ["~bob/state", "$HOME}/x", "${HOME/x", "~bob"])
def test_ambiguous_expansions_are_rejected(env, value: str):
    env["HERMES_TRADING_STATE_DIR"] = value
    with pytest.raises(PathConfigError):
        resolve_paths(env)


def test_hermes_home_is_protected_without_a_profile_root(env, home: Path):
    assert home / ".hermes" in protected_roots(env, None)
    env["HERMES_HOME"] = str(home / "hh")
    assert home / "hh" in protected_roots(env, None)
    env["HERMES_TRADING_STATE_DIR"] = str(home / "hh" / "profiles" / "x" / "data" / "state")
    assert _by_name(run_doctor(env))["state_dir"].status is Status.ERROR


def test_ticket_dir_inside_profile_or_a_file_is_an_error(env, home: Path):
    env["HERMES_TRADE_TICKET_DIR"] = str(home / ".hermes" / "profiles" / "p" / "tickets")
    assert _by_name(run_doctor(env))["ticket_dir"].status is Status.ERROR
    afile = home / "tickets"
    afile.write_text("x")
    env["HERMES_TRADE_TICKET_DIR"] = str(afile)
    assert _by_name(run_doctor(env))["ticket_dir"].status is Status.ERROR


def _isolate(monkeypatch, home: Path) -> None:
    for key in list(os.environ):
        if key.startswith(("HERMES_", "ALPACA_", "CLAUDE_TRADING")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))


@pytest.mark.parametrize("argv", [["state", "init"], ["example", "--save"]])
def test_cli_refuses_state_inside_hermes_home(monkeypatch, home: Path, capsys, argv):
    _isolate(monkeypatch, home)
    target = home / ".hermes" / "profiles" / "p" / "data" / "state"
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(target))
    assert main(argv) == 2
    assert "inside" in capsys.readouterr().err
    assert not target.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_cli_state_init_os_error_exits_2(monkeypatch, home: Path, capsys):
    _isolate(monkeypatch, home)
    ro = home / "ro"
    ro.mkdir()
    os.chmod(ro, 0o500)
    try:
        monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(ro / "state"))
        assert main(["state", "init"]) == 2
        assert "error:" in capsys.readouterr().err
    finally:
        os.chmod(ro, 0o700)
