"""Shared fixtures for the runtime tests.

Every test gets an isolated HOME and an environment without the real
HERMES_* / CLAUDE_TRADING_SKILLS_REPO / ALPACA_* values, so a developer's
shell or profile .env can never leak into a test or be written to.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def env(home: Path) -> dict[str, str]:
    return {"HOME": str(home), "PATH": "/usr/bin:/bin"}


def make_cts(root: Path, skill_ids: list[str]) -> Path:
    """A minimal claude-trading-skills checkout (no git) for doctor tests."""
    (root / "skills").mkdir(parents=True)
    (root / "workflows").mkdir()
    for skill_id in skill_ids:
        (root / "skills" / skill_id).mkdir()
        (root / "skills" / skill_id / "SKILL.md").write_text(f"# {skill_id}\n")
    (root / "skills-index.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "skills": [{"id": s} for s in skill_ids]})
    )
    return root


def make_profile(root: Path, *, cts_revision: str = "a" * 40, runtime_version: str | None = None) -> Path:
    """A minimal profile root carrying data/compatibility-lock.yaml."""
    from hermes_trading_runtime import __version__

    (root / "data").mkdir(parents=True)
    lock = {
        "schema_version": 1,
        "claude_trading_skills": {"revision": cts_revision},
        "runtime": {
            "package": "hermes-trading-runtime",
            "version": runtime_version or __version__,
            "requires_python": ">=3.11",
            "path": "runtime",
        },
    }
    (root / "data" / "compatibility-lock.yaml").write_text(yaml.safe_dump(lock))
    return root


@pytest.fixture
def cts_factory(tmp_path: Path):
    def _make(skill_ids: list[str], name: str = "cts") -> Path:
        return make_cts(tmp_path / name, skill_ids)

    return _make


@pytest.fixture
def profile_factory(tmp_path: Path):
    def _make(name: str = "profile", **kwargs) -> Path:
        return make_profile(tmp_path / name, **kwargs)

    return _make
