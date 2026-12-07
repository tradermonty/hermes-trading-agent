"""HERMES-08: the setting names, the implementation, the READMEs and doctor agree.

The getting-started page (docs/11), the READMEs and the settings examples are
checked against the runtime itself: doctor statuses and check names, the CLI
parser, the environment variable constants and the config loaders. A rename
on either side fails here instead of leaving the documentation behind.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

import pytest
import yaml

from hermes_trading_runtime import broker_config, doctor, paths
from hermes_trading_runtime.broker_config import load_broker_settings
from hermes_trading_runtime.cli import build_parser
from hermes_trading_runtime.doctor import STATUS_LEGEND, Status, run_doctor
from hermes_trading_runtime.market_data_settings import load_market_data_settings
from hermes_trading_runtime.market_settings import load_market_settings
from hermes_trading_runtime.vcp.settings import load_vcp_settings

REPO = Path(__file__).resolve().parents[2]
GUIDE = REPO / "docs" / "11-getting-started.md"
EXAMPLES = REPO / "docs" / "examples"
USER_DOCS = [GUIDE, REPO / "README.md", REPO / "README.ja.md", REPO / "runtime" / "README.md"]


def _text(path: Path) -> str:
    assert path.is_file(), f"{path} is missing"
    return path.read_text(encoding="utf-8")


def _doctor_check_names(env: dict[str, str]) -> set[str]:
    return {c.name for c in run_doctor(env).checks}


# --- doctor statuses -------------------------------------------------------


def test_every_status_has_a_legend():
    assert set(STATUS_LEGEND) == set(Status)


@pytest.mark.parametrize("doc", [GUIDE, REPO / "README.md", REPO / "README.ja.md"], ids=lambda p: p.name)
def test_every_doctor_status_is_explained(doc):
    text = _text(doc)
    missing = [s.value for s in Status if f"`{s.value}`" not in text]
    assert not missing, f"{doc.name} does not explain doctor status(es) {missing}"


@pytest.mark.parametrize("doc", [GUIDE, REPO / "README.md", REPO / "README.ja.md"], ids=lambda p: p.name)
def test_no_unknown_status_word_in_docs(doc):
    known = {s.value for s in Status}
    shaped = set(re.findall(r"`([A-Z]+(?:_[A-Z]+)+)`", _text(doc)))
    # Status-shaped words that are not doctor statuses but appear on purpose.
    allowed = {"SYNTHETIC_EXAMPLE", "BLOCKED_UPSTREAM", "NOT_RUN", "REVIEW_READY", "SUBMIT_UNKNOWN", "REDUCE_ONLY"}
    unknown = {w for w in shaped if w.endswith(("_CONFIGURED", "_PENDING", "_FAILED"))} - known - allowed
    assert not unknown, f"{doc.name} names statuses doctor does not have: {sorted(unknown)}"


# --- capability and check names --------------------------------------------


def test_guide_lists_every_doctor_capability(env):
    names = _doctor_check_names(env)
    capabilities = {n for n in names if n.startswith("capability:")}
    assert {f"capability:{c}" for c in doctor.CAPABILITIES} <= capabilities
    text = _text(GUIDE)
    missing = sorted(c for c in capabilities if f"`{c}`" not in text)
    assert not missing, f"docs/11 does not list {missing}"


def test_guide_names_only_real_doctor_checks(env):
    names = _doctor_check_names(env)
    text = _text(GUIDE)
    named = set(re.findall(r"`(capability:[a-z_]+)`", text))
    for line in text.splitlines():
        if line.startswith("|") and "doctor" not in line.lower():
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) >= 2:
                named |= set(re.findall(r"^`([a-z_]+(?::[a-z_]+)?)`$", cells[1]))
    unknown = sorted(n for n in named if n not in names)
    assert not unknown, f"docs/11 names doctor checks that do not exist: {unknown}"


# --- commands ----------------------------------------------------------------


def _subcommands(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in parser._actions:  # argparse has no public accessor
        if isinstance(action, argparse._SubParsersAction):
            return dict(action.choices)
    return {}


def _resolves(words: list[str]) -> bool:
    parser = build_parser()
    for i, word in enumerate(words):
        subs = _subcommands(parser)
        if not subs:
            return True  # reached a leaf command; the rest are arguments
        if word not in subs:
            return False
        parser = subs[word]
    return True


@pytest.mark.parametrize("doc", USER_DOCS, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_documented_commands_exist(doc):
    text = _text(doc)
    bad = []
    for match in re.finditer(r"hermes-trading((?:\s+[a-z][a-z-]*){1,2})", text):
        words = match.group(1).split()
        if not _resolves(words[:2]):
            bad.append("hermes-trading " + " ".join(words))
    assert not bad, f"{doc.name} documents commands the CLI does not have: {sorted(set(bad))}"


def test_command_check_rejects_a_renamed_command():
    assert _resolves(["review", "record"])
    assert not _resolves(["review", "recrod"])
    assert not _resolves(["capture"])


# --- environment variables -------------------------------------------------

RUNTIME_ENV = {
    broker_config.CONFIG_ENV,
    paths.STATE_DIR_ENV,
    paths.TICKET_DIR_ENV,
    paths.PROFILE_ROOT_ENV,
    doctor.CTS_ENV,
}


def test_guide_settings_table_matches_runtime_constants():
    text = _text(GUIDE)
    table = text.split("## Minimal settings", 1)[1].split("\n## ", 1)[0]
    documented = set(re.findall(r"`([A-Z][A-Z0-9_]+)`", table))
    assert documented == RUNTIME_ENV


def test_env_example_declares_the_profile_side_settings():
    text = _text(REPO / ".env.EXAMPLE")
    declared = set(re.findall(r"^([A-Z][A-Z0-9_]+)=", text, flags=re.M))
    # The profile root is a per-command option, not a profile .env setting.
    assert RUNTIME_ENV - {paths.PROFILE_ROOT_ENV} <= declared


# --- settings examples ------------------------------------------------------


@pytest.mark.parametrize("name", ["runtime-config.minimal.yaml", "runtime-config.reference.yaml"])
def test_settings_example_loads_and_passes_doctor(env, name):
    env = dict(env, **{broker_config.CONFIG_ENV: str(EXAMPLES / name)})
    settings = load_broker_settings(env)
    assert (settings.provider, settings.environment, settings.access) == ("alpaca", "paper", "read")
    assert settings.execution_enabled is False
    load_market_settings(env)
    load_market_data_settings(env)
    assert load_vcp_settings(env).enabled is False
    report = run_doctor(env)
    bad = [(c.name, c.status.value) for c in report.checks if c.status in (Status.ERROR, Status.WARN)]
    assert not bad
    assert report.exit_code == 0


def test_reference_example_covers_every_section():
    data = yaml.safe_load(_text(EXAMPLES / "runtime-config.reference.yaml"))
    assert set(data) == broker_config._TOP_KEYS | broker_config.RESERVED_TOP_KEYS


def test_guide_links_the_examples_and_the_verification_record():
    text = _text(GUIDE)
    for link in re.findall(r"\]\(((?:examples|verification)/[^)#]+)\)", text):
        assert (REPO / "docs" / link).is_file(), f"docs/11 links a missing file: {link}"
