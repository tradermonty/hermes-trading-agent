"""FIX-R4: the default jobs.json path when --jobs-file is not given.

Inside a Hermes profile (for example a terminal opened by the agent),
HERMES_HOME is the selected profile directory, not the Hermes root. The sync
must find `<root>/profiles/<profile>/cron/jobs.json` in both cases, the way
Hermes itself resolves `hermes -p <profile>` (hermes_constants.py
`get_default_hermes_root()`, hermes_cli/profiles.py `get_profile_dir()`).

These tests do not pass --jobs-file, so they exercise the default path that
tests/test_cron_sync.py bypasses. They drive the real script against the fake
Hermes CLI in a temporary HOME; no real profile, scheduler or model is used.
"""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "cron-setup" / "create_cron_jobs.py"
FAKE = ROOT / "tests" / "fixtures" / "fake_hermes_cron.py"
PROFILE = "tra-test"


def load_module():
    spec = importlib.util.spec_from_file_location("cron_sync_default_path", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _layout(tmp_path: Path, root: Path) -> dict:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    profile_dir = root / "profiles" / PROFILE
    profile_dir.mkdir(parents=True)
    alias = tmp_path / "bin" / PROFILE
    alias.parent.mkdir()
    alias.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
    alias.chmod(alias.stat().st_mode | stat.S_IXUSR)
    jobs = profile_dir / "cron" / "jobs.json"
    e = os.environ.copy()
    for key in ("HERMES_HOME", "HERMES_TRADING_TIMEZONE", "HERMES_CRON_DELIVER",
                "FAKE_HERMES_FAIL_ON", "FAKE_HERMES_VERSION"):
        e.pop(key, None)
    e.update({
        "HOME": str(home),
        "TZ": "America/Los_Angeles",
        "HERMES_PROFILE_CMD": str(alias),
        # The fake CLI stands for `hermes -p tra-test`: it always uses the
        # profile's own jobs.json, whatever HERMES_HOME the caller has.
        "FAKE_HERMES_JOBS": str(jobs),
    })
    return {"env": e, "jobs": jobs, "root": root, "profile_dir": profile_dir, "home": home}


def _hermes_home(case: str, ctx: dict) -> str | None:
    return {
        "unset": None,
        "root": str(ctx["root"]),
        "selected-profile": str(ctx["profile_dir"]),
        "other-profile": str(ctx["root"] / "profiles" / "other"),
    }[case]


def _run_default(ctx: dict, hermes_home: str | None):
    e = dict(ctx["env"])
    if hermes_home is not None:
        e["HERMES_HOME"] = hermes_home
    cmd = [sys.executable, str(SCRIPT), "--profile", PROFILE]  # no --jobs-file
    return subprocess.run(cmd, env=e, capture_output=True, text=True, check=False)


STANDARD = ["unset", "root", "selected-profile", "other-profile"]
CUSTOM = ["root", "selected-profile", "other-profile"]


@pytest.mark.parametrize("case", STANDARD)
def test_standard_layout_apply_without_jobs_file_uses_the_profile_jobs_file(tmp_path, case):
    """~/.hermes layout: HERMES_HOME unset, the root, or a profile directory."""
    ctx = _layout(tmp_path, tmp_path / "home" / ".hermes")
    if case == "other-profile":
        (ctx["root"] / "profiles" / "other").mkdir()
    result = _run_default(ctx, _hermes_home(case, ctx))
    assert result.returncode == 0, result.stderr
    assert f"JOBS_FILE: {ctx['jobs']}" in result.stdout
    assert len(json.loads(ctx["jobs"].read_text())["jobs"]) == 4
    assert not (ctx["profile_dir"] / "profiles").exists()


@pytest.mark.parametrize("case", CUSTOM)
def test_custom_root_apply_without_jobs_file_uses_the_profile_jobs_file(tmp_path, case):
    """Docker/custom layout: HERMES_HOME outside ~/.hermes, e.g. /opt/data."""
    ctx = _layout(tmp_path, tmp_path / "opt" / "data")
    if case == "other-profile":
        (ctx["root"] / "profiles" / "other").mkdir()
    result = _run_default(ctx, _hermes_home(case, ctx))
    assert result.returncode == 0, result.stderr
    assert f"JOBS_FILE: {ctx['jobs']}" in result.stdout
    assert len(json.loads(ctx["jobs"].read_text())["jobs"]) == 4


def test_missing_profile_directory_stops_with_a_clear_error(tmp_path):
    """A HERMES_HOME that resolves to a root without this profile changes nothing."""
    ctx = _layout(tmp_path, tmp_path / "home" / ".hermes")
    stray = tmp_path / "elsewhere"
    stray.mkdir()
    result = _run_default(ctx, str(stray))
    assert result.returncode == 4
    assert "does not exist" in result.stderr
    assert "Nothing was changed" in result.stderr
    assert not ctx["jobs"].exists()


@pytest.mark.parametrize(("hermes_home", "expected"), [
    (None, "{home}/.hermes/profiles/p1/cron/jobs.json"),
    ("{home}/.hermes", "{home}/.hermes/profiles/p1/cron/jobs.json"),
    ("{home}/.hermes/profiles/p1", "{home}/.hermes/profiles/p1/cron/jobs.json"),
    ("{home}/.hermes/profiles/p2", "{home}/.hermes/profiles/p1/cron/jobs.json"),
    ("{tmp}/opt/data", "{tmp}/opt/data/profiles/p1/cron/jobs.json"),
    ("{tmp}/opt/data/profiles/p1", "{tmp}/opt/data/profiles/p1/cron/jobs.json"),
    ("{tmp}/opt/data/profiles/p2", "{tmp}/opt/data/profiles/p1/cron/jobs.json"),
])
def test_default_jobs_file_follows_hermes_root_rules(tmp_path, monkeypatch, hermes_home, expected):
    mod = load_module()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    fmt = {"home": home, "tmp": tmp_path}
    if hermes_home is None:
        monkeypatch.delenv("HERMES_HOME", raising=False)
    else:
        monkeypatch.setenv("HERMES_HOME", hermes_home.format(**fmt))
    assert mod.default_jobs_file("p1") == Path(expected.format(**fmt))


@pytest.mark.parametrize("hermes_home", [None, "{home}/.hermes/profiles/p2", "{tmp}/opt/data"])
def test_default_profile_is_the_hermes_root(tmp_path, monkeypatch, hermes_home):
    """`hermes -p default` uses the root itself, not <root>/profiles/default."""
    mod = load_module()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    fmt = {"home": home, "tmp": tmp_path}
    if hermes_home is None:
        monkeypatch.delenv("HERMES_HOME", raising=False)
        root = home / ".hermes"
    else:
        monkeypatch.setenv("HERMES_HOME", hermes_home.format(**fmt))
        root = home / ".hermes" if "/.hermes" in hermes_home else tmp_path / "opt" / "data"
    assert mod.default_jobs_file("default") == root / "cron" / "jobs.json"


@pytest.mark.parametrize(("profile", "expected"), [
    ("Default", "{root}/cron/jobs.json"),
    ("DEFAULT", "{root}/cron/jobs.json"),
    ("TRA-Test", "{root}/profiles/tra-test/cron/jobs.json"),
])
def test_profile_name_is_normalised_like_hermes(tmp_path, monkeypatch, profile, expected):
    """Hermes normalize_profile_name(): `default` in any case, other names lower-cased."""
    mod = load_module()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HERMES_HOME", raising=False)
    root = tmp_path / "home" / ".hermes"
    assert mod.default_jobs_file(profile) == Path(expected.format(root=root))
