"""Alpaca calendar captures as the market calendar provider (issue #26, step 1).

Synthetic captures are built from the NYSE 2026 fixture, so the captured
sessions can be compared with the fixture across DST changes, holidays and
early closes. Nothing touches a network or reads credentials.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from pathlib import Path

import pytest
import yaml

from hermes_trading_runtime.broker_config import CONFIG_ENV
from hermes_trading_runtime.doctor import Status, _alpaca_calendar_check, run_doctor
from hermes_trading_runtime.market_calendar import (
    AlpacaCaptureCalendarProvider,
    CalendarContractError,
    CalendarUnavailable,
    FixtureCalendarProvider,
    job_target,
    market_session,
)
from hermes_trading_runtime.market_settings import MarketConfigError, build_calendar_provider, load_market_settings

FIXTURE = Path(__file__).parent / "fixtures" / "us_equity_calendar_2026.yaml"
BROKER = {"provider": "alpaca", "environment": "paper", "access": "read"}


def _rows(start: str, end: str) -> list[dict]:
    data = yaml.safe_load(FIXTURE.read_text())
    return [{"date": str(s["date"]), "open": s["open"], "close": s["close"], "session_open": "0400",
             "session_close": "2000", "settlement_date": str(s["date"])}
            for s in data["sessions"] if start <= str(s["date"]) <= end]


def make_capture(root: Path, capture_id: str, start: str, end: str, *, rows=None, status="complete",
                 tamper=False, received_at="2026-12-01T14:00:05Z") -> Path:
    cap = root / capture_id
    cap.mkdir(parents=True)
    body = json.dumps(_rows(start, end) if rows is None else rows).encode()
    (cap / "calendar-001.json").write_bytes(body)
    manifest = {
        "capture_id": capture_id, "environment": "paper", "finished_at": received_at,
        "operations": {"calendar": {"status": status, "complete": status == "complete",
                                    "params": {"start": start, "end": end}}},
        "files": [{"path": "calendar-001.json", "operation": "calendar", "page": 1,
                   "sha256": hashlib.sha256(body).hexdigest(), "received_at": received_at}],
    }
    (cap / "manifest.json").write_text(json.dumps(manifest))
    if tamper:
        (cap / "calendar-001.json").write_bytes(body.replace(b"13:00", b"16:00"))
    return cap


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text)


# --- matches the fixture --------------------------------------------------------------


@pytest.mark.parametrize("when", [
    "2026-03-06T06:00:00-08:00",   # Friday before the March DST change (PST)
    "2026-03-09T06:00:00-07:00",   # Monday after it (PDT)
    "2026-11-02T13:15:00-08:00",   # Monday after the November change
    "2026-11-26T06:00:00-08:00",   # Thanksgiving: closed
    "2026-11-27T10:30:00-08:00",   # early close day, after the 13:00 ET close
    "2026-12-24T09:00:00-08:00",   # Christmas Eve early close
    "2026-12-25T06:00:00-08:00",   # Christmas: closed
])
def test_capture_matches_fixture(tmp_path: Path, when: str):
    cap = make_capture(tmp_path, "20260201T000000Z-a", "2026-02-01", "2027-01-08")
    captured = AlpacaCaptureCalendarProvider(cap, pick_latest=False)
    fixture = FixtureCalendarProvider(FIXTURE)
    a, b = market_session(_at(when), captured), market_session(_at(when), fixture)
    assert a.status == "ok"
    assert (a.phase, a.session, a.last_completed, a.next_session) == (b.phase, b.session, b.last_completed,
                                                                       b.next_session)
    for kind in ("before_open", "after_close"):
        assert job_target(kind, a).to_dict() == job_target(kind, b).to_dict()


def test_early_close_times_come_from_the_capture(tmp_path: Path):
    cap = make_capture(tmp_path, "c", "2026-11-20", "2026-12-31")
    window = AlpacaCaptureCalendarProvider(cap, pick_latest=False).sessions(date(2026, 11, 27), date(2026, 11, 27))
    s = window.sessions[0]
    assert s.early_close and s.close.strftime("%H:%M") == "13:00" and s.open.strftime("%H:%M") == "09:30"


def test_newest_complete_capture_is_used(tmp_path: Path):
    make_capture(tmp_path, "20261101T000000Z-old", "2026-10-25", "2026-12-01")
    make_capture(tmp_path, "20261210T000000Z-new", "2026-12-03", "2027-01-09", status="partial")
    make_capture(tmp_path, "20261205T000000Z-mid", "2026-11-28", "2027-01-04")
    provider = AlpacaCaptureCalendarProvider(tmp_path, pick_latest=True)
    assert provider.coverage() == (date(2026, 11, 28), date(2027, 1, 4))
    assert provider.capture_id == "20261205T000000Z-mid"
    assert "captured 2026-12-01T14:00:05Z" in provider.name


# --- unknown versus closed ----------------------------------------------------------


def test_missing_coverage_is_degraded_not_closed(tmp_path: Path):
    cap = make_capture(tmp_path, "c", "2026-12-01", "2026-12-15")
    view = market_session(_at("2026-12-14T06:00:00-08:00"), AlpacaCaptureCalendarProvider(cap, pick_latest=False))
    assert view.status == "degraded" and "outside its coverage" in view.reason
    assert job_target("before_open", view).status == "degraded"


@pytest.mark.parametrize(("kw", "reason"), [
    ({"status": "partial"}, "not read completely"),
    ({"tamper": True}, "does not match the manifest hash"),
    ({"rows": [{"date": "2026-12-08", "open": "09:30", "close": "16:00"},
               {"date": "2026-12-08", "open": "09:30", "close": "13:00"}]}, "conflicting rows"),
    ({"rows": [{"date": "2026-12-08", "open": "09:30", "close": "16:00"},
               {"date": "2026-12-08", "open": "09:30", "close": "16:00"}]}, "duplicate rows"),
    ({"rows": [{"date": "2027-03-01", "open": "09:30", "close": "16:00"}]}, "outside the requested"),
    ({"rows": [{"date": "2026-12-08", "open": "16:00", "close": "09:30"}]}, "not before close"),
    ({"rows": [{"date": "2026-12-08", "open": "9am", "close": "16:00"}]}, "not a time"),
    ({"rows": {"date": "2026-12-08"}}, "not a list"),
])
def test_incomplete_corrupt_or_conflicting_capture_degrades(tmp_path: Path, kw, reason):
    cap = make_capture(tmp_path, "c", "2026-11-25", "2026-12-31", **kw)
    view = market_session(_at("2026-12-09T06:00:00-08:00"), AlpacaCaptureCalendarProvider(cap, pick_latest=False))
    assert view.status == "degraded" and reason in view.reason


def test_unparseable_manifest_and_no_captures(tmp_path: Path):
    cap = tmp_path / "c"
    cap.mkdir()
    (cap / "manifest.json").write_text("{not json")
    with pytest.raises(CalendarContractError):
        AlpacaCaptureCalendarProvider(cap, pick_latest=False).coverage()
    with pytest.raises(CalendarUnavailable, match="no capture with a complete calendar"):
        AlpacaCaptureCalendarProvider(tmp_path, pick_latest=True).coverage()
    with pytest.raises(CalendarUnavailable):
        AlpacaCaptureCalendarProvider(tmp_path / "missing", pick_latest=True).coverage()


# --- settings and doctor ---------------------------------------------------------------


def _config(env, tmp_path, calendar: dict) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"broker": BROKER, "market": {"calendar": calendar}}))
    env[CONFIG_ENV] = str(path)


def test_settings_select_latest_by_id_or_by_path(env, tmp_path: Path):
    state = tmp_path / "state"
    env["HERMES_TRADING_STATE_DIR"] = str(state)
    root = state / "raw" / "alpaca" / "captures"
    make_capture(root, "20261205T000000Z-a", "2026-11-28", "2027-01-04")
    _config(env, tmp_path, {"provider": "alpaca"})
    provider, why = build_calendar_provider(load_market_settings(env))
    assert why == "" and provider.coverage()[0] == date(2026, 11, 28)
    _config(env, tmp_path, {"provider": "alpaca", "capture": "20261205T000000Z-a"})
    assert build_calendar_provider(load_market_settings(env))[0].coverage()[1] == date(2027, 1, 4)
    _config(env, tmp_path, {"provider": "alpaca", "capture": str(root / "20261205T000000Z-a")})
    assert build_calendar_provider(load_market_settings(env))[0].coverage()[1] == date(2027, 1, 4)
    _config(env, tmp_path, {"provider": "fixture", "fixture": str(FIXTURE), "capture": "x"})
    with pytest.raises(MarketConfigError, match="only used with provider: alpaca"):
        load_market_settings(env)


def test_alpaca_provider_needs_no_credentials(env, tmp_path: Path, monkeypatch):
    for key in ("ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY", "APCA_API_KEY_ID", "APCA_API_SECRET_KEY"):
        monkeypatch.delenv(key, raising=False)
    cap = make_capture(tmp_path, "c", "2026-11-28", "2027-01-04")
    _config(env, tmp_path, {"provider": "alpaca", "capture": str(cap)})
    provider, _ = build_calendar_provider(load_market_settings(env))
    assert market_session(_at("2026-12-11T13:15:00-08:00"), provider).phase == "after_close"


def test_doctor_reports_coverage_source_and_capture_time(env, tmp_path: Path):
    cap = make_capture(tmp_path, "cap-1", "2026-11-28", "2027-01-04")
    provider = AlpacaCaptureCalendarProvider(cap, pick_latest=False)
    check = _alpaca_calendar_check(provider, "degraded", today=date(2026, 12, 11))
    assert check.status is Status.OK
    assert "cap-1" in check.detail and "2026-11-28..2027-01-04" in check.detail and "2026-12-01T14:00:05Z" in check.detail
    late = _alpaca_calendar_check(provider, "degraded", today=date(2026, 12, 31))
    assert late.status is Status.WARN and "newer capture" in late.detail


def test_doctor_warns_without_a_capture_and_errors_on_a_bad_one(env, tmp_path: Path):
    env["HERMES_TRADING_STATE_DIR"] = str(tmp_path / "state")
    _config(env, tmp_path, {"provider": "alpaca"})
    checks = {c.name: c for c in run_doctor(env).checks}
    assert checks["market_calendar"].status is Status.WARN
    cap = make_capture(tmp_path, "bad", "2026-11-28", "2027-01-04", tamper=True)
    _config(env, tmp_path, {"provider": "alpaca", "capture": str(cap)})
    checks = {c.name: c for c in run_doctor(env).checks}
    assert checks["market_calendar"].status is Status.ERROR


def test_older_capture_covers_a_late_run(tmp_path: Path):
    # Saturday's capture starts too late for Friday's lookups (7 days back); Friday's older one covers them.
    make_capture(tmp_path, "20261204T150000Z-old", "2026-11-27", "2027-01-03")
    make_capture(tmp_path, "20261212T150000Z-new", "2026-12-05", "2027-01-11")
    provider = AlpacaCaptureCalendarProvider(tmp_path, pick_latest=True)
    view = market_session(_at("2026-12-11T13:15:00-08:00"), provider)
    assert view.status == "ok" and view.phase == "after_close"
    assert "20261204T150000Z-old" in view.provider


def test_new_captures_reach_two_weeks_back():
    from hermes_trading_runtime.adapters.alpaca.capture import CaptureOptions

    assert CaptureOptions().calendar_days_back >= 14


def test_provider_name_returns_to_the_newest_capture_after_a_late_run(tmp_path: Path):
    make_capture(tmp_path, "20261204T150000Z-old", "2026-11-27", "2027-01-03")
    make_capture(tmp_path, "20261212T150000Z-new", "2026-12-05", "2027-01-11")
    provider = AlpacaCaptureCalendarProvider(tmp_path, pick_latest=True)
    assert "20261204T150000Z-old" in market_session(_at("2026-12-11T13:15:00-08:00"), provider).provider
    view = market_session(_at("2026-12-14T06:00:00-08:00"), provider)
    assert view.status == "ok" and "20261212T150000Z-new" in view.provider
    assert "20261204T150000Z-old" not in view.provider


def test_degraded_result_names_the_newest_capture_after_a_late_run(tmp_path: Path):
    make_capture(tmp_path, "20261204T150000Z-old", "2026-11-27", "2027-01-03")
    make_capture(tmp_path, "20261212T150000Z-new", "2026-12-05", "2027-01-11")
    provider = AlpacaCaptureCalendarProvider(tmp_path, pick_latest=True)
    assert "20261204T150000Z-old" in market_session(_at("2026-12-11T13:15:00-08:00"), provider).provider
    view = market_session(_at("2027-03-01T06:00:00-08:00"), provider)  # outside every capture
    assert view.status == "degraded" and "20261212T150000Z-new" in view.provider
