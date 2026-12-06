"""HERMES-03a: cron-setup/create_cron_jobs.py syncs managed jobs by diff.

Every test drives the real script against a fake Hermes CLI
(tests/fixtures/fake_hermes_cron.py) and a temporary jobs.json, so no test
touches a real Hermes profile, a scheduler, or a model.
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
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "cron-setup" / "create_cron_jobs.py"
FAKE = ROOT / "tests" / "fixtures" / "fake_hermes_cron.py"
PRESETS = ROOT / "data" / "schedule-presets.yaml"
LOCK = ROOT / "data" / "compatibility-lock.yaml"
PROFILE = "tra-test"
SLUGS = ("pre-market-routine", "after-close-review", "weekly-portfolio-review", "monthly-performance-review")


@pytest.fixture
def env(tmp_path: Path) -> dict:
    alias = tmp_path / "bin" / PROFILE
    alias.parent.mkdir()
    alias.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
    alias.chmod(alias.stat().st_mode | stat.S_IXUSR)
    jobs = tmp_path / "profile" / "cron" / "jobs.json"
    e = os.environ.copy()
    for key in ("HERMES_TRADING_TIMEZONE", "HERMES_CRON_DELIVER", "FAKE_HERMES_FAIL_ON"):
        e.pop(key, None)
    e.update({
        "TZ": "America/Los_Angeles",
        "HERMES_PROFILE_CMD": str(alias),
        "FAKE_HERMES_JOBS": str(jobs),
    })
    return {"env": e, "jobs": jobs, "tmp": tmp_path}


def run(ctx: dict, *args: str, presets: Path | None = None, extra_env: dict | None = None):
    e = dict(ctx["env"])
    e.update(extra_env or {})
    cmd = [sys.executable, str(SCRIPT), "--profile", PROFILE, "--jobs-file", str(ctx["jobs"])]
    if presets is not None:
        cmd += ["--presets", str(presets)]
    return subprocess.run(cmd + list(args), env=e, capture_output=True, text=True, check=False)


def jobs(ctx: dict) -> list[dict]:
    if not ctx["jobs"].exists():
        return []
    return json.loads(ctx["jobs"].read_text())["jobs"]


def write_jobs(ctx: dict, items: list[dict]) -> None:
    ctx["jobs"].parent.mkdir(parents=True, exist_ok=True)
    ctx["jobs"].write_text(json.dumps({"jobs": items, "updated_at": None}))


def calls(ctx: dict) -> list[list[str]]:
    log = ctx["jobs"].parent / "calls.log"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def writes(ctx: dict) -> list[list[str]]:
    return [c for c in calls(ctx) if c[1] != "list"]


def reset_calls(ctx: dict) -> None:
    (ctx["jobs"].parent / "calls.log").unlink(missing_ok=True)


def legacy_job(job_id: str, name: str, prompt: str, **kw) -> dict:
    job = {
        "id": job_id, "name": name, "prompt": prompt, "skills": ["trading-research-orchestrator"],
        "schedule": {"kind": "cron", "expr": "0 6 * * 1-5", "display": "0 6 * * 1-5"},
        "enabled": True, "state": "scheduled", "paused_at": None, "deliver": "local",
    }
    job.update(kw)
    return job


def modified_presets(ctx: dict, slug: str, **changes) -> Path:
    data = yaml.safe_load(PRESETS.read_text())
    data["presets"][slug].update(changes)
    path = ctx["tmp"] / "presets.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def load_module():
    spec = importlib.util.spec_from_file_location("cron_sync_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader
    sys.modules[spec.name] = mod  # dataclasses resolve annotations via sys.modules
    spec.loader.exec_module(mod)
    return mod


# --- acceptance: idempotent ----------------------------------------------------


def test_syncing_twice_with_the_same_settings_does_not_add_jobs(env):
    first = run(env)
    assert first.returncode == 0, first.stderr
    assert len(jobs(env)) == 4
    ids = sorted(j["id"] for j in jobs(env))

    reset_calls(env)
    second = run(env)
    assert second.returncode == 0, second.stderr
    assert sorted(j["id"] for j in jobs(env)) == ids
    assert writes(env) == [], "a no-change sync must not call create or edit"
    assert second.stdout.count("ACTION: noop") == 4


# --- acceptance: one preset change touches one job ----------------------------


def test_changing_one_preset_updates_only_that_job(env):
    assert run(env).returncode == 0
    before = {j["name"]: j for j in jobs(env)}
    reset_calls(env)

    presets = modified_presets(env, "after-close-review", schedule="30 13 * * 1-5")
    result = run(env, presets=presets)
    assert result.returncode == 0, result.stderr

    edited = writes(env)
    assert len(edited) == 1, edited
    assert edited[0][:3] == ["cron", "edit", before["After-close review"]["id"]]
    after = {j["name"]: j for j in jobs(env)}
    assert len(after) == 4
    assert after["After-close review"]["schedule"]["expr"] == "30 13 * * 1-5"
    for name in ("Pre-market routine", "Weekly portfolio review", "Monthly performance review"):
        assert after[name] == before[name]


def test_prompt_change_is_detected_through_the_prompt_hash(env, tmp_path):
    assert run(env).returncode == 0
    reset_calls(env)
    prompt = tmp_path / "weekly.md"
    prompt.write_text((ROOT / "prompts" / "weekly-portfolio-review.md").read_text() + "\nOne more line.\n")
    presets = modified_presets(env, "weekly-portfolio-review", prompt_file=str(prompt))
    assert run(env, presets=presets).returncode == 0
    edited = writes(env)
    assert len(edited) == 1 and edited[0][1] == "edit"
    weekly = next(j for j in jobs(env) if j["name"] == "Weekly portfolio review")
    assert "One more line." in weekly["prompt"]


# --- acceptance: resume after a partial failure -------------------------------


def test_rerun_after_a_failure_part_way_resumes_without_duplicates(env):
    failed = run(env, extra_env={"FAKE_HERMES_FAIL_ON": "create:3"})
    assert failed.returncode != 0
    assert len(jobs(env)) == 2

    resumed = run(env)
    assert resumed.returncode == 0, resumed.stderr
    names = sorted(j["name"] for j in jobs(env))
    assert names == sorted(["Pre-market routine", "After-close review",
                            "Weekly portfolio review", "Monthly performance review"])
    assert resumed.stdout.count("ACTION: noop") == 2
    assert resumed.stdout.count("ACTION: create") == 2


# --- acceptance: ambiguous legacy jobs are neither adopted nor deleted ---------


def test_ambiguous_legacy_jobs_are_left_alone(env):
    prompt = (ROOT / "prompts" / "pre-market-routine.md").read_text()
    a = legacy_job("aaaaaaaaaaaa", "Pre-market routine", prompt)
    b = legacy_job("bbbbbbbbbbbb", "Pre-market routine", prompt, deliver="discord")
    write_jobs(env, [a, b])

    result = run(env)
    assert result.returncode == 3, result.stdout + result.stderr
    assert "ACTION: conflict" in result.stdout
    current = {j["id"]: j for j in jobs(env)}
    assert current["aaaaaaaaaaaa"] == a and current["bbbbbbbbbbbb"] == b
    assert not any(c[2] in ("aaaaaaaaaaaa", "bbbbbbbbbbbb") for c in writes(env) if c[1] == "edit")
    assert sum(1 for j in jobs(env) if j["name"] == "Pre-market routine") == 2
    assert len(jobs(env)) == 5  # the other three presets are still created


def test_same_name_with_an_unrecognised_prompt_is_a_conflict(env):
    mine = legacy_job("cccccccccccc", "Pre-market routine", "Summarise my watchlist.")
    write_jobs(env, [mine])
    result = run(env)
    assert result.returncode == 3
    assert next(j for j in jobs(env) if j["id"] == "cccccccccccc") == mine
    assert sum(1 for j in jobs(env) if j["name"] == "Pre-market routine") == 1


def test_a_unique_legacy_job_is_adopted_in_place_keeping_pause_and_delivery(env):
    old_prompt = "Run the US equity pre-market routine for today.\n\nOlder body."
    legacy = legacy_job("dddddddddddd", "Pre-market routine", old_prompt,
                        enabled=False, state="paused", paused_at="2026-11-20T06:00:00-08:00",
                        deliver="telegram")
    write_jobs(env, [legacy])
    result = run(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ACTION: adopt" in result.stdout
    adopted = next(j for j in jobs(env) if j["id"] == "dddddddddddd")
    assert "preset=pre-market-routine" in adopted["prompt"].splitlines()[-1]
    assert adopted["enabled"] is False and adopted["state"] == "paused"
    assert adopted["deliver"] == "telegram"
    assert len(jobs(env)) == 4


# --- preservation ---------------------------------------------------------------


def test_unmanaged_jobs_are_never_touched(env):
    other = legacy_job("eeeeeeeeeeee", "My own job", "Check my alerts.", schedule={"kind": "cron", "expr": "0 8 * * *", "display": "0 8 * * *"})
    write_jobs(env, [other])
    assert run(env).returncode == 0
    assert next(j for j in jobs(env) if j["id"] == "eeeeeeeeeeee") == other
    assert all(c[2] != "eeeeeeeeeeee" for c in writes(env) if c[1] == "edit")


def test_update_keeps_pause_state_and_operator_delivery(env):
    assert run(env).returncode == 0
    data = jobs(env)
    target = next(j for j in data if j["name"] == "After-close review")
    target.update(enabled=False, state="paused", paused_at="2026-12-01T00:00:00-08:00", deliver="discord")
    write_jobs(env, data)

    presets = modified_presets(env, "after-close-review", schedule="30 13 * * 1-5")
    result = run(env, presets=presets, extra_env={"HERMES_CRON_DELIVER": "local"})
    assert result.returncode == 0, result.stderr
    after = next(j for j in jobs(env) if j["id"] == target["id"])
    assert after["schedule"]["expr"] == "30 13 * * 1-5"
    assert after["enabled"] is False and after["state"] == "paused"
    assert after["deliver"] == "discord"
    edit = next(c for c in writes(env) if c[1] == "edit")
    assert "--deliver" not in edit


def test_sync_never_removes_pauses_or_resumes(env):
    prompt = (ROOT / "prompts" / "pre-market-routine.md").read_text()
    write_jobs(env, [legacy_job("ffffffffffff", "Pre-market routine", prompt),
                     legacy_job("999999999999", "Pre-market routine", prompt)])
    run(env)
    run(env, presets=modified_presets(env, "weekly-portfolio-review", schedule="0 10 * * 6"))
    verbs = {c[1] for c in calls(env)}
    assert verbs <= {"list", "create", "edit"}, verbs


def test_duplicate_managed_jobs_are_reported_not_merged(env):
    assert run(env).returncode == 0
    data = jobs(env)
    dup = dict(next(j for j in data if j["name"] == "Weekly portfolio review"), id="123456789abc")
    write_jobs(env, data + [dup])
    reset_calls(env)
    result = run(env, presets=modified_presets(env, "weekly-portfolio-review", schedule="0 10 * * 6"))
    assert result.returncode == 3
    assert writes(env) == []
    assert len(jobs(env)) == 5


def test_managed_job_for_a_removed_preset_is_kept_and_reported(env):
    assert run(env).returncode == 0
    data = yaml.safe_load(PRESETS.read_text())
    del data["presets"]["monthly-performance-review"]
    presets = env["tmp"] / "fewer.yaml"
    presets.write_text(yaml.safe_dump(data, sort_keys=False))
    reset_calls(env)
    result = run(env, presets=presets)
    assert result.returncode == 0
    assert "monthly-performance-review" in result.stdout and "no longer defined" in result.stdout
    assert writes(env) == []
    assert len(jobs(env)) == 4


# --- explicit operations -------------------------------------------------------


def test_dry_run_reports_the_plan_and_writes_nothing(env):
    result = run(env, "--dry-run")
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("ACTION: create") == 4
    assert writes(env) == []
    assert jobs(env) == []


def test_no_create_only_updates_existing_jobs(env):
    result = run(env, "--no-create")
    assert result.returncode == 0
    assert jobs(env) == []
    assert result.stdout.count("ACTION: skip-create") == 4


def test_only_limits_the_sync_to_named_presets(env):
    result = run(env, "--only", "weekly-portfolio-review")
    assert result.returncode == 0, result.stderr
    assert [j["name"] for j in jobs(env)] == ["Weekly portfolio review"]


def test_unknown_only_slug_is_an_error(env):
    result = run(env, "--only", "weekly-portfolio-reviw")
    assert result.returncode == 1
    assert jobs(env) == []


# --- safety: read the right profile --------------------------------------------


def test_jobs_file_that_does_not_match_the_cli_aborts_before_writing(env):
    assert run(env).returncode == 0
    other = env["tmp"] / "other" / "jobs.json"
    other.parent.mkdir()
    other.write_text(json.dumps({"jobs": [], "updated_at": None}))
    reset_calls(env)
    e = dict(env, jobs=other)
    result = run(e)
    assert result.returncode == 4, result.stdout + result.stderr
    assert writes(env) == []


def test_unexpected_jobs_file_shape_aborts(env):
    write_jobs(env, [{"id": "abcdefabcdef", "name": "x"}])
    result = run(env)
    assert result.returncode == 4
    assert writes(env) == []


# --- ownership record ----------------------------------------------------------


def test_marker_carries_package_profile_preset_version_hash_and_cts_revision(env):
    assert run(env).returncode == 0
    lock_rev = yaml.safe_load(LOCK.read_text())["claude_trading_skills"]["revision"]
    presets = yaml.safe_load(PRESETS.read_text())["presets"]
    for job in jobs(env):
        marker = job["prompt"].splitlines()[-1]
        fields = dict(part.split("=", 1) for part in marker.split(": ", 1)[1].split())
        assert fields["package"] == "hermes-trading-agent"
        assert fields["profile"] == PROFILE
        assert fields["preset"] in SLUGS
        assert fields["preset_version"] == str(presets[fields["preset"]]["version"])
        assert fields["cts_revision"] == lock_rev
        assert len(fields["prompt_sha256"]) == 64


def test_cts_revision_change_marks_every_managed_job_for_update():
    mod = load_module()
    _, presets = mod.load_presets(PRESETS)
    a = mod.desired_job("pre-market-routine", presets["pre-market-routine"], PROFILE, "America/Los_Angeles", "rev-a")
    b = mod.desired_job("pre-market-routine", presets["pre-market-routine"], PROFILE, "America/Los_Angeles", "rev-b")
    assert a.prompt != b.prompt
    assert mod.parse_marker(a.prompt)["cts_revision"] == "rev-a"


def test_every_preset_declares_an_integer_version():
    presets = yaml.safe_load(PRESETS.read_text())["presets"]
    for slug, preset in presets.items():
        assert isinstance(preset.get("version"), int) and preset["version"] >= 1, slug
