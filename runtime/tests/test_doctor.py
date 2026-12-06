"""doctor: key-free by default, distinct statuses, no network unless asked."""
from __future__ import annotations

import json
import os
import socket
from pathlib import Path

import pytest

from hermes_trading_runtime import __version__
from hermes_trading_runtime.doctor import Status, render_text, run_doctor


def _by_name(report):
    return {c.name: c for c in report.checks}


@pytest.fixture
def no_network(monkeypatch):
    """Any socket use during a default doctor run is a test failure."""

    def _refuse(*args, **kwargs):
        raise AssertionError("doctor opened a network connection without --network")

    monkeypatch.setattr(socket, "create_connection", _refuse)
    monkeypatch.setattr(socket.socket, "connect", _refuse)


def test_key_free_doctor_succeeds_with_nothing_configured(env, no_network):
    report = run_doctor(env)
    checks = _by_name(report)
    assert report.exit_code == 0
    assert checks["python"].status is Status.OK
    assert checks["install"].status is Status.OK
    assert __version__ in checks["install"].detail
    assert checks["state_dir"].status is Status.OK
    assert checks["cts"].status is Status.NOT_CONFIGURED
    assert checks["capability:synthetic_example"].status is Status.OK
    assert checks["capability:alpaca_observe"].status is Status.NOT_CONFIGURED
    assert checks["network"].status is Status.NOT_CONFIGURED


def test_doctor_never_reads_alpaca_secrets(env):
    env["ALPACA_API_KEY"] = "AKSECRETVALUE123"
    env["ALPACA_SECRET_KEY"] = "SECRETSECRETSECRET"
    report = run_doctor(env)
    blob = json.dumps(report.to_dict()) + render_text(report)
    assert "AKSECRETVALUE123" not in blob
    assert "SECRETSECRETSECRET" not in blob


def test_statuses_are_reported_separately(env, cts_factory, no_network):
    env["CLAUDE_TRADING_SKILLS_REPO"] = str(
        cts_factory(["trader-memory-core", "trade-performance-coach"])
    )
    checks = _by_name(run_doctor(env))
    assert checks["cts"].status is Status.OK
    assert checks["capability:trade_memory"].status is Status.OK
    assert checks["capability:performance_review"].status is Status.OK
    # vcp-intraday-entry is not in the index: waiting on upstream, not "not configured".
    assert checks["capability:vcp_intraday"].status is Status.UPSTREAM_PENDING
    assert "vcp-intraday-entry" in checks["capability:vcp_intraday"].detail


def test_missing_optional_cts_skill_does_not_block_other_capabilities(env, cts_factory):
    env["CLAUDE_TRADING_SKILLS_REPO"] = str(cts_factory(["trader-memory-core"]))
    report = run_doctor(env)
    checks = _by_name(report)
    assert report.exit_code == 0
    assert checks["capability:trade_memory"].status is Status.OK
    assert checks["capability:performance_review"].status is Status.UPSTREAM_PENDING
    assert checks["capability:synthetic_example"].status is Status.OK


def test_cts_path_without_index_is_an_error(env, tmp_path: Path):
    bad = tmp_path / "not-cts"
    bad.mkdir()
    env["CLAUDE_TRADING_SKILLS_REPO"] = str(bad)
    report = run_doctor(env)
    assert _by_name(report)["cts"].status is Status.ERROR
    assert report.exit_code == 1


def test_failed_connection_is_its_own_status(env):
    def failing_probe():
        raise ConnectionError("timed out")

    report = run_doctor(env, network=True, probes={"example-endpoint": failing_probe})
    check = _by_name(report)["network:example-endpoint"]
    assert check.status is Status.CONNECTION_FAILED
    assert "timed out" in check.detail
    assert report.exit_code == 1


def test_network_flag_without_configured_connections_is_not_a_failure(env):
    report = run_doctor(env, network=True)
    assert _by_name(report)["network"].status is Status.NOT_CONFIGURED
    assert report.exit_code == 0


def test_state_inside_profile_root_is_an_error(env, profile_factory):
    profile = profile_factory()
    env["HERMES_TRADING_STATE_DIR"] = str(profile / "state")
    report = run_doctor(env, profile_root=profile)
    assert _by_name(report)["state_dir"].status is Status.ERROR
    assert report.exit_code == 1


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unwritable_state_is_an_error(env, tmp_path: Path):
    ro = tmp_path / "ro"
    ro.mkdir()
    os.chmod(ro, 0o500)
    try:
        env["HERMES_TRADING_STATE_DIR"] = str(ro)
        report = run_doctor(env)
        assert _by_name(report)["state_dir"].status is Status.ERROR
    finally:
        os.chmod(ro, 0o700)


def test_invalid_state_dir_setting_is_an_error_not_a_crash(env):
    env["HERMES_TRADING_STATE_DIR"] = "relative/path"
    report = run_doctor(env)
    assert _by_name(report)["state_dir"].status is Status.ERROR
    assert report.exit_code == 1


def test_runtime_version_mismatch_with_profile_lock_is_an_error(env, profile_factory):
    profile = profile_factory(runtime_version="9.9.9")
    report = run_doctor(env, profile_root=profile)
    check = _by_name(report)["profile_lock"]
    assert check.status is Status.ERROR
    assert "9.9.9" in check.detail and __version__ in check.detail


def test_cts_revision_differs_from_pin_is_a_warning(env, profile_factory, cts_factory, monkeypatch):
    profile = profile_factory(cts_revision="b" * 40)
    env["CLAUDE_TRADING_SKILLS_REPO"] = str(cts_factory(["trader-memory-core"]))
    monkeypatch.setattr(
        "hermes_trading_runtime.cts.git_revision", lambda path: "c" * 40
    )
    report = run_doctor(env, profile_root=profile)
    assert _by_name(report)["cts"].status is Status.WARN
    assert report.exit_code == 0
    strict = run_doctor(env, profile_root=profile, strict=True)
    assert _by_name(strict)["cts"].status is Status.ERROR
    assert strict.exit_code == 1


def test_profile_root_from_env(env, profile_factory):
    profile = profile_factory()
    env["HERMES_TRADING_PROFILE_ROOT"] = str(profile)
    assert _by_name(run_doctor(env))["profile_lock"].status is Status.OK


def test_text_output_says_doctor_is_not_an_execution_permission(env):
    text = render_text(run_doctor(env))
    assert "does not authorize order execution" in text
    for label in ("OK", "NOT_CONFIGURED"):
        assert label in text


def test_json_output_is_stable(env):
    data = run_doctor(env).to_dict()
    assert data["exit_code"] == 0
    assert {"name", "status", "detail"} <= set(data["checks"][0])
    assert data["status_legend"]["UPSTREAM_PENDING"]
