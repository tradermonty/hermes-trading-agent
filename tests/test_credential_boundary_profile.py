"""HERMES-02b, profile side: no shipped file hands broker keys to the research agent.

Every Alpaca key can place orders. The runtime's own checks live in
runtime/tests/test_credential_boundary.py; these pin the distributed files.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SECRET_NAMES = ("ALPACA_API_KEY", "ALPACA_SECRET_KEY", "APCA_API_KEY_ID", "APCA_API_SECRET_KEY")
BROKER_NAMES = SECRET_NAMES + ("ALPACA_PAPER",)


def test_config_passthrough_carries_no_broker_variables():
    config = yaml.safe_load((ROOT / "config.yaml").read_text())
    passthrough = config["terminal"]["env_passthrough"]
    assert not set(passthrough) & set(BROKER_NAMES)
    # The runtime settings the agent may need are passed instead.
    assert "HERMES_TRADING_CONFIG" in passthrough
    assert "HERMES_TRADING_STATE_DIR" in passthrough


def test_env_example_assigns_no_broker_variables():
    text = (ROOT / ".env.EXAMPLE").read_text()
    for name in BROKER_NAMES:
        assert not re.search(rf"^\s*(export\s+)?{name}\s*=", text, re.M), name
    assert "HERMES_TRADING_CONFIG=${HOME}/trading-research/config.yaml" in text


def test_distribution_does_not_ask_for_broker_keys():
    manifest = yaml.safe_load((ROOT / "distribution.yaml").read_text())
    names = {e["name"] for e in manifest["env_requires"]}
    assert not names & set(BROKER_NAMES)
    entry = next(e for e in manifest["env_requires"] if e["name"] == "HERMES_TRADING_CONFIG")
    assert entry["required"] is False
    assert entry["default"] == "${HOME}/trading-research/config.yaml"


def test_api_requirements_keep_alpaca_credentials_with_the_adapter():
    alpaca = yaml.safe_load((ROOT / "data/api-requirements.yaml").read_text())["providers"]["alpaca"]
    assert alpaca["env_vars"] == []
    assert alpaca["credentials"] == "broker_adapter_only"
    assert alpaca["default_mode"] == "paper_read_only"


def test_mcp_example_does_not_pass_broker_keys_to_a_child_process():
    text = (ROOT / "mcp.example.json").read_text()
    json.loads(text)
    for name in SECRET_NAMES:
        assert name not in text


def test_runtime_docs_cover_migration_and_rollback():
    text = (ROOT / "docs/10-runtime-integration.md").read_text()
    section = text.split("## Broker settings and the credential boundary (HERMES-02b)", 1)[1]
    for heading in ("### Settings", "### Credential boundary", "### Migration from 0.1.x", "### Rollback"):
        assert heading in section
    assert "ALPACA_PAPER" in section
    assert "env_passthrough" in section
