"""Credential boundary between the research agent and the broker adapter.

Every Alpaca key pair can place orders, so the research side (the Hermes
agent, its shell and its profile files) must not be able to read one. The
boundary is an operating-system one: the credentials file belongs to a
different user and is not readable by the user running the research side.

These checks look at real state only: the running user's effective uid, the
owners of the file and of the directory that blocks access, and whether
``open()`` succeeds. They report variable *names* and never return or print
a value. A separate process is not treated as isolation.
"""
from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from .doctor_status import Status

BROKER_SECRET_ENV_NAMES = (
    "ALPACA_API_KEY",
    "ALPACA_SECRET_KEY",
    "APCA_API_KEY_ID",
    "APCA_API_SECRET_KEY",
)

_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


@dataclass(frozen=True)
class BoundaryResult:
    status: Status
    detail: str


@dataclass(frozen=True)
class ConfigScan:
    """Broker secret names a profile ``config.yaml`` hands to the agent."""

    names: tuple[str, ...]
    problem: str | None = None  # set when the file could not be checked


def exposed_secret_env_names(env: Mapping[str, str]) -> list[str]:
    """Broker secret variables set to a non-empty value in *env*."""
    return [name for name in BROKER_SECRET_ENV_NAMES if env.get(name)]


def _walk_mapping_keys(node: object) -> Iterable[str]:
    if isinstance(node, Mapping):
        for key, value in node.items():
            yield str(key)
            yield from _walk_mapping_keys(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_mapping_keys(item)


def scan_profile_config(profile_root: Path) -> ConfigScan:
    """Broker secret names in ``terminal.env_passthrough`` or any ``env`` mapping.

    ``hermes mcp add --env KEY=VALUE`` writes literal values under
    ``mcp_servers.<name>.env``; any mapping key equal to a secret name counts.
    A config that cannot be read or parsed is reported, not passed as clean.
    """
    config = profile_root / "config.yaml"
    if not config.exists():
        return ConfigScan(())
    try:
        data = yaml.safe_load(config.read_text())
    except OSError as exc:
        return ConfigScan((), f"{config}: cannot read ({exc.strerror})")
    except yaml.YAMLError as exc:
        return ConfigScan((), f"{config}: not valid YAML ({exc.__class__.__name__})")
    if data is None:
        return ConfigScan(())
    if not isinstance(data, Mapping):
        return ConfigScan((), f"{config}: top level is not a mapping")
    found: set[str] = set()
    terminal = data.get("terminal")
    passthrough = terminal.get("env_passthrough") if isinstance(terminal, Mapping) else None
    if passthrough is not None and not isinstance(passthrough, list):
        return ConfigScan((), f"{config}: terminal.env_passthrough is not a list")
    for item in passthrough or []:
        if str(item).strip() in BROKER_SECRET_ENV_NAMES:
            found.add(str(item).strip())
    for key in _walk_mapping_keys(data):
        if key in BROKER_SECRET_ENV_NAMES:
            found.add(key)
    return ConfigScan(tuple(n for n in BROKER_SECRET_ENV_NAMES if n in found))


def profile_passthrough_secret_names(profile_root: Path) -> list[str]:
    """Broker secret names the profile ``config.yaml`` hands to the agent."""
    return list(scan_profile_config(profile_root).names)


def read_env_file(path: Path, names: Iterable[str]) -> dict[str, str]:
    """Values of *names* assigned in a dotenv file (quotes stripped).

    Only call this for non-secret names (mode flags, endpoints).
    """
    wanted = set(names)
    values: dict[str, str] = {}
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return values
    for line in lines:
        if line.lstrip().startswith("#"):
            continue
        match = _ENV_LINE.match(line)
        if match and match.group(1) in wanted:
            value = match.group(2)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[match.group(1)] = value
    return values


def env_file_secret_names(path: Path) -> list[str]:
    """Broker secret names assigned a non-empty value in a dotenv file.

    The value is only tested for emptiness; it is not kept or returned.
    """
    if not path.is_file():
        return []
    assigned = read_env_file(path, BROKER_SECRET_ENV_NAMES)
    return [name for name in BROKER_SECRET_ENV_NAMES if assigned.get(name, "").strip("'\"")]


def profile_env_secret_names(profile_root: Path) -> list[str]:
    return env_file_secret_names(profile_root / ".env")


def _blocking_ancestor(path: Path) -> tuple[Path, os.stat_result] | None:
    """The deepest ancestor of *path* this user can stat (the one blocking access)."""
    for parent in path.parents:
        try:
            return parent, parent.stat()
        except PermissionError:
            continue
        except OSError:
            return None
    return None


def _chain_problem(path: Path, uid: int, *, include_self: bool) -> str | None:
    """Why the research user could replace *path* or one of its directories.

    Walks from ``/`` down with ``lstat``: any symlink, or any directory the
    research user owns or can write without the sticky bit, lets it swap the
    file (or the directory holding it) for one of its own. Components it
    cannot reach are skipped: it cannot touch those either.
    """
    parts = [*reversed(path.parents)] + ([path] if include_self else [])
    for part in parts:
        try:
            info = os.lstat(part)
        except PermissionError:
            break
        except OSError as exc:
            return f"{part}: cannot check ({exc.strerror})"
        if stat.S_ISLNK(info.st_mode):
            return f"{part} is a symlink; use the real path so it cannot be redirected"
        if part == path or not stat.S_ISDIR(info.st_mode):
            continue
        if info.st_uid == uid:
            return (
                f"{part} is owned by uid {uid}, the user running the research side; "
                "it can rename or replace what is inside"
            )
        if os.access(part, os.W_OK) and not info.st_mode & stat.S_ISVTX:
            return f"{part} is writable by uid {uid} without the sticky bit; it can replace what is inside"
    return None


def check_credentials_file(path: Path | None) -> BoundaryResult:
    """Can the user running this process read *path*, or take control of it?

    OK only when this user is not root; no component of the path is a
    symlink; no directory on the path is owned by, or (without the sticky
    bit) writable by, this user; the file is a regular file owned by another
    user; and the open attempt is refused by the operating system. When the
    file cannot even be looked at, the same holds for the directory that
    blocks it.
    """
    if path is None:
        return BoundaryResult(
            Status.NOT_CONFIGURED,
            "broker.credentials_file is not set; no broker credentials are configured "
            "(the read-only Alpaca adapter reads it when `hermes-trading alpaca capture` runs as the broker user)",
        )
    uid = os.geteuid()
    if uid == 0:
        return BoundaryResult(
            Status.ERROR,
            "the research side runs as root, which can read any file; run it as an unprivileged user",
        )
    try:
        return _check_file(path, uid)
    except OSError as exc:  # NotADirectoryError, ELOOP, ...: report, never abort doctor
        return BoundaryResult(Status.ERROR, f"{path}: cannot check ({exc.strerror or exc})")


def _check_file(path: Path, uid: int) -> BoundaryResult:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return BoundaryResult(Status.NOT_CONFIGURED, f"{path} does not exist")
    except PermissionError:
        blocker = _blocking_ancestor(path)
        if blocker is None:
            return BoundaryResult(Status.ERROR, f"{path}: cannot find the directory that blocks access")
        directory, dir_info = blocker
        if dir_info.st_uid == uid:
            return BoundaryResult(
                Status.ERROR,
                f"{directory} blocks access to {path} but is owned by uid {uid}, the user running "
                "the research side; it can change the mode and read the file. "
                "Give the directory to the broker adapter's user",
            )
        problem = _chain_problem(directory, uid, include_self=True)
        if problem:
            return BoundaryResult(Status.ERROR, problem)
        return BoundaryResult(
            Status.OK,
            f"{path} cannot be inspected by uid {uid}: {directory} (owned by uid {dir_info.st_uid}) "
            "blocks access; existence not verified from this side",
        )
    problem = _chain_problem(path, uid, include_self=True)
    if problem:
        return BoundaryResult(Status.ERROR, problem)
    if not stat.S_ISREG(info.st_mode):
        return BoundaryResult(Status.ERROR, f"{path} is not a regular file")
    if info.st_uid == uid:
        return BoundaryResult(
            Status.ERROR,
            f"{path} is owned by uid {uid}, the user running the research side; "
            "it can change the mode and read it. Give it to the broker adapter's user",
        )
    try:
        with path.open("rb"):
            pass
    except PermissionError:
        return BoundaryResult(
            Status.OK, f"{path} is owned by uid {info.st_uid} and not readable by uid {uid}"
        )
    return BoundaryResult(
        Status.ERROR,
        f"{path} is readable by uid {uid}, the user running the research side; "
        "restrict it to the broker adapter's user (mode 0600, other owner)",
    )
