"""The contract with CTS ``vcp-intraday-entry`` and the capability gate (HERMES-07).

The judge, its thresholds and its statuses belong to CTS. This module only

* decides whether the capability may run (``check_availability``): the skill
  must be in the index *and* its CLI present at the CTS revision this profile
  pins in ``data/compatibility-lock.yaml``. A checkout at another revision is
  ``UNPINNED`` even if it has the skill, because the judge would then come
  from a revision nobody verified with this runtime;
* says which results may become a notification (``is_notification_candidate``):
  only a live ``ALERT_READY``. Offline ``CONFIRMED`` / ``REPLAY_ELIGIBLE`` and a
  CLI exit code of 0 are never a notification or an order permission;
* runs the pinned CLI as a subprocess (``CtsCliEvaluator``). The review ZIP of
  the skill is never copied into this repository.

Statuses mirror the CTS SKILL.md at the commit that first indexed the skill
(4f936fa, 2026-12-06, CTS main, not yet the pin). If a later pin changes them,
report the difference as a contract change; do not remap them here.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from .. import cts
from .settings import VcpSettings

SKILL_ID = "vcp-intraday-entry"
CLI_RELPATH = Path("skills") / SKILL_ID / "scripts" / "check_vcp_intraday_entry.py"
EVALUATION_TIMEOUT_SECONDS = 30

# Statuses CTS documents. Unknown statuses are recorded as they came and are
# never notification candidates.
OFFLINE_ONLY = frozenset({"CONFIRMED", "REPLAY_ELIGIBLE"})
LIVE_SUPPRESSED = frozenset({"STALE", "DUPLICATE"})
COMMON = frozenset({"WAIT", "DATA_INSUFFICIENT", "INVALIDATED", "SKIP", "EXPIRED"})
NOTIFY = "ALERT_READY"
KNOWN_STATUSES = OFFLINE_ONLY | LIVE_SUPPRESSED | COMMON | {NOTIFY}
# Statuses after which this plan has nothing left to watch in the session.
TERMINAL = frozenset({"INVALIDATED", "SKIP", "EXPIRED"})


class Capability(str, Enum):
    AVAILABLE = "AVAILABLE"
    BLOCKED_UPSTREAM = "BLOCKED_UPSTREAM"  # the pinned CTS does not ship the judge
    UNPINNED = "UNPINNED"  # the checkout is not the tested pin
    DISABLED = "DISABLED"  # strategies.vcp_intraday.enabled is false
    NOT_CONFIGURED = "NOT_CONFIGURED"  # no CTS checkout, or no market data feed


class CapabilityUnavailable(RuntimeError):
    """The VCP shadow capability may not run in this setup."""


@dataclass(frozen=True)
class Availability:
    capability: Capability
    reason: str
    cts_revision: str | None
    pinned_revision: str | None
    cli_path: Path | None = None
    # True when the capability is off only because a check could not run
    # (git or the dependency probe failed or timed out), not because of a
    # known cause. A running session records it and keeps going.
    transient: bool = False

    @property
    def enabled(self) -> bool:
        return self.capability is Capability.AVAILABLE

    def require(self) -> None:
        if not self.enabled:
            raise CapabilityUnavailable(f"VCP shadow monitoring is {self.capability.value}: {self.reason}")

    def to_dict(self) -> dict:
        return {
            "capability": self.capability.value,
            "reason": self.reason,
            "cts_revision": self.cts_revision,
            "pinned_revision": self.pinned_revision,
            "skill": SKILL_ID,
        }


def local_changes(path: Path) -> bool | None:
    """Uncommitted changes to the index or the skill in a CTS checkout; None if git cannot tell."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "status", "--porcelain", "--untracked-files=all", "--",
             "skills-index.yaml", str(Path("skills") / SKILL_ID), ":(exclude,glob)**/__pycache__/**"],
            capture_output=True, text=True, check=False, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return bool(proc.stdout.strip())


CHECK_FAILED = "CHECK_FAILED: "  # prefix for a probe that could not run (transient)


def judge_dependency_missing(python: str | None = None) -> str | None:
    """What the CTS CLI needs that ``python`` lacks (Python >= 3.11, pandas-market-calendars), or None.

    Spawns an interpreter that imports pandas: run it at start or in doctor,
    not inside a poll's 90 s budget.
    """
    code = ("import sys; assert sys.version_info >= (3, 11), 'python < 3.11'; "
            "import pandas_market_calendars")
    try:
        proc = subprocess.run([python or sys.executable, "-B", "-c", code], capture_output=True, text=True,
                              check=False, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{CHECK_FAILED}cannot run {python or sys.executable}: {exc}"
    if proc.returncode != 0:
        tail = (proc.stderr.strip().splitlines() or ["failed"])[-1]
        return f"the CTS CLI needs Python 3.11+ and pandas-market-calendars ({tail[:160]})"
    return None


def check_availability(
    checkout: cts.CtsCheckout | None,
    lock: cts.ProfileLock | None,
    settings: VcpSettings | None,
    *,
    feed_configured: bool,
    changed: Callable[[Path], bool | None] = local_changes,
    missing_dependency: Callable[[], str | None] = judge_dependency_missing,
) -> Availability:
    """Upstream first: the reason the capability is off upstream is shown even when disabled locally.

    ``changed`` and ``missing_dependency`` run only once everything before
    them passed, so the default (blocked or disabled) never spawns them.
    """
    pinned = lock.cts_revision if lock else None
    if checkout is None:
        return Availability(Capability.NOT_CONFIGURED, "no CTS checkout (CLAUDE_TRADING_SKILLS_REPO is not set)",
                            None, pinned)
    revision = checkout.revision
    if SKILL_ID not in checkout.skill_ids:
        return Availability(Capability.BLOCKED_UPSTREAM,
                            f"{SKILL_ID} is not in the CTS skills index at {revision or 'an unknown revision'}",
                            revision, pinned)
    cli = checkout.path / CLI_RELPATH
    if not cli.is_file():
        return Availability(Capability.BLOCKED_UPSTREAM, f"{CLI_RELPATH} is missing from the CTS checkout",
                            revision, pinned)
    if not pinned or revision != pinned:
        return Availability(
            Capability.UNPINNED,
            f"the CTS checkout ({revision or 'unknown revision'}) is not the tested pin ({pinned or 'none'}); "
            "move the pin in data/compatibility-lock.yaml after validating that revision",
            revision, pinned,
        )
    if settings is None or not settings.enabled:
        return Availability(Capability.DISABLED, "strategies.vcp_intraday.enabled is false", revision, pinned)
    if not feed_configured:
        return Availability(Capability.NOT_CONFIGURED, "market_data.feed is not set; VCP needs an explicit feed",
                            revision, pinned)
    dirty = changed(checkout.path)
    if dirty is not False:
        why = "has uncommitted changes" if dirty else "cannot be checked with git"
        return Availability(Capability.UNPINNED,
                            f"the CTS index or {SKILL_ID} at the pinned revision {why}; only the committed pin is used",
                            revision, pinned, transient=dirty is None)
    missing = missing_dependency()
    if missing:
        return Availability(Capability.NOT_CONFIGURED, missing, revision, pinned,
                            transient=missing.startswith(CHECK_FAILED))
    return Availability(Capability.AVAILABLE, f"{SKILL_ID} at pinned {revision}", revision, pinned, cli)


def is_notification_candidate(result: Mapping, *, mode: str) -> bool:
    """Only a live run's ``ALERT_READY`` that CTS itself stamped ``mode: live``."""
    return mode == "live" and result.get("mode") == "live" and result.get("status") == NOTIFY


@dataclass(frozen=True)
class EvalOutcome:
    result: dict
    exit_code: int
    stderr: str


class CtsCliEvaluator:
    """Runs the pinned CTS CLI with the snapshot on stdin; never a network or broker call.

    Exit 0 means the CLI produced a JSON result, not that anything may be
    notified or traded. Exit 2 (``INVALID_INPUT``) and 1
    (``CALENDAR_UNAVAILABLE``) come back as results with that status.
    """

    def __init__(self, cli_path: Path, *, python: str | None = None,
                 timeout: float = EVALUATION_TIMEOUT_SECONDS) -> None:
        self.cli_path = cli_path
        self.python = python or sys.executable
        self.timeout = timeout

    @classmethod
    def from_availability(cls, availability: Availability, **kw) -> CtsCliEvaluator:  # noqa: ANN003
        availability.require()
        assert availability.cli_path is not None
        return cls(availability.cli_path, **kw)

    def evaluate(self, snapshot: dict, *, mode: str, planner: Path | None = None, screener: Path | None = None,
                 claim_dir: Path | None = None) -> EvalOutcome:
        args = [self.python, str(self.cli_path), "--input", "-", "--mode", mode]
        if mode == "live":
            if not (planner and screener and claim_dir):
                raise ValueError("live mode needs the frozen planner, screener and a persistent claim dir")
            args += ["--planner", str(planner), "--screener", str(screener), "--state-dir", str(claim_dir)]
        try:
            proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
                args,
                input=json.dumps(snapshot),
                capture_output=True,
                text=True,
                timeout=self.timeout,
                cwd=self.cli_path.parent.parent,
                check=False,
                # No __pycache__ inside the CTS checkout: it would read as a local change.
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
        except subprocess.TimeoutExpired:
            # In live mode CTS may already have claimed the alert: its state is unknown.
            return EvalOutcome(result={"status": "CLI_TIMEOUT", "error": f"no result within {self.timeout} s"},
                               exit_code=-1, stderr="")
        if proc.returncode == 0:
            try:
                result = json.loads(proc.stdout)
            except json.JSONDecodeError:
                result = {"status": "INVALID_OUTPUT", "error": "CTS stdout was not JSON"}
        else:
            try:
                result = json.loads(proc.stderr.strip().splitlines()[-1])
            except (json.JSONDecodeError, IndexError):
                result = {"status": "CLI_ERROR", "error": proc.stderr.strip()[-500:]}
            if not isinstance(result, dict):
                result = {"status": "CLI_ERROR", "error": str(result)[:500]}
        return EvalOutcome(result=result, exit_code=proc.returncode, stderr=proc.stderr[-2000:])
