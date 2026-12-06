"""Preset fire times against the New York market calendar (HERMES-03b).

The presets are written in ``schedule_timezone`` (Los Angeles); sessions are
New York. For the weeks around both DST changes, holidays and half days, a
job firing at its preset time must land in the expected phase and work on
the expected session. Uses the repo's data/schedule-presets.yaml, so it runs
from a source checkout (as CI does).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

from hermes_trading_runtime import market_calendar as mc

REPO = Path(__file__).resolve().parents[2]
PRESETS = yaml.safe_load((REPO / "data" / "schedule-presets.yaml").read_text())
SCHEDULE_TZ = ZoneInfo(PRESETS["schedule_timezone"])
FIXTURE = Path(__file__).parent / "fixtures" / "us_equity_calendar_2026.yaml"
PROVIDER = mc.FixtureCalendarProvider(FIXTURE)

# Weeks around the DST changes (Mar 8 and Nov 1, 2026), Good Friday,
# Memorial Day, Thanksgiving with its half day, Christmas Eve half day.
DATES = sorted(
    {date(2026, 3, 2) + timedelta(days=i) for i in range(14)}
    | {date(2026, 10, 26) + timedelta(days=i) for i in range(14)}
    | {date(2026, 3, 30) + timedelta(days=i) for i in range(7)}
    | {date(2026, 5, 22) + timedelta(days=i) for i in range(5)}
    | {date(2026, 11, 23) + timedelta(days=i) for i in range(7)}
    | {date(2026, 12, 21) + timedelta(days=i) for i in range(7)}
)
HOLIDAYS = {date(2026, 4, 3), date(2026, 5, 25), date(2026, 11, 26), date(2026, 12, 25)}
HALF_DAYS = {date(2026, 11, 27), date(2026, 12, 24)}


def _fires_on(preset: dict, day: date) -> datetime | None:
    """Fire time of a ``M H * * <dow>`` preset on ``day`` in the schedule zone."""
    minute, hour, dom, month, dow = preset["schedule"].split()
    assert dom == "*" and month == "*", "alignment test covers weekday presets only"
    lo, hi = (int(x) for x in dow.split("-"))
    cron_dow = (day.weekday() + 1) % 7  # cron: 0 = Sunday
    if not lo <= cron_dow <= hi:
        return None
    return datetime(day.year, day.month, day.day, int(hour), int(minute), tzinfo=SCHEDULE_TZ)


def _cases(kind: str):
    (slug, preset), = [(s, p) for s, p in PRESETS["presets"].items() if p.get("market_session") == kind]
    for day in DATES:
        fire = _fires_on(preset, day)
        if fire is not None:
            yield pytest.param(fire, day, id=f"{slug}-{day}")


def test_fixture_dates_cover_the_cases():
    assert HOLIDAYS <= set(DATES) and HALF_DAYS <= set(DATES)
    assert {date(2026, 3, 6), date(2026, 3, 9), date(2026, 10, 30), date(2026, 11, 2)} <= set(DATES)


@pytest.mark.parametrize("fire, day", list(_cases("before_open")))
def test_before_open_preset(fire, day):
    view = mc.market_session(fire, PROVIDER)
    target = mc.job_target("before_open", view)
    assert view.status == "ok" and view.market_date == day
    if day in HOLIDAYS:
        assert view.phase == "closed_day"
        assert target.processing_session > day
        assert "no session" in target.note
    else:
        # Fires before the New York open on every trading day, both DST states.
        assert view.phase == "pre_open"
        assert target.processing_session == day
        # Exact gap: an hour off in either zone's DST handling would show here.
        assert view.session.open - fire == timedelta(minutes=30)
    assert target.posture_basis < day


@pytest.mark.parametrize("fire, day", list(_cases("after_close")))
def test_after_close_preset(fire, day):
    view = mc.market_session(fire, PROVIDER)
    target = mc.job_target("after_close", view)
    assert view.status == "ok" and view.market_date == day
    if day in HOLIDAYS:
        assert view.phase == "closed_day"
        assert target.processing_session is None
        assert target.posture_basis < day
    else:
        # Fires after the close on every trading day, half days included.
        assert view.phase == "after_close"
        assert target.processing_session == target.posture_basis == day
        assert view.session.early_close is (day in HALF_DAYS)
        expected_gap = timedelta(hours=3, minutes=15) if day in HALF_DAYS else timedelta(minutes=15)
        assert fire - view.session.close == expected_gap


def test_without_a_calendar_a_weekday_fire_is_not_a_session():
    (preset,) = [p for p in PRESETS["presets"].values() if p.get("market_session") == "before_open"]
    fire = _fires_on(preset, date(2026, 11, 26))  # Thanksgiving, a Thursday
    target = mc.job_target("before_open", mc.market_session(fire, None))
    assert target.status == "degraded"
    assert target.processing_session is None
