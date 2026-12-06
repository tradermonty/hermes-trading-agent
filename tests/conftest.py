"""Shared pytest hooks.

Upstream-gated tests need a claude-trading-skills checkout at
`CLAUDE_TRADING_SKILLS_REPO`. They are identified by the `upstream` marker
or by using the `upstream_source` fixture, not by the wording of their
skip reason.

HERMES_REQUIRE_UPSTREAM=1 (set in CI) makes them mandatory:

- the run stops at start-up if CLAUDE_TRADING_SKILLS_REPO is unset or the
  path lacks skills-index.yaml, skills/ or workflows/, and
- any upstream-gated test that skips, for whatever reason, turns the run
  into a failure, so a required integration check cannot disappear as a
  skip. A skipped test module (collection-level skip) also fails the run.

Without the variable, local runs keep the existing behavior: upstream-gated
tests skip with a reason that `pytest -ra` lists, and the summary below
names them.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

_REPO_ENV = "CLAUDE_TRADING_SKILLS_REPO"
_REQUIRE_ENV = "HERMES_REQUIRE_UPSTREAM"
_UPSTREAM_FIXTURE = "upstream_source"
_upstream_nodeids: set[str] = set()
_upstream_skips: list[str] = []
_collection_skips: list[str] = []


def _require_upstream() -> bool:
    value = os.environ.get(_REQUIRE_ENV, "").strip().lower()
    if value in ("", "0", "false", "no"):
        return False
    if value in ("1", "true", "yes"):
        return True
    raise pytest.UsageError(f"{_REQUIRE_ENV}={value!r}: use 1 or 0")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "upstream: needs a claude-trading-skills checkout at CLAUDE_TRADING_SKILLS_REPO",
    )


def pytest_sessionstart(session: pytest.Session) -> None:
    if not _require_upstream():
        return
    src = os.environ.get(_REPO_ENV)
    if not src:
        pytest.exit(f"{_REQUIRE_ENV}=1 but {_REPO_ENV} is not set", returncode=2)
    root = Path(src).expanduser()
    missing = [
        name
        for name, ok in (
            ("skills-index.yaml", (root / "skills-index.yaml").is_file()),
            ("skills/", (root / "skills").is_dir()),
            ("workflows/", (root / "workflows").is_dir()),
        )
        if not ok
    ]
    if missing:
        pytest.exit(f"{_REQUIRE_ENV}=1 but {root} lacks {', '.join(missing)}", returncode=2)


def pytest_collection_modifyitems(session: pytest.Session, config: pytest.Config, items) -> None:  # type: ignore[no-untyped-def]
    for item in items:
        if item.get_closest_marker("upstream") or _UPSTREAM_FIXTURE in getattr(item, "fixturenames", ()):
            _upstream_nodeids.add(item.nodeid)


def pytest_collectreport(report: pytest.CollectReport) -> None:
    if report.skipped:
        _collection_skips.append(report.nodeid)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if report.skipped and report.nodeid in _upstream_nodeids:
        _upstream_skips.append(report.nodeid)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if not _require_upstream() or session.exitstatus != 0:
        return
    if _upstream_skips or _collection_skips:
        session.exitstatus = 1


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:  # type: ignore[no-untyped-def]
    if not (_upstream_skips or _collection_skips):
        return
    label = f"FAILED ({_REQUIRE_ENV}=1)" if _require_upstream() else "skipped"
    terminalreporter.section("upstream-gated tests")
    if _upstream_skips:
        terminalreporter.write_line(f"{len(_upstream_skips)} upstream-gated test(s) {label}:")
        for nodeid in _upstream_skips:
            terminalreporter.write_line(f"  {nodeid}")
    if _collection_skips:
        terminalreporter.write_line(f"{len(_collection_skips)} test module(s) skipped at collection ({label}):")
        for nodeid in _collection_skips:
            terminalreporter.write_line(f"  {nodeid}")
