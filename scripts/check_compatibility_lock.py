#!/usr/bin/env python3
"""Check that an upstream checkout matches data/compatibility-lock.yaml.

Usage:
    python scripts/check_compatibility_lock.py --source "$CLAUDE_TRADING_SKILLS_REPO"
    python scripts/check_compatibility_lock.py --print-revision

Exit codes: 0 match, 1 mismatch, 2 usage or environment error.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
DEFAULT_LOCK = REPO / "data" / "compatibility-lock.yaml"


def locked_revision(lock_path: Path) -> str:
    data = yaml.safe_load(lock_path.read_text(encoding="utf-8")) or {}
    revision = ((data.get("claude_trading_skills") or {}).get("revision") or "").strip()
    if len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision):
        raise ValueError(f"{lock_path}: claude_trading_skills.revision must be a full 40-char SHA")
    return revision


CHECKED_PATHS = ("skills-index.yaml", "skills", "workflows")


def _git(source: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(source), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def checkout_revision(source: Path) -> str:
    """HEAD of `source`, which must be the top of its own git checkout."""
    top = _git(source, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != source.resolve():
        raise RuntimeError(f"{source}: not the top of a git checkout")
    head = _git(source, "rev-parse", "HEAD")
    if head.returncode != 0:
        raise RuntimeError(f"{source}: cannot read HEAD ({head.stderr.strip()})")
    return head.stdout.strip()


def local_changes(source: Path) -> list[str]:
    """Uncommitted or untracked changes under the paths the checks read."""
    status = _git(source, "status", "--porcelain", "--", *CHECKED_PATHS)
    if status.returncode != 0:
        raise RuntimeError(f"{source}: git status failed ({status.stderr.strip()})")
    return [line for line in status.stdout.splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, help="claude-trading-skills checkout to verify")
    parser.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    parser.add_argument(
        "--print-revision",
        action="store_true",
        help="print the locked revision and exit (used by CI to pick the checkout ref)",
    )
    args = parser.parse_args(argv)

    try:
        expected = locked_revision(args.lock)
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if args.print_revision:
        print(expected)
        return 0

    if args.source is None:
        print("ERROR: --source is required unless --print-revision is given", file=sys.stderr)
        return 2
    source = args.source.expanduser().resolve()
    try:
        actual = checkout_revision(source)
        changes = local_changes(source)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if actual != expected:
        print(
            f"MISMATCH: upstream checkout is at {actual}, "
            f"compatibility lock expects {expected}",
            file=sys.stderr,
        )
        return 1
    if changes:
        print(
            f"MISMATCH: upstream checkout is at the locked revision {expected} "
            f"but has local changes under {', '.join(CHECKED_PATHS)}:",
            file=sys.stderr,
        )
        for line in changes:
            print(f"  {line}", file=sys.stderr)
        return 1
    print(f"OK: upstream checkout matches compatibility lock ({expected})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
