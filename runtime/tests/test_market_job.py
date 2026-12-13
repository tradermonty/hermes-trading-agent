"""`hermes-trading market job`: anchor scheduled briefs to their session (issue #26, step 2)."""
from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from hermes_trading_runtime import cli
from hermes_trading_runtime.broker_config import CONFIG_ENV
from hermes_trading_runtime.schedule_job import JobError, job_anchor, latest_fire

REPO = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).parent / "fixtures" / "us_equity_calendar_2026.yaml"
BROKER = {"provider": "alpaca", "environment": "paper", "access": "read"}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A profile root with the real presets and a config.yaml pinning the schedule zone."""
    profile = tmp_path / "profile"
    (profile / "data").mkdir(parents=True)
    shutil.copy(REPO / "data" / "schedule-presets.yaml", profile / "data" / "schedule-presets.yaml")
    (profile / "config.yaml").write_text("timezone: America/Los_Angeles\n")
    return profile


@pytest.fixture
def calendar_env(env, tmp_path: Path) -> dict:
    env["TZ"] = "Asia/Tokyo"
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"broker": BROKER, "market": {"calendar": {"provider": "fixture",
                                                                              "fixture": str(FIXTURE)}}}))
    env[CONFIG_ENV] = str(path)
    return env


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text)


def test_latest_fire_respects_dst_and_weekdays():
    # 06:00 PT weekdays: 14:00 UTC in winter, 13:00 UTC in summer.
    assert latest_fire("0 6 * * 1-5", "America/Los_Angeles", _at("2026-03-09T13:30:00+00:00")).isoformat() \
        == "2026-03-09T13:00:00+00:00"
    assert latest_fire("0 6 * * 1-5", "America/Los_Angeles", _at("2026-03-06T15:00:00+00:00")).isoformat() \
        == "2026-03-06T14:00:00+00:00"
    # A Saturday run maps back to Friday.
    assert latest_fire("15 13 * * 1-5", "America/Los_Angeles", _at("2026-12-12T17:00:00+00:00")).isoformat() \
        == "2026-12-11T21:15:00+00:00"


def test_late_saturday_run_of_friday_close_covers_friday(calendar_env, root):
    data = job_anchor(calendar_env, "after-close-review", root=root, run_at=_at("2026-12-12T09:00:00-08:00"))
    assert data["status"] == "ok"
    assert data["scheduled_at"] == "2026-12-11T21:15:00+00:00"
    assert data["lateness_minutes"] == 19 * 60 + 45
    assert data["target"]["processing_session"] == "2026-12-11"
    assert data["last_completed_close"] == "2026-12-11T16:00:00-05:00"


def test_on_time_pre_market_after_holiday(calendar_env, root):
    # Friday 2026-11-27 (early close after Thanksgiving): basis is Wednesday 11-25.
    data = job_anchor(calendar_env, "pre-market-routine", root=root, run_at=_at("2026-11-27T06:02:00-08:00"))
    assert data["status"] == "ok"
    assert data["target"]["processing_session"] == "2026-11-27"
    assert data["target"]["posture_basis"] == "2026-11-25"
    assert "early close at 13:00 ET" in data["target"]["note"]


@pytest.mark.parametrize("run", ["2026-12-12T14:00:00-08:00", "2026-12-13T20:00:00-08:00",
                                 "2026-12-14T06:00:00-08:00"])
def test_weekend_and_monday_morning_runs_still_cover_friday(calendar_env, root, run):
    data = job_anchor(calendar_env, "after-close-review", root=root, run_at=_at(run))
    assert data["status"] == "ok" and data["target_session"] == "2026-12-11"


def test_too_late_is_withheld_unless_scheduled_is_given(calendar_env, root):
    presets = yaml.safe_load((root / "data" / "schedule-presets.yaml").read_text())
    presets["presets"]["monthly-close"] = {**presets["presets"]["after-close-review"], "schedule": "15 13 1 * *"}
    (root / "data" / "schedule-presets.yaml").write_text(yaml.safe_dump(presets))
    late = job_anchor(calendar_env, "monthly-close", root=root, run_at=_at("2026-12-07T06:00:00-08:00"))
    assert late["status"] == "withheld" and late["target_session"] is None and "Pass --scheduled" in late["reason"]
    explicit = job_anchor(calendar_env, "monthly-close", root=root, run_at=_at("2026-12-07T06:00:00-08:00"),
                          scheduled=_at("2026-12-01T13:15:00-08:00"))
    assert explicit["status"] == "ok" and explicit["target"]["processing_session"] == "2026-12-01"
    assert explicit["scheduled_at_source"] == "explicit"


@pytest.mark.parametrize(("expr", "at", "expected"), [
    ("*/2 0 1 * 1", "2026-12-07T00:30:00+00:00", "2026-12-07T00:30:00+00:00"),   # "*/2" dom: AND with Monday
    ("5/15 * * * *", "2026-12-07T00:36:00+00:00", "2026-12-07T00:35:00+00:00"),   # 5, 20, 35, 50
])
def test_cron_edge_cases(expr, at, expected):
    assert latest_fire(expr, "UTC", _at(at)).isoformat() == expected


def test_wrong_scheduler_zone_withholds(calendar_env, root):
    (root / "config.yaml").write_text("timezone: Asia/Tokyo\n")
    data = job_anchor(calendar_env, "pre-market-routine", root=root, run_at=_at("2026-12-11T06:00:00-08:00"))
    assert data["status"] == "withheld" and "another zone" in data["reason"]


def test_unverified_zone_is_a_note(calendar_env, root):
    (root / "config.yaml").unlink()
    data = job_anchor(calendar_env, "pre-market-routine", root=root, run_at=_at("2026-12-11T06:00:00-08:00"))
    assert data["status"] == "ok" and data["trust_notes"]


def test_no_calendar_is_degraded(env, root):
    env["TZ"] = "Asia/Tokyo"
    data = job_anchor(env, "pre-market-routine", root=root, run_at=_at("2026-12-11T06:00:00-08:00"))
    assert data["status"] == "degraded" and data["target"]["status"] == "degraded"


def test_bad_inputs(calendar_env, root):
    with pytest.raises(JobError, match="only before_open and after_close"):
        job_anchor(calendar_env, "weekly-portfolio-review", root=root)
    with pytest.raises(JobError, match="unknown preset"):
        job_anchor(calendar_env, "nope", root=root)
    with pytest.raises(JobError, match="after the run time"):
        job_anchor(calendar_env, "pre-market-routine", root=root, run_at=_at("2026-12-11T06:00:00-08:00"),
                   scheduled=_at("2026-12-11T07:00:00-08:00"))
    with pytest.raises(JobError, match="schedule-presets"):
        job_anchor(calendar_env, "pre-market-routine", root=root.parent / "missing")


def test_cli_json_and_text(calendar_env, root, monkeypatch, capsys):
    monkeypatch.setattr("os.environ", calendar_env)
    argv = ["market", "job", "after-close-review", "--profile-root", str(root),
            "--run-at", "2026-12-12T09:00:00-08:00"]
    assert cli.main([*argv, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["target_session"] == "2026-12-11"
    assert cli.main(argv) == 0
    assert "target session:  2026-12-11" in capsys.readouterr().out
    assert cli.main(["market", "job", "pre-market-routine", "--profile-root", str(root), "--run-at", "x"]) == 2
    assert "--run-at" in capsys.readouterr().err
