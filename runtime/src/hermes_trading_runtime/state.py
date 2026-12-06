"""Profile-external state layout.

The runtime only ever creates directories and a layout marker here. It never
deletes or rewrites existing files, so reinstalling, upgrading or rolling
back the package or the Hermes profile leaves state untouched.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

LAYOUT_VERSION = 1
LAYOUT = (
    "runs",      # run / ticket / broker ID store and its originals (HERMES-05a)
    "raw",       # raw broker / data captures (HERMES-04a)
    "jobs",      # managed cron job registry (HERMES-03a)
    "outbox",    # pending deliveries
    "examples",  # synthetic example output
    "reviews",   # manual decision records, reviews, rule candidates (HERMES-06a)
)
MARKER = "layout.json"


@dataclass
class InitReport:
    state_dir: Path
    created: list[str] = field(default_factory=list)
    existing: list[str] = field(default_factory=list)


def _mkdir(path: Path, report: InitReport, label: str) -> None:
    if path.exists():
        if not path.is_dir():
            raise NotADirectoryError(f"{path} exists and is not a directory")
        report.existing.append(label)
        return
    path.mkdir(mode=0o700)
    os.chmod(path, 0o700)  # mkdir mode is masked by umask
    report.created.append(label)


def init_state(state_dir: Path) -> InitReport:
    report = InitReport(state_dir=state_dir)
    if not state_dir.exists():
        state_dir.parent.mkdir(parents=True, exist_ok=True)
    _mkdir(state_dir, report, ".")
    for name in LAYOUT:
        _mkdir(state_dir / name, report, name)
    marker = state_dir / MARKER
    try:
        with marker.open("x", encoding="utf-8") as fh:
            json.dump({"layout_version": LAYOUT_VERSION}, fh)
            fh.write("\n")
        report.created.append(MARKER)
    except FileExistsError:
        report.existing.append(MARKER)
    if "." in report.created:
        report.created.remove(".")
    return report


def probe_writable(path: Path) -> tuple[bool, str]:
    """Check write access without leaving anything behind or creating *path*."""
    target = path
    while not target.exists():
        if target.parent == target:
            return False, f"no existing parent for {path}"
        target = target.parent
    if not target.is_dir():
        return False, f"{target} is not a directory"
    try:
        fd, probe = tempfile.mkstemp(prefix=".hermes-doctor-", dir=target)
    except OSError as exc:
        return False, f"{target} is not writable ({exc.strerror})"
    os.close(fd)
    os.unlink(probe)
    if target == path:
        return True, f"{path} is writable"
    return True, f"{path} will be created (parent {target} is writable)"
