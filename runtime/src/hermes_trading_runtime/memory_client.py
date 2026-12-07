"""Calls into the pinned trader-memory-core lifecycle (HERMES-05b).

The bridge never edits memory YAML itself. It runs the CTS
``thesis_store.py`` CLI of the checkout in ``CLAUDE_TRADING_SKILLS_REPO``
against the user's thesis state directory, using only its public
subcommands: ``get``, ``open-position`` and ``trim``.

The pinned trader-memory-core has no event id on ``open-position`` / ``trim``
and no way to ask "was event X applied?". So a call whose outcome is not
known (the process stopped, timed out, or exited non-zero) is never simply
sent again: the bridge reads the thesis back and compares it with what it
read before the call (see ``memory_bridge``).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import yaml

THESIS_STORE = Path("skills") / "trader-memory-core" / "scripts" / "thesis_store.py"


class MemoryError_(Exception):  # noqa: N801 - avoid shadowing the builtin MemoryError
    """The memory call failed; whether it changed the thesis is not known."""


class ThesisNotFound(Exception):
    """The thesis id is not in the memory state directory."""


class MemoryClient(Protocol):
    def get(self, thesis_id: str) -> dict[str, Any]:
        """The thesis as stored now; ThesisNotFound when it is not there."""

    def open_position(self, thesis_id: str, *, shares: str, price: str, actual_date: str, reason: str) -> None:
        """Run the lifecycle open-position call; MemoryError_ when it did not report success."""

    def trim(self, thesis_id: str, *, shares_sold: str, price: str, date: str, reason: str) -> None:
        """Run the lifecycle trim call; MemoryError_ when it did not report success."""

    def list_ticker(self, ticker: str) -> list[dict[str, Any]]:
        """Index entries (thesis_id, status, ...) for one ticker; lightweight, not a complete export."""


@dataclass
class CtsMemoryClient:
    """trader-memory-core through its CLI, against one thesis state directory."""

    cts_root: Path
    memory_dir: Path
    python: str = sys.executable
    timeout: float = 60.0
    # File descriptors the lifecycle process inherits (the bridge lock).
    inherit_fds: tuple[int, ...] = ()

    @property
    def script(self) -> Path:
        return self.cts_root / THESIS_STORE

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        if not self.script.is_file():
            raise MemoryError_(f"{self.script} not found; is CLAUDE_TRADING_SKILLS_REPO a claude-trading-skills checkout?")
        env = dict(os.environ)
        # Never write bytecode into the read-only CTS checkout.
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            return subprocess.run(
                [self.python, str(self.script), "--state-dir", str(self.memory_dir), *args],
                capture_output=True, text=True, check=False, timeout=self.timeout,
                cwd=str(self.script.parent), env=env, pass_fds=self.inherit_fds,
            )
        except subprocess.TimeoutExpired as exc:
            raise MemoryError_(f"trader-memory-core did not answer within {self.timeout:.0f}s") from exc
        except OSError as exc:
            raise MemoryError_(f"could not run trader-memory-core: {exc}") from exc

    def get(self, thesis_id: str) -> dict[str, Any]:
        proc = self._run("get", thesis_id)
        if proc.returncode != 0:
            message = (proc.stderr or proc.stdout).strip()
            if "not found" in message.lower() or "no such" in message.lower():
                raise ThesisNotFound(message)
            raise MemoryError_(f"trader-memory-core get {thesis_id} failed: {message}")
        data = yaml.safe_load(proc.stdout)
        if not isinstance(data, dict) or data.get("thesis_id") != thesis_id:
            raise MemoryError_(f"trader-memory-core get {thesis_id} returned something else")
        return data

    def list_ticker(self, ticker: str) -> list[dict[str, Any]]:
        proc = self._run("list", "--ticker", ticker)
        if proc.returncode != 0:
            raise MemoryError_(f"trader-memory-core list failed: {(proc.stderr or proc.stdout).strip()}")
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            raise MemoryError_("trader-memory-core list did not return JSON") from None
        if not isinstance(data, list):
            raise MemoryError_("trader-memory-core list did not return a list")
        return [d for d in data if isinstance(d, dict)]

    def open_position(self, thesis_id: str, *, shares: str, price: str, actual_date: str, reason: str) -> None:
        proc = self._run("open-position", thesis_id, "--shares", shares, "--actual-price", price,
                         "--actual-date", actual_date, "--event-date", actual_date, "--reason", reason)
        if proc.returncode != 0:
            raise MemoryError_((proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}")

    def trim(self, thesis_id: str, *, shares_sold: str, price: str, date: str, reason: str) -> None:
        proc = self._run("trim", thesis_id, "--shares-sold", shares_sold, "--price", price,
                         "--date", date, "--event-date", date, "--reason", reason)
        if proc.returncode != 0:
            raise MemoryError_((proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}")
