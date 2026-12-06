"""Credential boundary: checked with the real running user and real file permissions.

A separate process is not isolation. These checks open the credentials file
as the user running the research side and look at who owns it. The
cross-user test needs a file owned by another OS user; CI creates one with
sudo and sets HERMES_BOUNDARY_TEST_FILE (see .github/workflows/ci.yml).
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
import yaml

from hermes_trading_runtime.boundary import (
    BROKER_SECRET_ENV_NAMES,
    check_credentials_file,
    exposed_secret_env_names,
    profile_env_secret_names,
    profile_passthrough_secret_names,
)
from hermes_trading_runtime.doctor import Status, render_text, run_doctor

CROSS_USER_FILE_ENV = "HERMES_BOUNDARY_TEST_FILE"
CROSS_USER_READABLE_ENV = "HERMES_BOUNDARY_TEST_READABLE_FILE"
CROSS_USER_TRAVERSABLE_ENV = "HERMES_BOUNDARY_TEST_TRAVERSABLE_FILE"
REQUIRE_CROSS_USER_ENV = "HERMES_REQUIRE_BOUNDARY_TEST"
not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file; run as a normal user")


def _cross_user_path(var: str) -> Path:
    """A path CI prepared under another OS user; skip locally, fail in CI if missing."""
    required = os.environ.get(REQUIRE_CROSS_USER_ENV) == "1"
    if os.geteuid() == 0:
        if required:
            pytest.fail("cross-user boundary tests must run as an unprivileged user, not root")
        pytest.skip("root can read every file")
    raw = os.environ.get(var, "").strip()
    if not raw:
        if required:
            pytest.fail(f"{REQUIRE_CROSS_USER_ENV}=1 but {var} is not set")
        pytest.skip(f"set {var} to a file owned by another user (CI does this)")
    return Path(raw)


def _by_name(report):
    return {c.name: c for c in report.checks}


# --- environment and profile files -------------------------------------------------


def test_secret_names_cover_both_alpaca_conventions():
    for name in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY", "APCA_API_KEY_ID", "APCA_API_SECRET_KEY"):
        assert name in BROKER_SECRET_ENV_NAMES
    # ALPACA_PAPER is a mode flag, not a secret.
    assert "ALPACA_PAPER" not in BROKER_SECRET_ENV_NAMES


def test_exposed_names_ignore_empty_values(env):
    env["ALPACA_API_KEY"] = ""
    env["APCA_API_SECRET_KEY"] = "x"
    assert exposed_secret_env_names(env) == ["APCA_API_SECRET_KEY"]


def test_passthrough_listing_broker_secrets_is_found(tmp_path):
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({"terminal": {"env_passthrough": ["FMP_API_KEY", "ALPACA_API_KEY", "ALPACA_PAPER"]}})
    )
    assert profile_passthrough_secret_names(tmp_path) == ["ALPACA_API_KEY"]


def test_profile_env_with_a_secret_value_is_found_without_returning_the_value(tmp_path):
    (tmp_path / ".env").write_text(
        "# comment\nFMP_API_KEY=abc\nALPACA_API_KEY=AKSECRETVALUE123\nexport APCA_API_SECRET_KEY='s3'\n"
        "ALPACA_SECRET_KEY=\n"
    )
    names = profile_env_secret_names(tmp_path)
    assert names == ["ALPACA_API_KEY", "APCA_API_SECRET_KEY"]
    assert "AKSECRETVALUE123" not in repr(names)


def test_shipped_profile_does_not_pass_broker_secrets_to_the_research_agent():
    root = Path(__file__).resolve().parents[2]
    if not (root / "config.yaml").is_file():
        pytest.skip("not running from a profile checkout")
    assert profile_passthrough_secret_names(root) == []
    env_example = (root / ".env.EXAMPLE").read_text()
    for name in BROKER_SECRET_ENV_NAMES:
        assert f"\n{name}=" not in "\n" + env_example


# --- credentials file, real permissions ---------------------------------------------


def test_unconfigured_credentials_file(tmp_path):
    result = check_credentials_file(None)
    assert result.status is Status.NOT_CONFIGURED


def test_missing_credentials_file(tmp_path):
    result = check_credentials_file(tmp_path / "nope.env")
    assert result.status is Status.NOT_CONFIGURED
    assert "does not exist" in result.detail


@not_root
def test_file_owned_by_the_research_user_is_rejected_even_if_unreadable(tmp_path):
    path = tmp_path / "alpaca.env"
    path.write_text("ALPACA_API_KEY=test-only\n")
    path.chmod(0)
    try:
        # Mode 000 blocks open(), but the owner can chmod it back: not a boundary.
        with pytest.raises(PermissionError):
            path.open()
        result = check_credentials_file(path)
    finally:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    assert result.status is Status.ERROR
    assert "owned by" in result.detail


@not_root
def test_readable_credentials_file_is_rejected(tmp_path):
    path = tmp_path / "alpaca.env"
    path.write_text("ALPACA_API_KEY=AKSECRETVALUE123\n")
    path.chmod(0o600)
    result = check_credentials_file(path)
    assert result.status is Status.ERROR
    assert "AKSECRETVALUE123" not in result.detail


def test_root_is_never_a_valid_research_user(tmp_path, monkeypatch):
    path = tmp_path / "alpaca.env"
    path.write_text("x")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    result = check_credentials_file(path)
    assert result.status is Status.ERROR
    assert "root" in result.detail


def test_cross_user_credentials_file_is_unreadable_by_the_research_user():
    """Run in CI against a file that another OS user owns (mode 0600, dir 0700)."""
    path = _cross_user_path(CROSS_USER_FILE_ENV)
    # The real test: this process, as the research user, cannot read it.
    with pytest.raises(PermissionError):
        path.read_bytes()
    result = check_credentials_file(path)
    assert result.status is Status.OK, result.detail


# --- doctor -------------------------------------------------------------------------


def test_doctor_reports_secrets_in_the_research_environment_by_name_only(env):
    env["ALPACA_API_KEY"] = "AKSECRETVALUE123"
    report = run_doctor(env)
    checks = _by_name(report)
    assert checks["credential_exposure"].status is Status.ERROR
    assert "ALPACA_API_KEY" in checks["credential_exposure"].detail
    blob = json.dumps(report.to_dict()) + render_text(report)
    assert "AKSECRETVALUE123" not in blob
    assert report.exit_code == 1


def test_doctor_flags_a_profile_that_still_passes_secrets_through(env, profile_factory):
    root = profile_factory()
    (root / "config.yaml").write_text(
        yaml.safe_dump({"terminal": {"env_passthrough": ["ALPACA_API_KEY", "ALPACA_SECRET_KEY"]}})
    )
    checks = _by_name(run_doctor(env, profile_root=root))
    assert checks["credential_exposure"].status is Status.ERROR
    assert "env_passthrough" in checks["credential_exposure"].detail


def test_doctor_flags_secret_values_in_the_profile_env(env, profile_factory):
    root = profile_factory()
    (root / ".env").write_text("ALPACA_SECRET_KEY=SECRETSECRETSECRET\n")
    report = run_doctor(env, profile_root=root)
    checks = _by_name(report)
    assert checks["credential_exposure"].status is Status.ERROR
    assert "SECRETSECRETSECRET" not in json.dumps(report.to_dict())


def test_doctor_is_clean_when_no_secrets_reach_the_research_side(env, profile_factory):
    root = profile_factory()
    (root / "config.yaml").write_text(yaml.safe_dump({"terminal": {"env_passthrough": ["FMP_API_KEY"]}}))
    (root / ".env").write_text("FMP_API_KEY=abc\nALPACA_API_KEY=\n")
    checks = _by_name(run_doctor(env, profile_root=root))
    assert checks["credential_exposure"].status is Status.OK
    assert checks["broker_config"].status is Status.OK
    assert "paper/read" in checks["broker_config"].detail
    assert checks["credential_boundary"].status is Status.NOT_CONFIGURED


def test_doctor_reports_invalid_broker_settings_as_an_error(env):
    env["ALPACA_PAPER"] = "yes"
    report = run_doctor(env)
    assert _by_name(report)["broker_config"].status is Status.ERROR
    assert report.exit_code == 1


def test_doctor_warns_about_legacy_alpaca_paper(env):
    env["ALPACA_PAPER"] = "true"
    report = run_doctor(env)
    assert _by_name(report)["broker_config"].status is Status.WARN
    assert report.exit_code == 0


def test_cross_user_but_world_readable_file_is_rejected():
    """CI: owned by another user, but mode 0644 in a 0755 dir. Other owner alone is not enough."""
    path = _cross_user_path(CROSS_USER_READABLE_ENV)
    path.read_bytes()  # really readable by this user
    result = check_credentials_file(path)
    assert result.status is Status.ERROR
    assert "readable" in result.detail


def test_cross_user_file_end_to_end_through_config_and_doctor(env, tmp_path):
    path = _cross_user_path(CROSS_USER_FILE_ENV)
    cfg = tmp_path / "runtime.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {"broker": {"provider": "alpaca", "environment": "paper", "access": "read", "credentials_file": str(path)}}
        )
    )
    env["HERMES_TRADING_CONFIG"] = str(cfg)
    checks = _by_name(run_doctor(env))
    assert checks["credential_boundary"].status is Status.OK, checks["credential_boundary"].detail
    assert checks["broker_config"].status is Status.OK


# --- review fixes -------------------------------------------------------------------


@not_root
def test_research_owned_directory_blocking_access_is_rejected(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "alpaca.env").write_text("ALPACA_API_KEY=test-only\n")
    secrets.chmod(0)
    try:
        result = check_credentials_file(secrets / "alpaca.env")
        missing = check_credentials_file(secrets / "nope.env")
    finally:
        secrets.chmod(0o700)
    assert result.status is Status.ERROR
    assert "owned by uid" in result.detail
    assert missing.status is Status.ERROR


@not_root
def test_non_regular_file_is_rejected(tmp_path):
    result = check_credentials_file(tmp_path)
    assert result.status is Status.ERROR


def test_parent_that_is_a_file_is_reported_not_raised(tmp_path):
    (tmp_path / "plain").write_text("x")
    result = check_credentials_file(tmp_path / "plain" / "alpaca.env")
    assert result.status in (Status.ERROR, Status.NOT_CONFIGURED)


@not_root
def test_writable_or_symlinked_directory_chain_is_rejected(tmp_path, monkeypatch):
    # Pretend another user owns everything, so only writability and links decide.
    real_lstat = os.lstat

    class _Other:
        def __init__(self, info):
            self._info = info

        def __getattr__(self, name):
            return getattr(self._info, name)

        st_uid = 54321

    monkeypatch.setattr(os, "lstat", lambda p: _Other(real_lstat(p)))
    target = tmp_path / "creds"
    target.mkdir()
    (target / "alpaca.env").write_text("x")
    target.chmod(0o777)
    # Only the target directory counts as writable; tmp_path's own parents
    # belong to the test user and would otherwise be reported first.
    real_access = os.access
    monkeypatch.setattr(
        os, "access", lambda p, mode, **kw: Path(p) == target if mode == os.W_OK else real_access(p, mode, **kw)
    )
    result = check_credentials_file(target / "alpaca.env")
    assert result.status is Status.ERROR
    assert "writable" in result.detail
    link = tmp_path / "link"
    link.symlink_to(target)
    target.chmod(0o755)
    result = check_credentials_file(link / "alpaca.env")
    assert result.status is Status.ERROR
    assert "symlink" in result.detail


def test_cross_user_file_in_a_traversable_directory_is_unreadable():
    """CI: dir 0755 and file 0600, both another user's: the open() refusal path."""
    path = _cross_user_path(CROSS_USER_TRAVERSABLE_ENV)
    with pytest.raises(PermissionError):
        path.read_bytes()
    result = check_credentials_file(path)
    assert result.status is Status.OK, result.detail
    assert "not readable by uid" in result.detail


def test_mcp_server_env_with_broker_keys_is_found(tmp_path):
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({"mcp_servers": {"alpaca": {"command": "x", "env": {"APCA_API_KEY_ID": "literal"}}}})
    )
    assert profile_passthrough_secret_names(tmp_path) == ["APCA_API_KEY_ID"]


@pytest.mark.parametrize("text", ["terminal: [\n", "terminal:\n  env_passthrough: ALPACA_API_KEY\n", "- a\n"])
def test_unparseable_profile_config_is_not_reported_clean(env, profile_factory, text):
    root = profile_factory()
    (root / "config.yaml").write_text(text)
    check = _by_name(run_doctor(env, profile_root=root))["credential_exposure"]
    assert check.status is Status.WARN


def test_hermes_global_env_with_broker_keys_is_found(env, home):
    (home / ".hermes").mkdir()
    (home / ".hermes" / ".env").write_text("ALPACA_SECRET_KEY=SECRETSECRETSECRET\n")
    report = run_doctor(env)
    check = _by_name(report)["credential_exposure"]
    assert check.status is Status.ERROR
    assert "SECRETSECRETSECRET" not in json.dumps(report.to_dict())


def test_doctor_applies_the_profile_env_legacy_flag(env, profile_factory):
    root = profile_factory()
    (root / ".env").write_text("ALPACA_PAPER=false\n")
    check = _by_name(run_doctor(env, profile_root=root))["broker_config"]
    assert check.status is Status.WARN
    assert "live/read" in check.detail
