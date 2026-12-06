"""Where the runtime keeps mutable data.

HERMES_TRADING_STATE_DIR holds runtime state (run DB, raw captures, job
registry, outbox). HERMES_TRADE_TICKET_DIR (TICKET-010) keeps holding
operator-saved trade tickets. Both default under ``${HOME}/trading-research``
so they sit together outside the Hermes profile, but neither is derived from
the other: moving state never moves existing tickets.
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

STATE_DIR_ENV = "HERMES_TRADING_STATE_DIR"
TICKET_DIR_ENV = "HERMES_TRADE_TICKET_DIR"
PROFILE_ROOT_ENV = "HERMES_TRADING_PROFILE_ROOT"

DEFAULT_STATE_DIR = "${HOME}/trading-research/state"
DEFAULT_TICKET_DIR = "${HOME}/trading-research/tickets"

_UNEXPANDED = re.compile(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?")


class PathConfigError(ValueError):
    """A path setting cannot be turned into an absolute directory."""


@dataclass(frozen=True)
class RuntimePaths:
    state_dir: Path
    ticket_dir: Path
    sources: dict[str, str] = field(default_factory=dict)


def expand_path(value: str, env: Mapping[str, str], setting: str) -> Path:
    """Expand ``${HOME}``/``$VAR``/``~`` against *env* and require an absolute result."""

    def _sub(match: re.Match[str]) -> str:
        name = match.group(0).strip("${}")
        if name not in env:
            raise PathConfigError(f"{setting}={value!r}: ${name} is not set")
        return env[name]

    expanded = _UNEXPANDED.sub(_sub, value.strip())
    if expanded.startswith("~"):
        home = env.get("HOME")
        if not home:
            raise PathConfigError(f"{setting}={value!r}: HOME is not set")
        expanded = home + expanded[1:]
    path = Path(expanded)
    if not path.is_absolute():
        raise PathConfigError(f"{setting}={value!r}: must be an absolute path")
    return Path(os.path.normpath(path))


def _resolve(env: Mapping[str, str], setting: str, default: str) -> tuple[Path, str]:
    raw = (env.get(setting) or "").strip()
    if raw:
        return expand_path(raw, env, setting), "env"
    if not env.get("HOME"):
        raise PathConfigError(f"{setting} is unset and HOME is not set; cannot use the default {default}")
    return expand_path(default, env, setting), "default"


def resolve_paths(env: Mapping[str, str]) -> RuntimePaths:
    state_dir, state_src = _resolve(env, STATE_DIR_ENV, DEFAULT_STATE_DIR)
    ticket_dir, ticket_src = _resolve(env, TICKET_DIR_ENV, DEFAULT_TICKET_DIR)
    return RuntimePaths(
        state_dir=state_dir,
        ticket_dir=ticket_dir,
        sources={"state_dir": state_src, "ticket_dir": ticket_src},
    )


def state_dir_conflict(state_dir: Path, protected: Iterable[Path]) -> str | None:
    """Explain why *state_dir* overlaps a protected root, or return None.

    Protected roots are directories that installers rewrite (the Hermes
    profile, the source checkout). State inside one would be replaced on
    ``hermes profile update``; a state dir containing one would mix runtime
    data with distribution files.
    """
    state = Path(os.path.realpath(state_dir))
    for root in protected:
        real_root = Path(os.path.realpath(root))
        if state == real_root or real_root in state.parents:
            return f"{state_dir} is inside {root}, which installs and updates rewrite"
        if state in real_root.parents:
            return f"{state_dir} contains {root}; keep runtime state in its own directory"
    return None
