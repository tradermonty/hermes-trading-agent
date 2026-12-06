"""HERMES-01: scripts/check_compatibility_lock.py against temp git repos."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "check_compatibility_lock.py"
GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=GIT_ENV
    ).stdout.strip()


def _upstream(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "cts"
    (repo / "skills" / "a").mkdir(parents=True)
    (repo / "workflows").mkdir()
    (repo / "skills-index.yaml").write_text("skills: []\n")
    (repo / "skills" / "a" / "SKILL.md").write_text("a\n")
    (repo / "workflows" / "w.yaml").write_text("id: w\n")
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=GIT_ENV)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo, _git(repo, "rev-parse", "HEAD")


def _lock(tmp_path: Path, revision: str) -> Path:
    lock = tmp_path / "lock.yaml"
    lock.write_text(
        yaml.safe_dump({"schema_version": 1, "claude_trading_skills": {"revision": revision}})
    )
    return lock


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=GIT_ENV
    )


def test_repo_lock_is_a_full_sha():
    result = _run("--print-revision")
    assert result.returncode == 0, result.stderr
    assert len(result.stdout.strip()) == 40


def test_match(tmp_path: Path):
    repo, head = _upstream(tmp_path)
    result = _run("--source", str(repo), "--lock", str(_lock(tmp_path, head)))
    assert result.returncode == 0, result.stderr
    assert "OK" in result.stdout


def test_mismatch(tmp_path: Path):
    repo, _ = _upstream(tmp_path)
    result = _run("--source", str(repo), "--lock", str(_lock(tmp_path, "0" * 40)))
    assert result.returncode == 1
    assert "MISMATCH" in result.stderr


def test_local_changes_at_locked_revision_fail(tmp_path: Path):
    repo, head = _upstream(tmp_path)
    (repo / "workflows" / "w.yaml").write_text("id: w\nedited: true\n")
    result = _run("--source", str(repo), "--lock", str(_lock(tmp_path, head)))
    assert result.returncode == 1
    assert "local changes" in result.stderr


def test_untracked_file_at_locked_revision_fails(tmp_path: Path):
    repo, head = _upstream(tmp_path)
    (repo / "workflows" / "extra.yaml").write_text("id: extra\n")
    result = _run("--source", str(repo), "--lock", str(_lock(tmp_path, head)))
    assert result.returncode == 1


def test_subdirectory_is_not_a_checkout(tmp_path: Path):
    repo, head = _upstream(tmp_path)
    result = _run("--source", str(repo / "skills"), "--lock", str(_lock(tmp_path, head)))
    assert result.returncode == 2
    assert "not the top of a git checkout" in result.stderr


def test_short_or_non_hex_lock_is_rejected(tmp_path: Path):
    for bad in ("2c9bb61c", "z" * 40):
        result = _run("--print-revision", "--lock", str(_lock(tmp_path, bad)))
        assert result.returncode == 2, bad
