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
REQUIRE_CROSS_USER_ENV = "HERMES_REQUIRE_BOUNDARY_TEST"
not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file; run as a normal user")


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


@not_root
def test_cross_user_credentials_file_is_unreadable_by_the_research_user():
    """Run in CI against a file that another OS user owns (mode 0600)."""
    raw = os.environ.get(CROSS_USER_FILE_ENV, "").strip()
    if not raw:
        if os.environ.get(REQUIRE_CROSS_USER_ENV) == "1":
            pytest.fail(f"{REQUIRE_CROSS_USER_ENV}=1 but {CROSS_USER_FILE_ENV} is not set")
        pytest.skip(f"set {CROSS_USER_FILE_ENV} to a file owned by another user (CI does this)")
    path = Path(raw)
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
