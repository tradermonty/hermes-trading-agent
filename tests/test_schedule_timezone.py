"""Schedule zone vs display zone (HERMES-03b).

* `schedule_timezone`: the zone the cron expressions are written in. Hermes
  v0.17.0 evaluates them in HERMES_TIMEZONE, else the profile config.yaml
  top-level `timezone`, else the host zone. The profile pins it.
* `display_timezone`: default report label. HERMES_TRADING_TIMEZONE overrides
  the label and never the firing time.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PRESET_FILE = ROOT / "data" / "schedule-presets.yaml"
SCRIPT = ROOT / "cron-setup" / "create_cron_jobs.py"
LA = "America/Los_Angeles"


def _presets() -> dict:
    return yaml.safe_load(PRESET_FILE.read_text(encoding="utf-8"))


def test_profile_config_pins_the_schedule_zone():
    config = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert config["timezone"] == _presets()["schedule_timezone"]


def test_market_session_kind_per_preset():
    kinds = {slug: p.get("market_session") for slug, p in _presets()["presets"].items()}
    assert kinds == {
        "pre-market-routine": "before_open",
        "after-close-review": "after_close",
        "weekly-portfolio-review": "none",
        "monthly-performance-review": "none",
    }


def _dry(tmp_path: Path, env_extra: dict[str, str], *, profile_tz: str | None, presets: Path | None = None):
    profile = tmp_path / "profiles" / "tra"
    (profile / "cron").mkdir(parents=True, exist_ok=True)
    if profile_tz is not None:
        (profile / "config.yaml").write_text(f"timezone: {profile_tz}\n")
    env = os.environ.copy()
    for name in ("TZ", "HERMES_TIMEZONE", "HERMES_TRADING_TIMEZONE"):
        env.pop(name, None)
    env["HERMES_PROFILE_CMD"] = "true"
    env.update(env_extra)
    cmd = [sys.executable, str(SCRIPT), "--dry-run", "--profile", "tra", "--jobs-file", str(profile / "cron" / "jobs.json")]
    if presets is not None:
        cmd += ["--presets", str(presets)]
    return subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)


def test_profile_timezone_makes_the_host_zone_irrelevant(tmp_path):
    result = _dry(tmp_path, {"TZ": "Asia/Tokyo"}, profile_tz=LA)
    assert result.returncode == 0, result.stderr
    assert "WARNING" not in result.stderr


def test_profile_without_timezone_falls_back_to_host_and_says_how_to_pin(tmp_path):
    result = _dry(tmp_path, {"TZ": "Asia/Tokyo"}, profile_tz=None)
    assert result.returncode == 0, result.stderr
    assert "Asia/Tokyo" in result.stderr
    assert f"config set timezone {LA}" in result.stderr


def test_profile_timezone_that_differs_is_flagged(tmp_path):
    result = _dry(tmp_path, {"TZ": LA}, profile_tz="America/New_York")
    assert result.returncode == 0, result.stderr
    assert "the gateway fires jobs in 'America/New_York' (profile timezone)" in result.stderr
    assert f"config set timezone {LA}" in result.stderr


def test_shell_hermes_timezone_moves_the_stored_next_run_not_the_gateway(tmp_path):
    result = _dry(tmp_path, {"TZ": LA, "HERMES_TIMEZONE": "UTC"}, profile_tz=LA)
    assert result.returncode == 0, result.stderr
    assert "store the next run in 'UTC' (HERMES_TIMEZONE in this environment)" in result.stderr
    assert "gateway fires" not in result.stderr


def test_report_label_override_never_touches_the_schedule_check(tmp_path):
    result = _dry(tmp_path, {"TZ": "Asia/Tokyo", "HERMES_TRADING_TIMEZONE": "Asia/Tokyo"}, profile_tz=LA)
    assert result.returncode == 0, result.stderr
    assert "WARNING" not in result.stderr
    assert "Timezone label for the report: Asia/Tokyo." in result.stdout
    assert "'0 6 * * 1-5'" in result.stdout or "0 6 * * 1-5" in result.stdout


def test_display_zone_labels_reports_without_moving_schedules(tmp_path):
    data = _presets()
    data["display_timezone"] = "Asia/Tokyo"
    path = tmp_path / "presets.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    result = _dry(tmp_path, {"TZ": LA}, profile_tz=LA, presets=path)
    assert result.returncode == 0, result.stderr
    assert "Timezone label for the report: Asia/Tokyo." in result.stdout
    assert "0 6 * * 1-5" in result.stdout
    assert "WARNING" not in result.stderr


def test_legacy_single_timezone_key_is_refused(tmp_path):
    data = _presets()
    data["timezone"] = data.pop("schedule_timezone")
    path = tmp_path / "presets.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    result = _dry(tmp_path, {"TZ": LA}, profile_tz=LA, presets=path)
    assert result.returncode == 1
    assert "schedule_timezone" in result.stderr and "display_timezone" in result.stderr


@pytest.mark.parametrize("value", ["intraday", "after-close"])
def test_unknown_market_session_kind_is_refused(tmp_path, value):
    data = _presets()
    data["presets"]["pre-market-routine"]["market_session"] = value
    path = tmp_path / "presets.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    result = _dry(tmp_path, {"TZ": LA}, profile_tz=LA, presets=path)
    assert result.returncode == 1
    assert "market_session" in result.stderr


# --- review round 1 regressions ---------------------------------------------


def test_profile_env_hermes_timezone_overrides_shell_and_profile(tmp_path):
    profile = tmp_path / "profiles" / "tra"
    (profile / "cron").mkdir(parents=True)
    (profile / ".env").write_text("HERMES_TIMEZONE=Asia/Tokyo\n")
    result = _dry(tmp_path, {"TZ": LA, "HERMES_TIMEZONE": LA}, profile_tz=LA)
    assert result.returncode == 0, result.stderr
    assert "store the next run in 'Asia/Tokyo' (HERMES_TIMEZONE in the profile .env)" in result.stderr
    assert "gateway fires" not in result.stderr


def test_profile_timezone_wins_in_the_gateway_over_a_matching_env(tmp_path):
    """The gateway copies config `timezone` over HERMES_TIMEZONE (gateway/run.py)."""
    profile = tmp_path / "profiles" / "tra"
    (profile / "cron").mkdir(parents=True)
    (profile / ".env").write_text("HERMES_TIMEZONE=America/Los_Angeles\n")
    result = _dry(tmp_path, {"TZ": LA}, profile_tz="Asia/Tokyo")
    assert result.returncode == 0, result.stderr
    assert "the gateway fires jobs in 'Asia/Tokyo'" in result.stderr


def test_unknown_profile_zone_means_host_zone(tmp_path):
    result = _dry(tmp_path, {"TZ": "Asia/Tokyo"}, profile_tz="Mars/Base")
    assert result.returncode == 0, result.stderr
    assert "not a recognised IANA zone" in result.stderr
    assert "Asia/Tokyo" in result.stderr


def test_unknown_profile_zone_on_a_matching_host_is_quiet(tmp_path):
    result = _dry(tmp_path, {"TZ": LA}, profile_tz="Mars/Base")
    assert result.returncode == 0, result.stderr
    assert "WARNING" not in result.stderr


@pytest.mark.parametrize(
    "dotenv",
    ["HERMES_TIMEZONE=America/Los_Angeles # pinned\n", 'export HERMES_TIMEZONE="America/Los_Angeles"\n',
     "HERMES_TIMEZONE=Asia/Tokyo\nHERMES_TIMEZONE=America/Los_Angeles\n"],
)
def test_profile_env_is_read_like_python_dotenv(tmp_path, dotenv):
    profile = tmp_path / "profiles" / "tra"
    (profile / "cron").mkdir(parents=True)
    (profile / ".env").write_text(dotenv)
    result = _dry(tmp_path, {"TZ": "Asia/Tokyo"}, profile_tz=LA)
    assert result.returncode == 0, result.stderr
    assert "WARNING" not in result.stderr


def test_warnings_tell_to_restart_the_gateway(tmp_path):
    result = _dry(tmp_path, {"TZ": "Asia/Tokyo"}, profile_tz=None)
    assert "restart the gateway" in result.stderr


def test_bogus_profile_zone_is_not_described_as_missing(tmp_path):
    result = _dry(tmp_path, {"TZ": "Asia/Tokyo"}, profile_tz="Mars/Base")
    assert "has no top-level timezone" not in result.stderr
