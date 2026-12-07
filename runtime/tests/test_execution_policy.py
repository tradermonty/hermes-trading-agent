"""HERMES-09a: the execution policy is explicit, separate and off by default."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from execution_fakes import LIMITS, policy_doc, write_policy

from hermes_trading_runtime.execution.policy import (
    EXECUTION_DIR_ENV,
    REQUIRED_LIMITS,
    ExecutionPolicyError,
    execution_dir,
    load_execution_policy,
)


def _env(env: dict[str, str], directory: Path) -> dict[str, str]:
    return {**env, EXECUTION_DIR_ENV: str(directory)}


def test_no_policy_file_means_disabled(env):
    state = load_execution_policy(env)
    assert not state.enabled
    assert state.policy is None
    assert "no execution policy" in state.reason


def test_enabled_false_means_disabled(env, tmp_path):
    directory = tmp_path / "exec"
    write_policy(directory, policy_doc(enabled=False))
    state = load_execution_policy(_env(env, directory))
    assert not state.enabled
    assert "enabled: false" in state.reason


def test_complete_policy_loads(env, tmp_path):
    directory = tmp_path / "exec"
    write_policy(directory)
    state = load_execution_policy(_env(env, directory))
    assert state.enabled
    policy = state.policy
    assert policy.environment == "paper"
    assert policy.account_id == "PA-TEST-0001"
    assert policy.strategy == "manual_swing"
    assert str(policy.limits.max_order_notional) == "2000"
    assert len(policy.sha256) == 64


def test_the_test_limits_cover_every_required_limit():
    assert set(LIMITS) == set(REQUIRED_LIMITS)


@pytest.mark.parametrize("missing", sorted(REQUIRED_LIMITS))
def test_a_missing_risk_limit_is_refused_not_estimated(env, tmp_path, missing):
    doc = policy_doc()
    del doc["limits"][missing]
    directory = tmp_path / "exec"
    write_policy(directory, doc)
    with pytest.raises(ExecutionPolicyError) as exc:
        load_execution_policy(_env(env, directory))
    assert missing in str(exc.value)
    assert "not estimate" in str(exc.value)


@pytest.mark.parametrize("missing", sorted(REQUIRED_LIMITS))
def test_a_null_risk_limit_is_refused(env, tmp_path, missing):
    doc = policy_doc()
    doc["limits"][missing] = None
    directory = tmp_path / "exec"
    write_policy(directory, doc)
    with pytest.raises(ExecutionPolicyError, match=missing):
        load_execution_policy(_env(env, directory))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("max_order_notional", 2000.5),  # float: not exact
        ("max_order_notional", "-1"),
        ("max_order_notional", "0"),
        ("max_quantity", True),
        ("max_quantity", "10"),
        ("max_quantity", 0),
        ("max_open_positions", -1),
        ("min_equity", "abc"),
    ],
)
def test_invalid_limit_values_are_refused(env, tmp_path, key, value):
    doc = policy_doc()
    doc["limits"][key] = value
    directory = tmp_path / "exec"
    write_policy(directory, doc)
    with pytest.raises(ExecutionPolicyError, match=key):
        load_execution_policy(_env(env, directory))


def test_live_environment_is_refused(env, tmp_path):
    directory = tmp_path / "exec"
    write_policy(directory, policy_doc(environment="live"))
    with pytest.raises(ExecutionPolicyError, match="live"):
        load_execution_policy(_env(env, directory))


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("instruments", "us_equity_short"),
        ("instruments", "options"),
        ("strategy", ""),
        ("strategy", ["a", "b"]),
        ("authorized_operators", []),
        ("authorized_operators", [""]),
        ("version", 2),
    ],
)
def test_other_scope_is_refused(env, tmp_path, key, value):
    directory = tmp_path / "exec"
    write_policy(directory, policy_doc(**{key: value}))
    with pytest.raises(ExecutionPolicyError, match=key):
        load_execution_policy(_env(env, directory))


def test_account_binding_is_required(env, tmp_path):
    doc = policy_doc()
    del doc["account"]["account_id"]
    directory = tmp_path / "exec"
    write_policy(directory, doc)
    with pytest.raises(ExecutionPolicyError, match="account_id"):
        load_execution_policy(_env(env, directory))


def test_unknown_keys_are_refused(env, tmp_path):
    doc = policy_doc()
    doc["limits"]["max_order_notionl"] = "1"
    directory = tmp_path / "exec"
    write_policy(directory, doc)
    with pytest.raises(ExecutionPolicyError, match="max_order_notionl"):
        load_execution_policy(_env(env, directory))


def test_duplicate_keys_are_refused(env, tmp_path):
    directory = tmp_path / "exec"
    write_policy(directory)
    path = directory / "policy.yaml"
    path.write_text(path.read_text() + "enabled: false\n")
    with pytest.raises(ExecutionPolicyError, match="duplicate"):
        load_execution_policy(_env(env, directory))


def test_policy_never_holds_secrets(env, tmp_path):
    doc = policy_doc()
    doc["account"]["api_key"] = "x"
    directory = tmp_path / "exec"
    write_policy(directory, doc)
    with pytest.raises(ExecutionPolicyError, match="api_key"):
        load_execution_policy(_env(env, directory))


def test_execution_dir_must_be_apart_from_research_state(env, home):
    research_state = home / "trading-research" / "state"
    for inside in (research_state, research_state / "execution"):
        with pytest.raises(ExecutionPolicyError, match="research"):
            execution_dir({**env, EXECUTION_DIR_ENV: str(inside)})


def test_execution_dir_must_be_outside_the_hermes_home(env, home):
    with pytest.raises(ExecutionPolicyError, match="hermes"):
        execution_dir({**env, EXECUTION_DIR_ENV: str(home / ".hermes" / "execution")})


def test_default_execution_dir_is_apart_from_state(env, home):
    assert execution_dir(env) == home / "trading-research" / "execution"


def test_research_config_still_refuses_execution_enabled(env, tmp_path):
    """The research runtime never turns execution on; the policy file is the only switch."""
    from hermes_trading_runtime.broker_config import BrokerConfigError, load_broker_settings

    config = tmp_path / "config.yaml"
    config.write_text(
        yaml.safe_dump(
            {"broker": {"provider": "alpaca", "environment": "paper", "access": "read"}, "execution": {"enabled": True}}
        )
    )
    with pytest.raises(BrokerConfigError, match="execution"):
        load_broker_settings({**env, "HERMES_TRADING_CONFIG": str(config)})


@pytest.mark.parametrize("token", ["yes", "on", "Yes", "ON", "y"])
def test_yaml_11_booleans_do_not_enable_execution(env, tmp_path, token):
    directory = tmp_path / "exec"
    write_policy(directory)
    path = directory / "policy.yaml"
    path.write_text(path.read_text().replace("enabled: true", f"enabled: {token}"))
    with pytest.raises(ExecutionPolicyError, match="enabled"):
        load_execution_policy(_env(env, directory))


def test_float_version_is_refused(env, tmp_path):
    directory = tmp_path / "exec"
    write_policy(directory, policy_doc(version=1.0))
    with pytest.raises(ExecutionPolicyError, match="version"):
        load_execution_policy(_env(env, directory))


@pytest.mark.parametrize("mode", [0o620, 0o602, 0o666])
def test_policy_writable_by_others_is_refused(env, tmp_path, mode):
    directory = tmp_path / "exec"
    path = write_policy(directory)
    path.chmod(mode)
    with pytest.raises(ExecutionPolicyError, match="writable"):
        load_execution_policy(_env(env, directory))


def test_policy_symlink_is_refused(env, tmp_path):
    directory = tmp_path / "exec"
    real = write_policy(tmp_path / "elsewhere")
    directory.mkdir()
    (directory / "policy.yaml").symlink_to(real)
    with pytest.raises(ExecutionPolicyError, match="regular file"):
        load_execution_policy(_env(env, directory))


def test_execution_dir_writable_by_others_is_refused(env, tmp_path):
    directory = tmp_path / "exec"
    write_policy(directory)
    directory.chmod(0o777)
    with pytest.raises(ExecutionPolicyError, match="chmod 700"):
        load_execution_policy(_env(env, directory))


@pytest.mark.parametrize("word", ["on", "Off", "yes", "n"])
def test_bool_like_names_are_refused(env, tmp_path, word):
    directory = tmp_path / "exec"
    write_policy(directory, policy_doc(authorized_operators=[word]))
    with pytest.raises(ExecutionPolicyError, match="boolean"):
        load_execution_policy(_env(env, directory))
