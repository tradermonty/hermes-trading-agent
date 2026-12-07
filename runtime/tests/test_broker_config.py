"""Broker settings: environment and access validated separately, strict legacy migration."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from hermes_trading_runtime.broker_config import (
    CONFIG_ENV,
    EXPECTED_TRADING_ENDPOINTS,
    BrokerConfigError,
    load_broker_settings,
)


def _write(path: Path, data: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else yaml.safe_dump(data))
    return path


def _config(env: dict, tmp_path: Path, broker: dict | None = None, **top) -> Path:
    data: dict = dict(top)
    if broker is not None:
        data["broker"] = broker
    path = _write(tmp_path / "cfg" / "runtime.yaml", data)
    env[CONFIG_ENV] = str(path)
    return path


FULL = {"provider": "alpaca", "environment": "paper", "access": "read", "account_alias": "alpaca-paper-main"}


# --- defaults -------------------------------------------------------------


def test_defaults_are_paper_read_execution_disabled(env):
    s = load_broker_settings(env)
    assert (s.provider, s.environment, s.access) == ("alpaca", "paper", "read")
    assert s.execution_enabled is False
    assert s.source == "default"
    assert s.warnings == ()


def test_default_config_path_is_profile_external(env, home):
    _write(home / "trading-research" / "config.yaml", {"broker": {**FULL, "environment": "live"}})
    s = load_broker_settings(env)
    assert s.environment == "live"
    assert s.source.startswith("file:")


def test_explicit_config_file_that_does_not_exist_is_an_error(env, tmp_path):
    env[CONFIG_ENV] = str(tmp_path / "missing.yaml")
    with pytest.raises(BrokerConfigError, match="does not exist"):
        load_broker_settings(env)


def test_live_read_is_accepted_and_kept_separate_from_access(env, tmp_path):
    _config(env, tmp_path, {**FULL, "environment": "live"})
    s = load_broker_settings(env)
    assert (s.environment, s.access, s.execution_enabled) == ("live", "read", False)


# --- typos and unknown values ----------------------------------------------


@pytest.mark.parametrize("value", ["pape", "Paper", "PAPER", " paper", "papper", "sandbox", "true", "", None, 1])
def test_environment_typos_and_unknown_values_are_rejected(env, tmp_path, value):
    _config(env, tmp_path, {**FULL, "environment": value})
    with pytest.raises(BrokerConfigError, match="broker.environment"):
        load_broker_settings(env)


@pytest.mark.parametrize("value", ["reed", "Read", "write", "trade", "readonly", "", None])
def test_access_typos_and_unknown_values_are_rejected(env, tmp_path, value):
    _config(env, tmp_path, {**FULL, "access": value})
    with pytest.raises(BrokerConfigError, match="broker.access"):
        load_broker_settings(env)


@pytest.mark.parametrize("missing", ["provider", "environment", "access"])
def test_required_broker_fields_must_be_present_in_a_config_file(env, tmp_path, missing):
    broker = {k: v for k, v in FULL.items() if k != missing}
    _config(env, tmp_path, broker)
    with pytest.raises(BrokerConfigError, match=f"broker.{missing}"):
        load_broker_settings(env)


def test_unknown_provider_is_rejected(env, tmp_path):
    _config(env, tmp_path, {**FULL, "provider": "alpacca"})
    with pytest.raises(BrokerConfigError, match="broker.provider"):
        load_broker_settings(env)


@pytest.mark.parametrize(
    "broker,top",
    [
        ({**FULL, "enviroment": "paper"}, {}),  # misspelt key next to the right one
        (FULL, {"brokr": {}}),
        (FULL, {"execution": {"enabled": False, "mode": "auto"}}),
    ],
)
def test_unknown_keys_are_rejected(env, tmp_path, broker, top):
    _config(env, tmp_path, broker, **top)
    with pytest.raises(BrokerConfigError, match="unknown key"):
        load_broker_settings(env)


@pytest.mark.parametrize("text", ["broker: [paper]\n", "- broker\n", "broker: {environment: paper\n"])
def test_malformed_files_are_rejected(env, tmp_path, text):
    path = _write(tmp_path / "bad.yaml", text)
    env[CONFIG_ENV] = str(path)
    with pytest.raises(BrokerConfigError):
        load_broker_settings(env)


# --- execution is a separate permission --------------------------------------


def test_execute_access_without_enabled_execution_is_a_contradiction(env, tmp_path):
    _config(env, tmp_path, {**FULL, "access": "execute"})
    with pytest.raises(BrokerConfigError, match="execution.enabled"):
        load_broker_settings(env)


@pytest.mark.parametrize("access", ["read", "execute"])
def test_enabling_execution_is_refused_in_this_runtime(env, tmp_path, access):
    _config(env, tmp_path, {**FULL, "access": access}, execution={"enabled": True})
    with pytest.raises(BrokerConfigError, match="never executes orders"):
        load_broker_settings(env)


@pytest.mark.parametrize("value", ["false", "no", 0, None])
def test_execution_enabled_must_be_a_real_boolean(env, tmp_path, value):
    _config(env, tmp_path, FULL, execution={"enabled": value})
    with pytest.raises(BrokerConfigError, match="execution.enabled"):
        load_broker_settings(env)


# --- legacy ALPACA_PAPER ------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [("true", "paper"), ("false", "live"), ("TRUE", "paper"), ("False", "live")])
def test_legacy_alpaca_paper_is_migrated_with_a_warning(env, raw, expected):
    env["ALPACA_PAPER"] = raw
    s = load_broker_settings(env)
    assert s.environment == expected
    assert s.access == "read"
    assert s.source == "legacy:ALPACA_PAPER"
    assert any("ALPACA_PAPER" in w for w in s.warnings)


@pytest.mark.parametrize("raw", ["yes", "1", "0", "ture", "paper", " true", "true "])
def test_legacy_alpaca_paper_garbage_is_rejected(env, raw):
    env["ALPACA_PAPER"] = raw
    with pytest.raises(BrokerConfigError, match="ALPACA_PAPER"):
        load_broker_settings(env)


def test_empty_legacy_alpaca_paper_counts_as_unset(env):
    env["ALPACA_PAPER"] = ""
    assert load_broker_settings(env).source == "default"


@pytest.mark.parametrize("raw,environment", [("true", "live"), ("false", "paper")])
def test_contradicting_legacy_and_new_settings_are_rejected(env, tmp_path, raw, environment):
    _config(env, tmp_path, {**FULL, "environment": environment})
    env["ALPACA_PAPER"] = raw
    with pytest.raises(BrokerConfigError, match="contradicts"):
        load_broker_settings(env)


def test_agreeing_legacy_and_new_settings_pass_with_a_removal_warning(env, tmp_path):
    _config(env, tmp_path, FULL)
    env["ALPACA_PAPER"] = "true"
    s = load_broker_settings(env)
    assert s.environment == "paper"
    assert s.source.startswith("file:")
    assert any("remove ALPACA_PAPER" in w for w in s.warnings)


# --- endpoints ----------------------------------------------------------------


@pytest.mark.parametrize("environment", ["paper", "live"])
def test_expected_endpoint_is_accepted(env, tmp_path, environment):
    endpoint = EXPECTED_TRADING_ENDPOINTS[environment]
    _config(env, tmp_path, {**FULL, "environment": environment, "endpoint": endpoint + "/"})
    assert load_broker_settings(env).endpoint == endpoint


@pytest.mark.parametrize(
    "environment,endpoint",
    [
        ("paper", "https://api.alpaca.markets"),  # live endpoint under paper
        ("live", "https://paper-api.alpaca.markets"),
        ("paper", "http://paper-api.alpaca.markets"),  # not https
        ("paper", "https://paper-api.alpaca.markets.evil.example"),
        ("paper", "https://paper-api.alpaca.markets/v2"),
        ("paper", "https://localhost:8080"),
    ],
)
def test_unexpected_endpoint_in_config_is_rejected(env, tmp_path, environment, endpoint):
    _config(env, tmp_path, {**FULL, "environment": environment, "endpoint": endpoint})
    with pytest.raises(BrokerConfigError, match="endpoint"):
        load_broker_settings(env)


@pytest.mark.parametrize("var", ["APCA_API_BASE_URL", "ALPACA_BASE_URL"])
def test_unexpected_endpoint_from_environment_is_rejected(env, var):
    env[var] = "https://api.alpaca.markets"  # live endpoint while settings say paper
    with pytest.raises(BrokerConfigError, match=var):
        load_broker_settings(env)


def test_matching_endpoint_from_environment_is_accepted(env):
    env["APCA_API_BASE_URL"] = EXPECTED_TRADING_ENDPOINTS["paper"]
    assert load_broker_settings(env).environment == "paper"


def test_credentials_file_must_be_absolute(env, tmp_path):
    _config(env, tmp_path, {**FULL, "credentials_file": "relative/alpaca.env"})
    with pytest.raises(BrokerConfigError, match="credentials_file"):
        load_broker_settings(env)


def test_settings_carry_no_secret_values(env, tmp_path):
    _config(env, tmp_path, {**FULL, "credentials_file": "/srv/hermes-broker/alpaca.env"})
    env["ALPACA_API_KEY"] = "AKSECRETVALUE123"
    s = load_broker_settings(env)
    assert "AKSECRETVALUE123" not in repr(s)
    assert s.credentials_file == Path("/srv/hermes-broker/alpaca.env")


# --- review fixes: duplicates, reserved sections, profile .env, odd paths ----------


def test_duplicate_keys_are_rejected(env, tmp_path):
    path = _write(
        tmp_path / "dup.yaml",
        "broker:\n  provider: alpaca\n  environment: live\n  access: read\n  environment: paper\n",
    )
    env[CONFIG_ENV] = str(path)
    with pytest.raises(BrokerConfigError, match="duplicate key 'environment'"):
        load_broker_settings(env)


def test_work_order_sections_are_accepted_in_the_same_file(env, tmp_path):
    _config(
        env,
        tmp_path,
        FULL,
        execution={"enabled": False},
        strategies={"vcp_intraday": {"enabled": False, "mode": "shadow"}},
        market_data={"feed": None},
        delivery={"default": "local"},
        market={"timezone": "America/New_York"},
        display={"timezone": "America/Los_Angeles"},
    )
    assert load_broker_settings(env).environment == "paper"


def test_explicit_config_that_is_a_directory_is_not_reported_as_missing(env, tmp_path):
    (tmp_path / "cfgdir").mkdir()
    env[CONFIG_ENV] = str(tmp_path / "cfgdir")
    with pytest.raises(BrokerConfigError, match="not a regular file"):
        load_broker_settings(env)


def test_default_config_path_that_is_a_directory_is_an_error(env, home):
    (home / "trading-research" / "config.yaml").mkdir(parents=True)
    with pytest.raises(BrokerConfigError, match="not a regular file"):
        load_broker_settings(env)


def test_legacy_flag_in_the_profile_env_is_migrated(env, tmp_path):
    root = tmp_path / "profile"
    root.mkdir()
    (root / ".env").write_text("ALPACA_PAPER=false\n")
    s = load_broker_settings(env, root)
    assert s.environment == "live"
    assert s.source == "legacy:ALPACA_PAPER"


def test_legacy_flag_in_the_profile_env_contradicting_the_config_is_rejected(env, tmp_path):
    root = tmp_path / "profile"
    root.mkdir()
    (root / ".env").write_text('ALPACA_PAPER="false"\n')
    _config(env, tmp_path, FULL)
    with pytest.raises(BrokerConfigError, match="contradicts"):
        load_broker_settings(env, root)


def test_endpoint_in_the_profile_env_is_checked(env, tmp_path):
    root = tmp_path / "profile"
    root.mkdir()
    (root / ".env").write_text("APCA_API_BASE_URL=https://api.alpaca.markets\n")
    with pytest.raises(BrokerConfigError, match="APCA_API_BASE_URL"):
        load_broker_settings(env, root)


def test_shell_and_profile_env_disagreeing_is_rejected(env, tmp_path):
    root = tmp_path / "profile"
    root.mkdir()
    (root / ".env").write_text("ALPACA_PAPER=true\n")
    env["ALPACA_PAPER"] = "false"
    with pytest.raises(BrokerConfigError, match="contradicts"):
        load_broker_settings(env, root)


def test_complex_yaml_key_is_a_config_error_not_a_crash(env, tmp_path):
    path = _write(tmp_path / "c.yaml", "? [a]\n: 1\n")
    env[CONFIG_ENV] = str(path)
    with pytest.raises(BrokerConfigError):
        load_broker_settings(env)


def test_v2_suffix_gets_a_hint(env):
    env["APCA_API_BASE_URL"] = "https://paper-api.alpaca.markets/v2"
    with pytest.raises(BrokerConfigError, match="drop the /v2 suffix"):
        load_broker_settings(env)
