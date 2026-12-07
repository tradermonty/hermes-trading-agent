"""HERMES-07: build the CTS input snapshot without filling, swapping or mixing data."""
from __future__ import annotations

from datetime import date, time, timedelta

import pytest

from hermes_trading_runtime.vcp.snapshot import REFERENCE_SESSIONS, FrozenLevels, build_snapshot
from vcp_fakes import SLOT, bar, prior_weekdays, series, session, slots

DAY = date(2026, 12, 7)  # Monday
TODAY = session(DAY)
LEVELS = FrozenLevels(pivot="100", stop="96", max_entry="102", frozen_at="2026-12-04T16:30:00-05:00")


def _calendar(day: date = DAY, *, extra_closed=(date(2026, 11, 26),), early=(date(2026, 11, 27),)):
    days = [d for d in prior_weekdays(day, 26) if d not in extra_closed]
    return [session(d, time(13, 0)) if d in early else session(d) for d in days]


def _full_bars(sessions, *, skip=()):
    out = []
    for s in sessions:
        for t in slots(s):
            if t not in skip:
                out.append(bar(t))
    return out


def _build(bars, *, as_of=None, received=None, calendar=None, feed="iex", adjustment="raw", **kw):
    as_of = as_of or (TODAY.open + 2 * SLOT + timedelta(seconds=20))
    received = received or as_of + timedelta(seconds=1)
    return build_snapshot(symbol="TEST", session=TODAY, calendar_sessions=calendar or _calendar(),
                          series=series(bars, **kw), levels=LEVELS, as_of=as_of, received_at=received,
                          expected_feed=feed, expected_adjustment=adjustment)


def test_ready_snapshot_has_twenty_full_sessions_and_completed_bars_only():
    cal = _calendar()
    full = [s for s in cal if not s.early_close][-REFERENCE_SESSIONS:]
    current = [bar(t) for t in slots(TODAY)]  # the whole day, incl. bars after as_of
    result = _build(_full_bars(cal) + current)
    assert result.status == "READY", result.problems
    snap = result.snapshot
    starts = {b["start"] for b in snap["bars"]}
    # Two completed bars today (09:30, 09:35); 09:40 is not finished at 09:40:20.
    today = sorted(s for s in starts if s.startswith("2026-12-07"))
    assert today == ["2026-12-07T09:30:00-05:00", "2026-12-07T09:35:00-05:00"]
    # The half day (11-27) is not a reference session; exactly 20 full ones are.
    ref_days = {s[:10] for s in starts} - {"2026-12-07"}
    assert ref_days == {s.date.isoformat() for s in full}
    assert "2026-11-27" not in ref_days
    assert len(snap["bars"]) == 20 * 78 + 2
    assert snap["as_of"].endswith("-05:00") and snap["received_at"].endswith("-05:00")
    assert snap["pivot"] == 100 and snap["max_entry"] == 102
    assert "iex" in snap["source"] and "raw" in snap["source"]
    assert result.reference_sessions[0] == full[0].date.isoformat()


def test_conflicting_duplicate_bars_are_invalid_identical_ones_collapse():
    cal = _calendar()
    today = [bar(t) for t in slots(TODAY)]
    same = _build(_full_bars(cal) + today + [bar(TODAY.open)])
    assert same.status == "READY"
    other = _build(_full_bars(cal) + today + [bar(TODAY.open, price="101")])
    assert (other.status, other.reason) == ("INVALID", "CONFLICTING_DUPLICATE_BAR")


@pytest.mark.parametrize("broken", [
    {"t": "2026-12-07T14:30:00Z", "o": "x", "h": "1", "l": "1", "c": "1", "v": 1},
    {"t": "2026-12-07T14:30:00Z", "o": "1", "h": "1", "l": "1", "c": "1"},
    {"t": "2026-12-07T09:30:00", "o": "1", "h": "1", "l": "1", "c": "1", "v": 1},
    {"t": "2026-12-07T14:30:00Z", "o": "NaN", "h": "1", "l": "1", "c": "1", "v": 1},
])
def test_malformed_bar_is_invalid_not_an_exception(broken):
    result = _build(_full_bars(_calendar()) + [broken])
    assert (result.status, result.reason) == ("INVALID", "MALFORMED_BAR")


def test_source_label_fits_the_cts_limit_with_many_captures():
    cal = _calendar()
    s = series(_full_bars(cal) + [bar(t) for t in slots(TODAY)])
    s["sources"] = [f"capture-{i:04d}-{'x' * 30}" for i in range(50)]
    result = build_snapshot(symbol="TEST", session=TODAY, calendar_sessions=cal, series=s, levels=LEVELS,
                            as_of=TODAY.open + 2 * SLOT, received_at=TODAY.open + 2 * SLOT,
                            expected_feed="iex", expected_adjustment="raw")
    assert result.status == "READY"
    assert 0 < len(result.snapshot["source"]) <= 128
    assert "50 capture(s)" in result.snapshot["source"]


def test_missing_reference_slot_is_not_replaced_by_an_older_day():
    cal = _calendar()
    full = [s for s in cal if not s.early_close][-REFERENCE_SESSIONS:]
    hole = slots(full[5])[10]
    result = _build(_full_bars(cal, skip={hole}) + [bar(t) for t in slots(TODAY)])
    assert result.status == "DATA_INSUFFICIENT"
    assert result.reason == "REFERENCE_SLOT_MISSING"
    assert full[5].date.isoformat() in result.problems[0]
    assert result.snapshot is None


def test_fewer_than_twenty_full_sessions_is_insufficient():
    cal = _calendar()[-10:]
    result = _build(_full_bars(cal) + [bar(t) for t in slots(TODAY)], calendar=cal)
    assert (result.status, result.reason) == ("DATA_INSUFFICIENT", "REFERENCE_SESSIONS_UNAVAILABLE")


def test_missing_current_slot_before_as_of_is_insufficient():
    cal = _calendar()
    today = [bar(t) for t in slots(TODAY) if t != TODAY.open]
    result = _build(_full_bars(cal) + today)
    assert (result.status, result.reason) == ("DATA_INSUFFICIENT", "SESSION_SLOT_MISSING")


def test_bar_received_before_its_end_is_not_treated_as_final():
    cal = _calendar()
    as_of = TODAY.open + 2 * SLOT + timedelta(seconds=20)
    # Received 30 s before the 09:35 bar ended: that bar cannot be final.
    received = TODAY.open + 2 * SLOT - timedelta(seconds=30)
    result = _build(_full_bars(cal) + [bar(t) for t in slots(TODAY)], as_of=received, received=received)
    starts = [b["start"] for b in result.snapshot["bars"] if b["start"].startswith("2026-12-07")]
    assert starts == ["2026-12-07T09:30:00-05:00"]
    assert result.dropped_provisional >= 1
    del as_of


@pytest.mark.parametrize(("kw", "reason"), [
    ({"feed": "sip"}, "FEED_MISMATCH"),
    ({"adjustment": "split"}, "ADJUSTMENT_MISMATCH"),
    ({"timeframe": "1Min"}, "TIMEFRAME_MISMATCH"),
])
def test_feed_adjustment_or_timeframe_mix_is_invalid(kw, reason):
    cal = _calendar()
    bars = _full_bars(cal) + [bar(t) for t in slots(TODAY)]
    result = build_snapshot(symbol="TEST", session=TODAY, calendar_sessions=cal, series=series(bars, **kw),
                            levels=LEVELS, as_of=TODAY.open + 2 * SLOT, received_at=TODAY.open + 2 * SLOT,
                            expected_feed="iex", expected_adjustment="raw")
    assert (result.status, result.reason) == ("INVALID", reason)


def test_naive_or_out_of_order_times_are_invalid():
    from datetime import datetime
    cal = _calendar()
    bars = _full_bars(cal)
    naive = datetime(2026, 12, 7, 9, 40)
    with pytest.raises(ValueError, match="offset"):
        build_snapshot(symbol="TEST", session=TODAY, calendar_sessions=cal, series=series(bars), levels=LEVELS,
                       as_of=naive, received_at=naive, expected_feed="iex", expected_adjustment="raw")
    late = TODAY.open + 3 * SLOT
    result = _build(bars, as_of=late, received=late - timedelta(seconds=5))
    assert (result.status, result.reason) == ("INVALID", "RECEIVED_BEFORE_AS_OF")


def test_half_day_session_stops_at_its_own_close():
    half = session(date(2026, 11, 27), time(13, 0))
    cal = _calendar(date(2026, 11, 27), early=())
    bars = _full_bars(cal) + [bar(t) for t in slots(half)]
    late = half.close + timedelta(minutes=30)
    result = build_snapshot(symbol="TEST", session=half, calendar_sessions=cal, series=series(bars), levels=LEVELS,
                            as_of=late, received_at=late, expected_feed="iex", expected_adjustment="raw")
    today = [b for b in result.snapshot["bars"] if b["start"].startswith("2026-11-27")]
    assert len(today) == 42  # 09:30 .. 12:55
    assert today[-1]["start"] == "2026-11-27T12:55:00-05:00"


def test_dst_offsets_are_taken_from_the_calendar_not_appended():
    summer = session(date(2026, 7, 6))
    cal = _calendar(date(2026, 7, 6), extra_closed=(date(2026, 7, 3),), early=())
    bars = _full_bars(cal) + [bar(t) for t in slots(summer)]
    as_of = summer.open + SLOT + timedelta(seconds=5)
    result = build_snapshot(symbol="TEST", session=summer, calendar_sessions=cal, series=series(bars),
                            levels=LEVELS, as_of=as_of, received_at=as_of,
                            expected_feed="iex", expected_adjustment="raw")
    assert result.status == "READY", result.problems
    assert result.snapshot["bars"][-1]["start"] == "2026-07-06T09:30:00-04:00"
    assert result.snapshot["as_of"].endswith("-04:00")
