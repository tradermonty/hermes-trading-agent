"""HERMES_TRADING_STATE_DIR and its relation to HERMES_TRADE_TICKET_DIR."""
from __future__ import annotations

from pathlib import Path

import pytest

from hermes_trading_runtime.paths import (
    PathConfigError,
    resolve_paths,
    state_dir_conflict,
)


def test_defaults_live_under_one_profile_external_root(env, home: Path):
    paths = resolve_paths(env)
    assert paths.state_dir == home / "trading-research" / "state"
    assert paths.ticket_dir == home / "trading-research" / "tickets"
    assert paths.sources == {"state_dir": "default", "ticket_dir": "default"}


def test_env_overrides_expand_home_literal(env, home: Path):
    env["HERMES_TRADING_STATE_DIR"] = "${HOME}/custom/state"
    env["HERMES_TRADE_TICKET_DIR"] = "~/custom/tickets"
    paths = resolve_paths(env)
    assert paths.state_dir == home / "custom" / "state"
    assert paths.ticket_dir == home / "custom" / "tickets"
    assert paths.sources == {"state_dir": "env", "ticket_dir": "env"}


def test_ticket_dir_is_not_derived_from_state_dir(env, home: Path):
    """Moving state must not silently move existing tickets (TICKET-010 default kept)."""
    env["HERMES_TRADING_STATE_DIR"] = str(home / "elsewhere")
    assert resolve_paths(env).ticket_dir == home / "trading-research" / "tickets"


def test_empty_value_means_default(env, home: Path):
    env["HERMES_TRADING_STATE_DIR"] = "   "
    assert resolve_paths(env).state_dir == home / "trading-research" / "state"


@pytest.mark.parametrize("value", ["relative/state", "$UNSET_VAR/state", "${NOPE}/x"])
def test_relative_or_unexpanded_values_are_rejected(env, value: str):
    env["HERMES_TRADING_STATE_DIR"] = value
    with pytest.raises(PathConfigError, match="HERMES_TRADING_STATE_DIR"):
        resolve_paths(env)


def test_missing_home_is_an_error_for_the_default():
    with pytest.raises(PathConfigError, match="HOME"):
        resolve_paths({})


def test_state_inside_profile_root_is_a_conflict(tmp_path: Path):
    profile = tmp_path / "profiles" / "trading-research-assistant"
    assert state_dir_conflict(profile / "state", [profile])
    assert state_dir_conflict(profile, [profile])
    # A state dir that contains the profile would also be rewritten by updates' neighbours.
    assert state_dir_conflict(tmp_path, [profile])
    assert state_dir_conflict(tmp_path / "trading-research" / "state", [profile]) is None
