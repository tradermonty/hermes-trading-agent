"""State layout: created on request, never overwritten, never deleted."""
from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from hermes_trading_runtime.state import LAYOUT, init_state, probe_writable


def test_init_creates_private_layout(tmp_path: Path):
    state = tmp_path / "state"
    report = init_state(state)
    for name in LAYOUT:
        assert (state / name).is_dir()
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert (state / "layout.json").is_file()
    assert set(report.created) >= set(LAYOUT)


def test_init_is_idempotent_and_keeps_user_files(tmp_path: Path):
    state = tmp_path / "state"
    init_state(state)
    keep = {
        state / "runs" / "runs.db": b"SQLite format 3\x00user-data",
        state / "jobs" / "registry.json": b'{"jobs": ["user"]}',
        state / "outbox" / "pending.json": b"[1]",
        state / "layout.json": b'{"layout_version": 1, "note": "edited by user"}',
    }
    for path, data in keep.items():
        path.write_bytes(data)

    report = init_state(state)

    for path, data in keep.items():
        assert path.read_bytes() == data, path
    assert report.created == []


def test_init_does_not_loosen_existing_permissions(tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir(mode=0o750)
    os.chmod(state, 0o750)
    init_state(state)
    assert stat.S_IMODE(state.stat().st_mode) == 0o750


def test_init_refuses_a_file_in_place_of_a_directory(tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "runs").write_text("not a dir")
    with pytest.raises(NotADirectoryError):
        init_state(state)
    assert (state / "runs").read_text() == "not a dir"


def test_probe_existing_writable_dir_leaves_no_trace(tmp_path: Path):
    ok, detail = probe_writable(tmp_path)
    assert ok, detail
    assert list(tmp_path.iterdir()) == []


def test_probe_missing_dir_checks_nearest_parent_without_creating(tmp_path: Path):
    target = tmp_path / "a" / "b" / "state"
    ok, detail = probe_writable(target)
    assert ok
    assert "will be created" in detail
    assert not (tmp_path / "a").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_probe_read_only_dir_fails(tmp_path: Path):
    ro = tmp_path / "ro"
    ro.mkdir()
    os.chmod(ro, 0o500)
    try:
        ok, detail = probe_writable(ro)
        assert not ok
        assert "not writable" in detail
    finally:
        os.chmod(ro, 0o700)
