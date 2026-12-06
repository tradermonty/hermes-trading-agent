"""Read-only inspection of the claude-trading-skills (CTS) checkout and the profile lock."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

import yaml

LOCK_RELPATH = Path("data") / "compatibility-lock.yaml"


class CtsError(Exception):
    pass


@dataclass(frozen=True)
class CtsCheckout:
    path: Path
    skill_ids: frozenset[str]
    revision: str | None


@dataclass(frozen=True)
class ProfileLock:
    path: Path
    cts_revision: str | None
    runtime_version: str | None
    runtime_requires_python: str | None


def git_revision(path: Path) -> str | None:
    """HEAD of *path* if it is the top of a git checkout; None otherwise."""
    try:
        top = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    lines = top.stdout.split()
    if top.returncode != 0 or len(lines) != 2:
        return None
    if Path(lines[0]).resolve() != path.resolve():
        return None
    return lines[1]


def load_checkout(path: Path) -> CtsCheckout:
    index = path / "skills-index.yaml"
    if not index.is_file():
        raise CtsError(f"{path} has no skills-index.yaml")
    try:
        data = yaml.safe_load(index.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise CtsError(f"{index}: invalid YAML ({exc.__class__.__name__})") from exc
    skills = data.get("skills")
    if not isinstance(skills, list):
        raise CtsError(f"{index}: `skills` is not a list")
    ids = frozenset(s["id"] for s in skills if isinstance(s, dict) and isinstance(s.get("id"), str))
    return CtsCheckout(path=path, skill_ids=ids, revision=git_revision(path))


def load_profile_lock(profile_root: Path) -> ProfileLock:
    path = profile_root / LOCK_RELPATH
    if not path.is_file():
        raise CtsError(f"{path} not found")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise CtsError(f"{path}: invalid YAML ({exc.__class__.__name__})") from exc
    cts = data.get("claude_trading_skills") or {}
    runtime = data.get("runtime") or {}
    return ProfileLock(
        path=path,
        cts_revision=(cts.get("revision") or None),
        runtime_version=(str(runtime["version"]) if runtime.get("version") else None),
        runtime_requires_python=runtime.get("requires_python"),
    )
