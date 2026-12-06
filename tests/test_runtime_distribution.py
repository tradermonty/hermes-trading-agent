"""HERMES-02a: the runtime package is distributed with the profile, its
version is pinned in one place, and profile updates cannot reach state.

The runtime's own behavior is tested in runtime/tests (CI job `runtime`).
These tests cover the profile side: manifest, lock and update boundary.
"""
from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]

# What `hermes profile install/update` does with a distribution, as read in
# Hermes v0.17.0 hermes_cli/profile_distribution.py::_copy_dist_payload:
# every top-level entry of the staged repo is copied into the profile, except
# names in USER_OWNED_EXCLUDE; an existing directory of the same name is
# removed first (shutil.rmtree) and replaced. So a repo top-level directory
# that Hermes also writes into at runtime loses its runtime contents.
HERMES_USER_OWNED_EXCLUDE = {
    "auth.json", ".env", "state.db", "state.db-shm", "state.db-wal", "hermes_state.db",
    "response_store.db", "response_store.db-shm", "response_store.db-wal", "gateway.pid",
    "gateway_state.json", "processes.json", "auth.lock", "active_profile", ".update_check",
    "errors.log", ".hermes_history", "memories", "sessions", "logs", "plans", "workspace",
    "home", "image_cache", "audio_cache", "document_cache", "browser_screenshots",
    "checkpoints", "sandboxes", "backups", "cache", "hermes-agent", ".worktrees", "profiles",
    "bin", "node_modules", "local",
}
# Profile paths Hermes writes at runtime that are NOT in USER_OWNED_EXCLUDE.
# cron/jobs.json and cron/output/ were observed in an installed profile.
HERMES_RUNTIME_WRITTEN_UNDER_DIST_DIRS = {"cron": ("jobs.json", "output/")}


def _manifest() -> dict:
    return yaml.safe_load((ROOT / "distribution.yaml").read_text())


def _lock() -> dict:
    return yaml.safe_load((ROOT / "data" / "compatibility-lock.yaml").read_text())


def _runtime_pyproject() -> dict:
    return tomllib.loads((ROOT / "runtime" / "pyproject.toml").read_text())


def _runtime_init_version() -> str:
    text = (ROOT / "runtime" / "src" / "hermes_trading_runtime" / "__init__.py").read_text()
    match = re.search(r'^__version__ = "([^"]+)"$', text, re.M)
    assert match, "__version__ not found"
    return match.group(1)


def _tracked_top_level() -> set[str]:
    try:
        out = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("git ls-files unavailable (not a git checkout)")
    return {line.split("/", 1)[0] for line in out.splitlines() if line}


def test_runtime_is_distribution_owned():
    assert "runtime/" in _manifest()["distribution_owned"]
    assert (ROOT / "runtime" / "pyproject.toml").is_file()


def test_lock_runtime_section_matches_the_package():
    runtime = _lock()["runtime"]
    project = _runtime_pyproject()["project"]
    assert runtime["package"] == project["name"] == "hermes-trading-runtime"
    assert str(runtime["version"]) == project["version"] == _runtime_init_version()
    assert runtime["requires_python"] == project["requires-python"] == ">=3.11"
    assert runtime["path"] == "runtime"


def test_runtime_has_cli_entry_point_and_optional_broker_extra():
    project = _runtime_pyproject()["project"]
    assert project["scripts"]["hermes-trading"] == "hermes_trading_runtime.cli:main"
    assert "alpaca" in project["optional-dependencies"]
    # The broker SDK must stay optional: key-free installs need only PyYAML.
    assert all(not d.startswith("alpaca") for d in project["dependencies"])


def test_state_dir_is_declared_with_a_profile_external_default():
    by_name = {e["name"]: e for e in _manifest()["env_requires"]}
    entry = by_name["HERMES_TRADING_STATE_DIR"]
    assert entry["required"] is False
    assert entry["default"] == "${HOME}/trading-research/state"
    # Same root as tickets, different leaf: neither is derived from the other.
    assert by_name["HERMES_TRADE_TICKET_DIR"]["default"] == "${HOME}/trading-research/tickets"
    env_example = (ROOT / ".env.EXAMPLE").read_text()
    assert "HERMES_TRADING_STATE_DIR=${HOME}/trading-research/state" in env_example


def test_one_python_floor_for_profile_tooling_runtime_and_ci():
    root = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["requires-python"]
    assert root == _runtime_pyproject()["project"]["requires-python"] == ">=3.11"
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    versions = set(re.findall(r'python-version: "(3\.\d+)"', ci))
    versions |= set(re.findall(r'"(3\.\d+)"', "".join(re.findall(r"python: \[([^\]]*)\]", ci))))
    assert versions and min(versions, key=lambda v: int(v.split(".")[1])) == "3.11", versions
    assert ">=3.11" in (ROOT / "docs" / "10-runtime-integration.md").read_text()


def test_no_tracked_top_level_entry_is_hermes_user_data():
    """A profile update would skip these names, so shipping one would silently do nothing,
    and shipping state under them would invite overwriting user data."""
    clash = _tracked_top_level() & HERMES_USER_OWNED_EXCLUDE
    assert not clash, f"repo ships Hermes user-owned names: {sorted(clash)}"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Known, pre-existing: the repo ships cron/, and `hermes profile update` (v0.17.0) "
        "rmtree's the profile's cron/ including Hermes-written cron/jobs.json and cron/output/. "
        "Reproduced in an isolated HERMES_HOME. Fix belongs to HERMES-03a (cron sync); until "
        "then back up cron/jobs.json and cron/output/ before updating (docs/10)."
    ),
)
def test_no_tracked_dir_shadows_hermes_runtime_writes():
    shadowed = _tracked_top_level() & set(HERMES_RUNTIME_WRITTEN_UNDER_DIST_DIRS)
    assert not shadowed, f"profile update deletes Hermes runtime data under: {sorted(shadowed)}"
