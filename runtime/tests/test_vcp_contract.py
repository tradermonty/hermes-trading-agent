"""HERMES-07: the VCP capability stays off until the pinned CTS ships the judge."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from conftest import make_cts
from hermes_trading_runtime import cts
from hermes_trading_runtime.broker_config import CONFIG_ENV
from hermes_trading_runtime.doctor import Status, run_doctor
from hermes_trading_runtime.vcp.contract import (
    CLI_RELPATH,
    SKILL_ID,
    Capability,
    check_availability,
    is_notification_candidate,
)
from hermes_trading_runtime.vcp.settings import VcpConfigError, load_vcp_settings, parse_vcp

PIN = "a" * 40


def _checkout(path: Path, *, with_skill: bool, revision: str | None = PIN, cli: bool = True) -> cts.CtsCheckout:
    ids = ["trader-memory-core"] + ([SKILL_ID] if with_skill else [])
    make_cts(path, ids)
    if with_skill and cli:
        script = path / CLI_RELPATH
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("# stand-in\n")
    loaded = cts.load_checkout(path)
    return cts.CtsCheckout(path=loaded.path, skill_ids=loaded.skill_ids, revision=revision)


def _lock(revision: str | None = PIN) -> cts.ProfileLock:
    return cts.ProfileLock(path=Path("lock"), cts_revision=revision, runtime_version="0.2.0",
                           runtime_requires_python=">=3.11")


def _settings(enabled: bool = True):
    return parse_vcp({"vcp_intraday": {"enabled": enabled, "mode": "shadow"}}, None, "test")


def test_pinned_cts_without_the_skill_is_blocked_upstream(tmp_path):
    av = check_availability(_checkout(tmp_path / "c", with_skill=False), _lock(), _settings(), feed_configured=True)
    assert av.capability is Capability.BLOCKED_UPSTREAM
    assert SKILL_ID in av.reason
    assert not av.enabled


def test_blocked_upstream_wins_over_disabled_settings(tmp_path):
    # The default config (disabled) must still say *why* the capability is off upstream.
    av = check_availability(_checkout(tmp_path / "c", with_skill=False), _lock(), _settings(False),
                            feed_configured=False)
    assert av.capability is Capability.BLOCKED_UPSTREAM


def test_index_entry_without_the_cli_is_still_blocked(tmp_path):
    av = check_availability(_checkout(tmp_path / "c", with_skill=True, cli=False), _lock(), _settings(),
                            feed_configured=True)
    assert av.capability is Capability.BLOCKED_UPSTREAM
    assert "check_vcp_intraday_entry.py" in av.reason


def test_skill_on_an_unpinned_checkout_is_not_enabled(tmp_path):
    # CTS main has the skill, but the tested pin does not: never run the judge
    # from a revision this profile was not verified against.
    av = check_availability(_checkout(tmp_path / "c", with_skill=True, revision="b" * 40), _lock(), _settings(),
                            feed_configured=True)
    assert av.capability is Capability.UNPINNED
    assert not av.enabled


def test_unknown_checkout_revision_is_unpinned(tmp_path):
    av = check_availability(_checkout(tmp_path / "c", with_skill=True, revision=None), _lock(), _settings(),
                            feed_configured=True)
    assert av.capability is Capability.UNPINNED


def test_disabled_and_unconfigured_feed(tmp_path):
    co = _checkout(tmp_path / "c", with_skill=True)
    assert check_availability(co, _lock(), _settings(False), feed_configured=True).capability is Capability.DISABLED
    assert check_availability(co, _lock(), _settings(), feed_configured=False).capability is Capability.NOT_CONFIGURED
    assert check_availability(None, _lock(), _settings(), feed_configured=True).capability is Capability.NOT_CONFIGURED


CLEAN = {"changed": lambda path: False, "missing_dependency": lambda: None}


def test_local_edits_at_the_pin_do_not_enable_the_judge(tmp_path):
    co = _checkout(tmp_path / "c", with_skill=True)
    dirty = check_availability(co, _lock(), _settings(), feed_configured=True,
                               changed=lambda p: True, missing_dependency=lambda: None)
    assert dirty.capability is Capability.UNPINNED and "uncommitted" in dirty.reason
    unknown = check_availability(co, _lock(), _settings(), feed_configured=True,
                                 changed=lambda p: None, missing_dependency=lambda: None)
    assert unknown.capability is Capability.UNPINNED


def test_missing_calendar_dependency_is_not_configured(tmp_path):
    av = check_availability(_checkout(tmp_path / "c", with_skill=True), _lock(), _settings(), feed_configured=True,
                            changed=lambda p: False, missing_dependency=lambda: "needs pandas-market-calendars")
    assert av.capability is Capability.NOT_CONFIGURED and "pandas-market-calendars" in av.reason


def test_gate_probes_do_not_run_while_blocked(tmp_path):
    def boom(*a):
        raise AssertionError("probe ran")
    av = check_availability(_checkout(tmp_path / "c", with_skill=False), _lock(), _settings(), feed_configured=True,
                            changed=boom, missing_dependency=boom)
    assert av.capability is Capability.BLOCKED_UPSTREAM


def test_local_changes_reads_git(tmp_path):
    import subprocess

    from hermes_trading_runtime.vcp.contract import local_changes

    repo = _checkout(tmp_path / "c", with_skill=True).path
    assert local_changes(repo) is None  # not a git checkout
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@example.invalid", "-c", "user.name=t",
                    "commit", "-qm", "x"], check=True)
    assert local_changes(repo) is False
    cache = repo / CLI_RELPATH.parent / "__pycache__"
    cache.mkdir()
    (cache / "x.cpython-314.pyc").write_bytes(b"\0")
    assert local_changes(repo) is False  # bytecode from running the judge is not a local change
    (repo / CLI_RELPATH).write_text("# edited\n")
    assert local_changes(repo) is True


def test_probe_that_cannot_run_is_transient(tmp_path):
    from hermes_trading_runtime.vcp.contract import judge_dependency_missing

    co = _checkout(tmp_path / "c", with_skill=True)
    msg = judge_dependency_missing(str(tmp_path / "no-such-python"))
    av = check_availability(co, _lock(), _settings(), feed_configured=True, changed=lambda p: False,
                            missing_dependency=lambda: msg)
    assert av.capability is Capability.NOT_CONFIGURED and av.transient
    git_unknown = check_availability(co, _lock(), _settings(), feed_configured=True, changed=lambda p: None,
                                     missing_dependency=lambda: None)
    assert git_unknown.transient
    dirty = check_availability(co, _lock(), _settings(), feed_configured=True, changed=lambda p: True,
                               missing_dependency=lambda: None)
    assert not dirty.transient


def test_available_only_with_pinned_skill_enabled_and_feed(tmp_path):
    av = check_availability(_checkout(tmp_path / "c", with_skill=True), _lock(), _settings(), feed_configured=True,
                            **CLEAN)
    assert av.capability is Capability.AVAILABLE
    assert av.enabled
    assert av.to_dict()["cts_revision"] == PIN


@pytest.mark.parametrize(
    ("mode", "status", "expected"),
    [
        ("live", "ALERT_READY", True),
        ("live", "CONFIRMED", False),
        ("signal", "CONFIRMED", False),
        ("replay", "REPLAY_ELIGIBLE", False),
        ("signal", "ALERT_READY", False),  # mislabelled offline output is not live
        ("live", "DUPLICATE", False),
        ("live", "STALE", False),
        ("live", "WAIT", False),
    ],
)
def test_only_live_alert_ready_is_a_notification_candidate(mode, status, expected):
    result = {"status": status, "mode": mode if mode == "live" else None}
    assert is_notification_candidate(result, mode=mode) is expected


def test_exit_zero_alone_is_not_a_candidate():
    assert is_notification_candidate({}, mode="live") is False
    assert is_notification_candidate({"status": "ALERT_READY"}, mode="live") is False  # no mode=live stamp


def test_the_real_pinned_cts_state_is_reported_as_it_is():
    """Against the checkout CI pins: today BLOCKED_UPSTREAM. When the pin moves to a
    revision that ships the skill, this test flips and must be revisited with the
    contract (statuses, CLI flags, claim semantics) in vcp/contract.py."""
    import os

    raw = os.environ.get("CLAUDE_TRADING_SKILLS_REPO", "").strip()
    profile = Path(__file__).resolve().parents[2]
    if not raw:
        if os.environ.get("HERMES_REQUIRE_UPSTREAM") == "1":
            pytest.fail("HERMES_REQUIRE_UPSTREAM=1 but CLAUDE_TRADING_SKILLS_REPO is not set")
        pytest.skip("CLAUDE_TRADING_SKILLS_REPO not set")
    checkout = cts.load_checkout(Path(raw))
    lock = cts.load_profile_lock(profile)
    if checkout.revision != lock.cts_revision:
        if os.environ.get("HERMES_REQUIRE_UPSTREAM") == "1":
            pytest.fail(f"CTS checkout {checkout.revision} is not the pin {lock.cts_revision}")
        pytest.skip("CTS checkout is not the pinned revision")
    av = check_availability(checkout, lock, _settings(), feed_configured=True)
    if SKILL_ID in checkout.skill_ids:
        assert av.capability is Capability.AVAILABLE
    else:
        assert av.capability is Capability.BLOCKED_UPSTREAM


# -- settings ----------------------------------------------------------------


def test_default_settings_are_disabled_shadow_local(env):
    s = load_vcp_settings(env)
    assert (s.enabled, s.mode, s.delivery) == (False, "shadow", "local")


@pytest.mark.parametrize(
    ("strategies", "delivery", "match"),
    [
        ({"vcp_intraday": {"enabled": True, "mode": "live"}}, None, "mode"),
        ({"vcp_intraday": {"enabled": "yes"}}, None, "enabled"),
        ({"vcp_intraday": {"enabled": True, "order": True}}, None, "unknown"),
        ({"other": {}}, None, "unknown"),
        (None, {"default": "slack"}, "delivery.default"),
    ],
)
def test_settings_refuse_anything_but_shadow_and_local(strategies, delivery, match):
    with pytest.raises(VcpConfigError, match=match):
        parse_vcp(strategies, delivery, "test")


def test_settings_from_file(env, tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"strategies": {"vcp_intraday": {"enabled": True, "mode": "shadow"}},
                                    "delivery": {"default": "local"}}))
    env[CONFIG_ENV] = str(path)
    assert load_vcp_settings(env).enabled is True


# -- doctor ------------------------------------------------------------------


def _doctor_env(env, tmp_path, *, with_skill: bool):
    env["CLAUDE_TRADING_SKILLS_REPO"] = str(make_cts(tmp_path / "cts", ["trader-memory-core"]
                                                     + ([SKILL_ID] if with_skill else [])))
    if with_skill:
        script = tmp_path / "cts" / CLI_RELPATH
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("# stand-in\n")
    return env


def test_doctor_reports_blocked_upstream_for_the_pinned_cts(env, tmp_path, profile_factory):
    _doctor_env(env, tmp_path, with_skill=False)
    checks = {c.name: c for c in run_doctor(env, profile_root=profile_factory()).checks}
    assert checks["capability:vcp_intraday"].status is Status.UPSTREAM_PENDING
    assert "BLOCKED_UPSTREAM" in checks["capability:vcp_intraday"].detail


def test_doctor_does_not_enable_vcp_from_an_unpinned_checkout(env, tmp_path, profile_factory):
    # make_cts is not a git checkout, so its revision is unknown -> UNPINNED.
    _doctor_env(env, tmp_path, with_skill=True)
    checks = {c.name: c for c in run_doctor(env, profile_root=profile_factory()).checks}
    check = checks["capability:vcp_intraday"]
    assert check.status is Status.WARN
    assert "UNPINNED" in check.detail


def test_doctor_bad_vcp_settings_are_an_error(env, tmp_path, profile_factory):
    _doctor_env(env, tmp_path, with_skill=False)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"strategies": {"vcp_intraday": {"enabled": True, "mode": "paper"}}}))
    env[CONFIG_ENV] = str(path)
    checks = {c.name: c for c in run_doctor(env, profile_root=profile_factory()).checks}
    assert checks["capability:vcp_intraday"].status is Status.ERROR
