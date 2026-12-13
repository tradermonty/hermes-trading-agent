"""`hermes-trading status today` (issue #27): fixed clock, synthetic Hermes cron records."""
from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from hermes_trading_runtime import cli
from hermes_trading_runtime.broker_config import CONFIG_ENV
from hermes_trading_runtime.status_today import status_today

REPO = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).parent / "fixtures" / "us_equity_calendar_2026.yaml"
PM, AC = "pre-market-routine", "after-close-review"


def _prompt(slug: str) -> str:
    return (f"Body.\nhermes-trading-agent managed job: package=hermes-trading-agent profile=tra preset={slug} "
            f"preset_version=1 cts_revision=abc1234 prompt_sha256={hashlib.sha256(b'x').hexdigest()}")


@pytest.fixture
def root(tmp_path: Path, env) -> Path:
    profile = tmp_path / "profile"
    (profile / "data").mkdir(parents=True)
    shutil.copy(REPO / "data" / "schedule-presets.yaml", profile / "data" / "schedule-presets.yaml")
    (profile / "config.yaml").write_text("timezone: America/Los_Angeles\n")
    env["TZ"] = "Asia/Tokyo"
    cfg = tmp_path / "rt.yaml"
    cfg.write_text(yaml.safe_dump({"broker": {"provider": "alpaca", "environment": "paper", "access": "read"},
                                   "market": {"calendar": {"provider": "fixture", "fixture": str(FIXTURE)}}}))
    env[CONFIG_ENV] = str(cfg)
    return profile


def _jobs(root: Path, *jobs: dict) -> None:
    path = root / "cron" / "jobs.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"jobs": list(jobs), "updated_at": None}))


def _job(slug: str, job_id: str, **fields) -> dict:
    return {"id": job_id, "name": slug, "prompt": _prompt(slug), "enabled": True, "state": "scheduled",
            "created_at": "2026-12-01T10:00:00-08:00", **fields}


def _output(root: Path, job_id: str, stamp: str) -> None:
    d = root / "cron" / "output" / job_id
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{stamp}.md").write_text("synthetic output")


def _run(env, root, at: str) -> dict:
    data = status_today(env, root=root, at=datetime.fromisoformat(at))
    return {r["preset"]: r for r in data["jobs"]} | {"_": data}


def test_success_and_not_yet_due(env, root):
    _jobs(root, _job(PM, "pm0001", last_run_at="2026-12-11T06:03:10-08:00", last_status="ok"),
          _job(AC, "ac0001", last_run_at="2026-12-10T13:17:00-08:00", last_status="ok"))
    _output(root, "pm0001", "2026-12-11_06-01-02")
    r = _run(env, root, "2026-12-11T09:00:00-08:00")
    assert r[PM]["state"] == "success" and r[PM]["run_ids_today"] == ["2026-12-11_06-01-02"]
    assert r[AC]["state"] == "not_yet_due"
    assert r["_"]["usable"] is True and r["_"]["overall"] == "not_yet_due"


def test_failure_then_recovery(env, root):
    _jobs(root, _job(PM, "pm0001", last_run_at="2026-12-10T06:02:00-08:00", last_status="error"),
          _job(AC, "ac0001", last_run_at="2026-12-11T13:16:00-08:00", last_status="ok"))
    r = _run(env, root, "2026-12-11T14:00:00-08:00")
    # Yesterday's failed morning run and no run today: missed, with the failure noted.
    assert r[PM]["state"] == "missed" and "previous run failed" in r[PM]["reason"]
    _jobs(root, _job(PM, "pm0001", last_run_at="2026-12-11T06:02:00-08:00", last_status="ok"),
          _job(AC, "ac0001", last_run_at="2026-12-11T13:16:00-08:00", last_status="ok"))
    r = _run(env, root, "2026-12-11T14:00:00-08:00")
    assert r[PM]["state"] == "success" and r[AC]["state"] == "success" and r["_"]["overall"] == "success"


def test_success_then_failure_is_failure(env, root):
    # Two runs today (a manual rerun failed after the scheduled success): the latest decides.
    _jobs(root, _job(PM, "pm0001", last_run_at="2026-12-11T08:30:00-08:00", last_status="error",
                     last_error="Traceback ... key=SECRET123"),
          _job(AC, "ac0001", last_run_at="2026-12-11T13:16:00-08:00", last_status="ok"))
    _output(root, "pm0001", "2026-12-11_06-01-02")
    _output(root, "pm0001", "2026-12-11_08-29-40")
    r = _run(env, root, "2026-12-11T14:00:00-08:00")
    assert r[PM]["state"] == "failure" and r[PM]["last_success_at"] is None
    assert r[PM]["run_ids_today"] == ["2026-12-11_06-01-02", "2026-12-11_08-29-40"]
    assert "2026-12-11_08-29-40.md" in r[PM]["next_command"]
    assert r["_"]["overall"] == "failure" and r["_"]["usable"] is False
    assert "SECRET123" not in json.dumps(r["_"])


def test_started_run_is_running_until_stale(env, root):
    # Built-in ticker: next_run_at moved to tomorrow before the run, no result yet.
    _jobs(root, _job(PM, "pm0001", last_run_at="2026-12-10T06:02:00-08:00", last_status="ok",
                     next_run_at="2026-12-14T06:00:00-08:00"),
          _job(AC, "ac0001", last_run_at="2026-12-10T13:16:00-08:00", last_status="ok",
               next_run_at="2026-12-11T13:15:00-08:00"))
    r = _run(env, root, "2026-12-11T07:10:00-08:00")
    assert r[PM]["state"] == "running" and r["_"]["usable"] is False
    r = _run(env, root, "2026-12-11T09:30:00-08:00")
    assert r[PM]["state"] == "unobservable" and "may have died" in r[PM]["reason"]
    # Not started: within the grace period it is not yet due, then missed.
    assert _run(env, root, "2026-12-11T13:30:00-08:00")[AC]["state"] == "not_yet_due"
    r = _run(env, root, "2026-12-11T14:10:00-08:00")
    assert r[AC]["state"] == "missed" and "13:15 PST" in r[AC]["reason"]


def test_external_claim_and_stale_claim(env, root):
    _jobs(root, _job(PM, "pm0001", last_run_at="2026-12-10T06:02:00-08:00", last_status="ok",
                     fire_claim={"at": "2026-12-11T06:00:05-08:00", "by": "machine-x"}),
          _job(AC, "ac0001"))
    assert _run(env, root, "2026-12-11T06:30:00-08:00")[PM]["state"] == "running"
    r = _run(env, root, "2026-12-11T12:00:00-08:00")
    assert r[PM]["state"] == "unobservable" and "machine-x" not in json.dumps(r["_"])


@pytest.mark.parametrize("fields", [{"last_run_at": "garbage", "last_status": "ok"}, {"created_at": 5},
                                    {"next_run_at": "tomorrow"}, {"fire_claim": "x"},
                                    {"fire_claim": {"at": "soon"}}])
def test_unreadable_record_fields_are_unobservable_not_missed(env, root, fields):
    _jobs(root, _job(PM, "pm0001", **fields), _job(AC, "ac0001"))
    r = _run(env, root, "2026-12-11T14:00:00-08:00")
    assert r[PM]["state"] == "unobservable" and "unreadable" in r[PM]["reason"]


def test_run_later_than_the_check_time_is_unobservable(env, root):
    _jobs(root, _job(PM, "pm0001", last_run_at="2026-12-11T10:00:00-08:00", last_status="ok"), _job(AC, "ac0001"))
    assert _run(env, root, "2026-12-11T09:00:00-08:00")[PM]["state"] == "unobservable"


def test_paused_after_a_failure_is_not_usable_and_says_so(env, root):
    _jobs(root, _job(PM, "pm0001", last_run_at="2026-12-11T06:02:00-08:00", last_status="error",
                     enabled=False, state="paused"),
          _job(AC, "ac0001", last_run_at="2026-12-11T13:16:00-08:00", last_status="ok"))
    r = _run(env, root, "2026-12-11T14:00:00-08:00")
    assert r[PM]["state"] == "not_applicable" and "previous run failed" in r[PM]["reason"]
    assert r["_"]["usable"] is False


def test_hermes_schedule_error_is_failure(env, root):
    _jobs(root, _job(PM, "pm0001", state="error", last_error="croniter missing"), _job(AC, "ac0001"))
    r = _run(env, root, "2026-12-11T14:00:00-08:00")
    assert r[PM]["state"] == "failure" and "croniter" not in json.dumps(r["_"])


def test_heartbeat_hint_for_missed_runs(tmp_path):
    from datetime import timedelta, timezone

    from hermes_trading_runtime import status_today as st

    now = datetime(2026, 12, 11, 22, 10, tzinfo=timezone.utc)
    (tmp_path / "ticker_heartbeat").write_text(str(now.timestamp() - 3600))
    assert st._heartbeat_age(tmp_path, now) == timedelta(hours=1)
    row = {"preset": PM, "run_ids_today": []}
    st._judge(row, {"id": "ac0001", "created_at": "2026-12-01T00:00:00+00:00"},
              [datetime(2026, 12, 11, 21, 15, tzinfo=timezone.utc)], now, st.ZoneInfo("America/Los_Angeles"),
              tmp_path / "output", timedelta(hours=1))
    assert row["state"] == "missed" and "gateway running" in row["reason"]


def test_bad_presets_file_is_a_usage_error(env, root):
    from hermes_trading_runtime.schedule_job import JobError

    (root / "data" / "schedule-presets.yaml").write_text("presets: {}\n")
    with pytest.raises(JobError, match="schedule_timezone"):
        _run(env, root, "2026-12-11T14:00:00-08:00")


def test_empty_store_is_unobservable_not_missed(env, root):
    r = _run(env, root, "2026-12-11T14:00:00-08:00")
    assert r[PM]["state"] == r[AC]["state"] == "unobservable"
    assert r["_"]["jobs_file"]["readable"] is False and "doctor" in r[PM]["next_command"]
    _jobs(root)
    r = _run(env, root, "2026-12-11T14:00:00-08:00")
    assert r[PM]["state"] == "unobservable" and "tracking is unavailable" in r[PM]["reason"]
    (root / "cron" / "jobs.json").write_text("{broken")
    assert _run(env, root, "2026-12-11T14:00:00-08:00")[PM]["state"] == "unobservable"


def test_disabled_and_newly_registered_jobs(env, root):
    _jobs(root, _job(PM, "pm0001", enabled=False, state="paused"),
          _job(AC, "ac0001", created_at="2026-12-11T13:40:00-08:00"))
    r = _run(env, root, "2026-12-11T14:30:00-08:00")
    assert r[PM]["state"] == "not_applicable" and "paused" in r[PM]["reason"]
    assert r[AC]["state"] == "not_applicable" and "registered after" in r[AC]["reason"]


def test_weekend_is_not_applicable(env, root):
    _jobs(root, _job(PM, "pm0001"), _job(AC, "ac0001"))
    r = _run(env, root, "2026-12-12T14:00:00-08:00")
    assert r[PM]["state"] == r[AC]["state"] == "not_applicable"
    assert r["_"]["overall"] == "not_applicable"


def test_holiday_runs_are_judged_and_say_there_is_no_session(env, root):
    # Christmas 2026 is a Friday: the weekday jobs still fire; the session note says there is nothing to review.
    _jobs(root, _job(PM, "pm0001", last_run_at="2026-12-25T06:02:00-08:00", last_status="ok"),
          _job(AC, "ac0001", last_run_at="2026-12-25T13:16:00-08:00", last_status="ok"))
    r = _run(env, root, "2026-12-25T14:00:00-08:00")
    assert r[PM]["state"] == r[AC]["state"] == "success"
    assert r[AC]["session"]["processing_session"] is None and "no session" in r[AC]["session"]["note"]
    assert r[PM]["session"]["processing_session"] == "2026-12-28"


def test_nothing_is_written(env, root):
    _jobs(root, _job(PM, "pm0001"), _job(AC, "ac0001"))
    before = sorted((p, p.stat().st_mtime_ns) for p in root.rglob("*"))
    _run(env, root, "2026-12-11T14:00:00-08:00")
    assert sorted((p, p.stat().st_mtime_ns) for p in root.rglob("*")) == before


def test_cli(env, root, monkeypatch, capsys):
    monkeypatch.setattr("os.environ", env)
    _jobs(root, _job(PM, "pm0001", last_run_at="2026-12-11T06:03:10-08:00", last_status="ok"),
          _job(AC, "ac0001"))
    argv = ["status", "today", "--profile-root", str(root), "--at", "2026-12-11T09:00:00-08:00", "--alias", "tra"]
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "Pre-market routine: success" in out and "Usable: yes" in out
    assert cli.main([*argv, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["overall"] == "not_yet_due"


def test_runs_after_the_check_time_are_not_listed(env, root):
    _jobs(root, _job(PM, "pm0001", last_run_at="2026-12-11T06:03:10-08:00", last_status="error"),
          _job(AC, "ac0001", last_run_at="2026-12-10T13:17:00-08:00", last_status="ok"))
    _output(root, "pm0001", "2026-12-11_06-01-02")
    _output(root, "pm0001", "2026-12-11_15-00-00")  # a later rerun, after the check time below
    _output(root, "pm0001", "2026-12-11_09-00-30")  # 30 s after the check time: also later
    r = _run(env, root, "2026-12-11T09:00:00-08:00")
    assert r[PM]["run_ids_today"] == ["2026-12-11_06-01-02"]
    assert "2026-12-11_06-01-02.md" in r[PM]["next_command"]
