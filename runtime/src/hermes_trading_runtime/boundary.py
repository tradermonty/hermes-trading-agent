"""Credential boundary between the research agent and the broker adapter.

Every Alpaca key pair can place orders, so the research side (the Hermes
agent, its shell and its profile files) must not be able to read one. The
boundary is an operating-system one: the credentials file belongs to a
different user and is not readable by the user running the research side.

These checks look at real state only: the running user's effective uid, the
file's owner, and whether ``open()`` succeeds. They report variable *names*
and never return or print a value. A separate process is not treated as
isolation.
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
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


def exposed_secret_env_names(env: Mapping[str, str]) -> list[str]:
    """Broker secret variables set to a non-empty value in *env*."""
    return [name for name in BROKER_SECRET_ENV_NAMES if env.get(name)]


def profile_passthrough_secret_names(profile_root: Path) -> list[str]:
    """Broker secret names listed in the profile's ``terminal.env_passthrough``."""
    config = profile_root / "config.yaml"
    if not config.is_file():
        return []
    try:
        data = yaml.safe_load(config.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return []
    terminal = data.get("terminal") if isinstance(data, Mapping) else None
    passthrough = terminal.get("env_passthrough") if isinstance(terminal, Mapping) else None
    if not isinstance(passthrough, list):
        return []
    listed = {str(item).strip() for item in passthrough}
    return [name for name in BROKER_SECRET_ENV_NAMES if name in listed]


def profile_env_secret_names(profile_root: Path) -> list[str]:
    """Broker secret names assigned a non-empty value in the profile ``.env``.

    The value is only tested for emptiness; it is not kept or returned.
    """
    path = profile_root / ".env"
    if not path.is_file():
        return []
    found: set[str] = set()
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return []
    for line in lines:
        if line.lstrip().startswith("#"):
            continue
        match = _ENV_LINE.match(line)
        if not match or match.group(1) not in BROKER_SECRET_ENV_NAMES:
            continue
        if match.group(2).strip("'\""):
            found.add(match.group(1))
    return [name for name in BROKER_SECRET_ENV_NAMES if name in found]


def check_credentials_file(path: Path | None) -> BoundaryResult:
    """Can the user running this process read *path*, or take control of it?

    OK only when this user is not root, does not own the file, and the open
    attempt is refused by the operating system.
    """
    if path is None:
        return BoundaryResult(
            Status.NOT_CONFIGURED,
            "broker.credentials_file is not set; no broker credentials are configured "
            "(the broker adapter arrives in HERMES-04a)",
        )
    uid = os.geteuid()
    if uid == 0:
        return BoundaryResult(
            Status.ERROR,
            "the research side runs as root, which can read any file; run it as an unprivileged user",
        )
    try:
        info = path.stat()
    except FileNotFoundError:
        return BoundaryResult(Status.NOT_CONFIGURED, f"{path} does not exist")
    except PermissionError:
        info = None  # cannot even look at it: a parent directory blocks this user
    if info is not None and info.st_uid == uid:
        return BoundaryResult(
            Status.ERROR,
            f"{path} is owned by uid {uid}, the user running the research side; "
            "it can change the mode and read it. Give it to the broker adapter's user",
        )
    try:
        with path.open("rb"):
            pass
    except PermissionError:
        owner = f"uid {info.st_uid}" if info is not None else "another user (parent not traversable)"
        return BoundaryResult(
            Status.OK, f"{path} is owned by {owner} and not readable by uid {uid}"
        )
    except OSError as exc:
        return BoundaryResult(Status.ERROR, f"{path}: cannot check ({exc.strerror})")
    return BoundaryResult(
        Status.ERROR,
        f"{path} is readable by uid {uid}, the user running the research side; "
        "restrict it to the broker adapter's user (mode 0600, other owner)",
    )
