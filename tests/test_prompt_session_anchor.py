"""Issue #26: the scheduled morning and evening briefs anchor to `hermes-trading market job`.

An existence check on the prompt text (the auto-fire path), like
test_pre_market_session_state_rule.py. Weekly and monthly jobs keep their
schedules and prompts without a session anchor.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
PRESETS = yaml.safe_load((REPO / "data" / "schedule-presets.yaml").read_text(encoding="utf-8"))["presets"]

PHRASES = ["Session anchor", "`scheduled_at`", "`run_at`", "`target_session`", "`last_completed_close`",
           "Check `status` even when the command exits 0", "`withheld`", "`degraded`",
           "Never use a close that had not finished at the run time"]


@pytest.mark.parametrize("slug", ["pre-market-routine", "after-close-review"])
def test_session_briefs_run_market_job(slug):
    text = (REPO / PRESETS[slug]["prompt_file"]).read_text(encoding="utf-8")
    assert f"hermes-trading}}\" market job {slug} --json`" in text
    assert "HERMES_TRADING_BIN" in text and "trading-research/venv/bin/hermes-trading" in text
    for phrase in PHRASES:
        assert phrase in text, phrase


@pytest.mark.parametrize(("slug", "schedule"), [("weekly-portfolio-review", "0 9 * * 6"),
                                                ("monthly-performance-review", None)])
def test_weekly_and_monthly_are_unchanged(slug, schedule):
    preset = PRESETS[slug]
    assert preset["market_session"] == "none"
    if schedule:
        assert preset["schedule"] == schedule
    assert "market job" not in (REPO / preset["prompt_file"]).read_text(encoding="utf-8")
