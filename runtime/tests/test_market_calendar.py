"""Market calendar contract, session resolution and job targets (HERMES-03b).

Market sessions are decided in America/New_York from a calendar provider.
Without a working provider the result is degraded: a weekday schedule is
never taken as proof that the market is open.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hermes_trading_runtime import market_calendar as mc

FIXTURE = Path(__file__).parent / "fixtures" / "us_equity_calendar_2026.yaml"
NY = ZoneInfo("America/New_York")
LA = ZoneInfo("America/Los_Angeles")
UTC = ZoneInfo("UTC")


@pytest.fixture
def provider() -> mc.FixtureCalendarProvider:
    return mc.FixtureCalendarProvider(FIXTURE)


def at(y, mo, d, h, mi, zone=LA) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=zone)


# --- provider contract -------------------------------------------------------


def test_fixture_window_reports_sessions_in_new_york_time(provider):
    window = provider.sessions(date(2026, 11, 25), date(2026, 11, 30))
    assert [s.date for s in window.sessions] == [date(2026, 11, 25), date(2026, 11, 27), date(2026, 11, 30)]
    friday = window.sessions[1]
    assert friday.open == datetime(2026, 11, 27, 9, 30, tzinfo=NY)
    assert friday.close == datetime(2026, 11, 27, 13, 0, tzinfo=NY)
    assert friday.early_close is True
    assert window.sessions[0].early_close is False


def test_fixture_refuses_a_range_outside_its_coverage(provider):
    with pytest.raises(mc.CalendarUnavailable, match="coverage"):
        provider.sessions(date(2027, 1, 5), date(2027, 1, 20))


@pytest.mark.parametrize(
    "body, message",
    [
        ("source: x\nmarket_timezone: America/Chicago\ncoverage: {start: 2026-01-05, end: 2026-01-09}\nsessions: []\n", "America/New_York"),
        ("source: x\nmarket_timezone: America/New_York\nsessions: []\n", "coverage"),
        (
            "source: x\nmarket_timezone: America/New_York\ncoverage: {start: 2026-01-05, end: 2026-01-09}\n"
            'sessions:\n  - {date: 2026-01-05, open: "16:00", close: "09:30"}\n',
            "open",
        ),
        (
            "source: x\nmarket_timezone: America/New_York\ncoverage: {start: 2026-01-05, end: 2026-01-09}\n"
            'sessions:\n  - {date: 2026-01-05, open: "09:30", close: "16:00"}\n'
            '  - {date: 2026-01-05, open: "09:30", close: "16:00"}\n',
            "duplicate",
        ),
        (
            "source: x\nmarket_timezone: America/New_York\ncoverage: {start: 2026-01-05, end: 2026-01-09}\n"
            'sessions:\n  - {date: 2026-02-05, open: "09:30", close: "16:00"}\n',
            "outside",
        ),
        ("not: [valid", "YAML"),
    ],
)
def test_fixture_contract_violations_are_errors(tmp_path, body, message):
    path = tmp_path / "cal.yaml"
    path.write_text(body)
    with pytest.raises(mc.CalendarContractError, match=message):
        mc.FixtureCalendarProvider(path).sessions(date(2026, 1, 5), date(2026, 1, 9))


def test_window_from_provider_is_checked_against_the_contract():
    class Bad:
        name = "bad"

        def sessions(self, start, end):
            naive = mc.Session(date(2026, 1, 5), datetime(2026, 1, 5, 9, 30), datetime(2026, 1, 5, 16, 0))
            return mc.CalendarWindow(start, end, (naive,))

    view = mc.market_session(at(2026, 1, 5, 6, 0), Bad())
    assert view.status == "degraded"
    assert "timezone" in view.reason


# --- session resolution: DST, holiday, early close ---------------------------


@pytest.mark.parametrize(
    "now, phase, market_date",
    [
        # Friday before the March DST change: EST, open = 14:30 UTC.
        (datetime(2026, 3, 6, 14, 15, tzinfo=UTC), "pre_open", date(2026, 3, 6)),
        (datetime(2026, 3, 6, 14, 45, tzinfo=UTC), "open", date(2026, 3, 6)),
        # Monday after: EDT, open = 13:30 UTC. An EST assumption would say pre_open.
        (datetime(2026, 3, 9, 13, 45, tzinfo=UTC), "open", date(2026, 3, 9)),
        (datetime(2026, 3, 9, 13, 15, tzinfo=UTC), "pre_open", date(2026, 3, 9)),
        # Close after the November change: EST again, close = 21:00 UTC.
        (datetime(2026, 11, 2, 20, 30, tzinfo=UTC), "open", date(2026, 11, 2)),
        (datetime(2026, 11, 2, 21, 5, tzinfo=UTC), "after_close", date(2026, 11, 2)),
        # Friday before: EDT, close = 20:00 UTC.
        (datetime(2026, 10, 30, 20, 30, tzinfo=UTC), "after_close", date(2026, 10, 30)),
        # Thanksgiving, weekend, Good Friday.
        (at(2026, 11, 26, 6, 0), "closed_day", date(2026, 11, 26)),
        (at(2026, 11, 28, 9, 0), "closed_day", date(2026, 11, 28)),
        (at(2026, 4, 3, 6, 0), "closed_day", date(2026, 4, 3)),
        # Half day: 13:00 New York = 10:00 Los Angeles.
        (at(2026, 11, 27, 9, 55), "open", date(2026, 11, 27)),
        (at(2026, 11, 27, 10, 5), "after_close", date(2026, 11, 27)),
        # Market date is the New York date, not the Los Angeles one.
        (at(2026, 12, 7, 21, 30), "pre_open", date(2026, 12, 8)),
        (at(2026, 12, 4, 22, 0), "closed_day", date(2026, 12, 5)),
    ],
)
def test_phase_follows_the_new_york_calendar(provider, now, phase, market_date):
    view = mc.market_session(now, provider)
    assert view.status == "ok", view.reason
    assert view.phase == phase
    assert view.market_date == market_date


def test_half_day_marks_early_close(provider):
    view = mc.market_session(at(2026, 12, 24, 6, 0), provider)
    assert view.session is not None and view.session.early_close
    assert view.session.close == datetime(2026, 12, 24, 13, 0, tzinfo=NY)


def test_last_completed_and_next_session_skip_holidays(provider):
    view = mc.market_session(at(2026, 11, 26, 6, 0), provider)
    assert view.last_completed.date == date(2026, 11, 25)
    assert view.next_session.date == date(2026, 11, 27)
    over_new_year = mc.market_session(at(2026, 12, 31, 14, 0), provider)
    assert over_new_year.next_session.date == date(2027, 1, 4)


def test_naive_time_is_refused(provider):
    with pytest.raises(ValueError, match="timezone"):
        mc.market_session(datetime(2026, 3, 9, 6, 0), provider)


# --- degraded ---------------------------------------------------------------


def test_no_provider_is_degraded_not_a_weekday_guess():
    view = mc.market_session(at(2026, 3, 9, 6, 0), None)
    assert view.status == "degraded"
    assert view.phase == "unknown"
    assert view.session is None and view.last_completed is None
    assert "not configured" in view.reason
    target = mc.job_target("before_open", view)
    assert target.status == "degraded"
    assert target.processing_session is None and target.posture_basis is None
    assert "weekday" in target.note


def test_provider_failure_is_degraded():
    class Down:
        name = "down"

        def sessions(self, start, end):
            raise ConnectionError("calendar endpoint unreachable")

    view = mc.market_session(at(2026, 3, 9, 6, 0), Down())
    assert view.status == "degraded"
    assert "ConnectionError" in view.reason


def test_fixture_outside_coverage_is_degraded_not_closed(provider):
    view = mc.market_session(at(2027, 3, 1, 6, 0), provider)
    assert view.status == "degraded"
    assert view.phase == "unknown"


# --- job targets: which session each scheduled job works on -----------------


@pytest.mark.parametrize(
    "now, processing, basis",
    [
        (at(2026, 3, 9, 6, 0), date(2026, 3, 9), date(2026, 3, 6)),  # Monday after DST change
        (at(2026, 11, 27, 6, 0), date(2026, 11, 27), date(2026, 11, 25)),  # half day after Thanksgiving
        (at(2026, 11, 26, 6, 0), date(2026, 11, 27), date(2026, 11, 25)),  # holiday: next session
        (at(2026, 5, 26, 6, 0), date(2026, 5, 26), date(2026, 5, 22)),  # Tuesday after Memorial Day
    ],
)
def test_before_open_target(provider, now, processing, basis):
    target = mc.job_target("before_open", mc.market_session(now, provider))
    assert target.status == "ok"
    assert target.processing_session == processing
    assert target.posture_basis == basis


def test_before_open_on_a_holiday_says_research_only(provider):
    target = mc.job_target("before_open", mc.market_session(at(2026, 11, 26, 6, 0), provider))
    assert "no session" in target.note


@pytest.mark.parametrize(
    "now, processing, basis, note",
    [
        (at(2026, 3, 9, 13, 15), date(2026, 3, 9), date(2026, 3, 9), ""),
        (at(2026, 11, 2, 13, 15), date(2026, 11, 2), date(2026, 11, 2), ""),
        (at(2026, 11, 27, 13, 15), date(2026, 11, 27), date(2026, 11, 27), "early close"),
        (at(2026, 11, 26, 13, 15), None, date(2026, 11, 25), "no session"),
        (at(2026, 11, 27, 9, 0), None, date(2026, 11, 25), "not closed"),
    ],
)
def test_after_close_target(provider, now, processing, basis, note):
    target = mc.job_target("after_close", mc.market_session(now, provider))
    assert target.status == "ok"
    assert target.processing_session == processing
    assert target.posture_basis == basis
    assert note in target.note


def test_unknown_job_kind_is_refused(provider):
    with pytest.raises(ValueError, match="kind"):
        mc.job_target("intraday", mc.market_session(at(2026, 3, 9, 6, 0), provider))


def test_session_view_serialises_with_explicit_zones(provider):
    data = mc.market_session(at(2026, 11, 27, 6, 0), provider).to_dict()
    assert data["market_timezone"] == "America/New_York"
    assert data["session"]["close"] == "2026-11-27T13:00:00-05:00"
    assert data["session"]["early_close"] is True
    assert data["checked_at"].endswith("+00:00")
    assert data["provider"] == "fixture:test-fixture:nyse-2026"


def test_session_open_close_are_not_hard_coded():
    """A provider's hours are used as given (e.g. a 13:00 close)."""
    s = mc.Session(date(2026, 1, 5), datetime(2026, 1, 5, 9, 30, tzinfo=NY), datetime(2026, 1, 5, 12, 0, tzinfo=NY))
    assert s.early_close is True
    assert s.close.time() == time(12, 0)


# --- review round 1 regressions ---------------------------------------------


def test_undecodable_fixture_is_degraded_not_a_crash(tmp_path):
    path = tmp_path / "cal.yaml"
    path.write_bytes(b"\xff\xfe\x00bad")
    provider = mc.FixtureCalendarProvider(path)
    assert provider.name.startswith("fixture:")
    view = mc.market_session(at(2026, 3, 9, 6, 0), provider)
    assert view.status == "degraded"
    assert "UTF-8" in view.reason


def test_time_with_offset_is_a_contract_error(tmp_path):
    path = tmp_path / "cal.yaml"
    path.write_text(
        "source: x\nmarket_timezone: America/New_York\ncoverage: {start: 2026-01-05, end: 2026-01-09}\n"
        'sessions:\n  - {date: 2026-01-05, open: "09:30+00:00", close: "16:00"}\n'
    )
    with pytest.raises(mc.CalendarContractError, match="offset"):
        mc.FixtureCalendarProvider(path).sessions(date(2026, 1, 5), date(2026, 1, 9))


def test_provider_covering_less_than_asked_is_degraded():
    class Narrow:
        name = "narrow"

        def sessions(self, start, end):
            return mc.CalendarWindow(start + timedelta(days=3), end, ())

    view = mc.market_session(at(2026, 3, 9, 6, 0), Narrow())
    assert view.status == "degraded"
    assert "does not cover" in view.reason


def test_session_on_another_new_york_date_is_degraded():
    class Shifted:
        name = "shifted"

        def sessions(self, start, end):
            day = date(2026, 3, 9)
            # 03:00 UTC is the previous evening in New York.
            bad = mc.Session(day, datetime(2026, 3, 9, 3, 0, tzinfo=UTC), datetime(2026, 3, 9, 20, 0, tzinfo=UTC))
            return mc.CalendarWindow(start, end, (bad,))

    view = mc.market_session(at(2026, 3, 9, 6, 0), Shifted())
    assert view.status == "degraded"
    assert "another New York date" in view.reason


def test_late_after_close_run_resolved_at_the_scheduled_time(provider):
    """Friday's 13:15 review that only runs Saturday must still review Friday."""
    scheduled = at(2026, 12, 4, 13, 15)
    ran = at(2026, 12, 4, 21, 30)  # Saturday in New York
    on_time = mc.job_target("after_close", mc.market_session(scheduled, provider))
    assert on_time.processing_session == date(2026, 12, 4)
    late = mc.job_target("after_close", mc.market_session(ran, provider))
    assert late.processing_session is None
    assert "scheduled time" in late.note
