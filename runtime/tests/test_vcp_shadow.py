"""HERMES-07: shadow monitor sessions, evaluation records, outbox and local delivery.

The CTS judge is replaced by ``FakeEvaluator`` (test-only). These tests show
what is recorded around each crash point; they say nothing about whether a
VCP breakout is a good trade.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest

from hermes_trading_runtime.vcp.contract import Availability, Capability, CapabilityUnavailable
from hermes_trading_runtime.vcp.runner import (
    DECISION_BUDGET,
    LocalDelivery,
    ShadowRunner,
    SessionBusy,
    alert_event_id,
)
from hermes_trading_runtime.vcp.shadow_store import DuplicateSession, ShadowStore
from vcp_fakes import SLOT, Clock, FakeData, FakeEvaluator, bar, prior_weekdays, series, session, slots

DAY = date(2026, 12, 7)
TODAY = session(DAY)
PIN = "c" * 40
SIGNAL_START = TODAY.open + 2 * SLOT  # 09:40 bar
SIGNAL_CLOSE = SIGNAL_START + SLOT  # 09:45


def _available() -> Availability:
    return Availability(Capability.AVAILABLE, "test", cts_revision=PIN, pinned_revision=PIN)


def _calendar():
    days = [d for d in prior_weekdays(DAY, 26) if d != date(2026, 11, 26)]
    return [session(d, time(13, 0)) if d == date(2026, 11, 27) else session(d) for d in days] + [TODAY]


def _payload(clock: Clock):
    def make():
        now = clock.now
        bars = [bar(t) for s in _calendar() for t in slots(s)]
        return series(bars), now - timedelta(seconds=2), now - timedelta(seconds=1)
    return make


def _plan_files(tmp_path: Path) -> tuple[Path, Path]:
    planner = tmp_path / "planner.json"
    screener = tmp_path / "screener.json"
    planner.write_text(json.dumps({"decision_code": "ACTIONABLE_PREBREAKOUT", "symbol": "TEST",
                                   "levels": {"pivot": 100, "stop": 96, "max_entry": 102},
                                   "frozen_at": "2026-12-04T16:30:00-05:00"}))
    screener.write_text(json.dumps({"generated_at": "2026-12-04T16:10:00-05:00", "results": []}))
    return planner, screener


def _alert(now: datetime, **extra) -> dict:
    return {"status": "ALERT_READY", "mode": "live", "reason": "PIVOT_CROSS_CONFIRMED", "symbol": "TEST",
            "session": DAY.isoformat(), "signal_start": SIGNAL_START.isoformat(),
            "signal_close_at": SIGNAL_CLOSE.isoformat(), "as_of": now.isoformat(),
            "pivot": 100.0, "stop": 96.0, "max_entry": 102.0, **extra}


def _runner(tmp_path, results, clock, *, availability=None, on_call=None):
    store = ShadowStore(tmp_path / "state", now=clock)
    evaluator = FakeEvaluator(results=results, on_call=on_call, revision=PIN)
    runner = ShadowRunner(store=store, availability=availability or _available(), evaluator=evaluator,
                          data=FakeData(_payload(clock)), clock=clock, calendar=lambda: _calendar())
    return runner, store, evaluator


def _start(runner, tmp_path, **kw):
    planner, screener = _plan_files(tmp_path)
    return runner.start(symbol="TEST", session=TODAY, planner=planner, screener=screener, feed="iex",
                        adjustment="raw", levels={"pivot": "100", "stop": "96", "max_entry": "102",
                                                  "frozen_at": "2026-12-04T16:30:00-05:00"}, **kw)


# -- start / stop / duplicate start -----------------------------------------


@pytest.mark.parametrize("cap", [Capability.BLOCKED_UPSTREAM, Capability.UNPINNED, Capability.DISABLED,
                                 Capability.NOT_CONFIGURED])
def test_start_refuses_unless_available(tmp_path, cap):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, _ = _runner(tmp_path, [], clock, availability=Availability(cap, "why", None, PIN))
    with pytest.raises(CapabilityUnavailable, match=cap.value):
        _start(runner, tmp_path)
    assert store.sessions() == []


def test_start_records_frozen_plan_and_revision(tmp_path):
    clock = Clock(TODAY.open - timedelta(minutes=5))
    runner, store, _ = _runner(tmp_path, [], clock)
    sid = _start(runner, tmp_path)
    row = store.session(sid)
    for key in ("symbol", "session_date", "plan_id", "plan_hash", "cts_revision", "feed", "adjustment",
                "end_condition", "session_close"):
        assert row[key], key
    assert row["cts_revision"] == PIN
    assert row["state"] == "ACTIVE"
    # The plan is copied in: editing the user's file later does not move the levels.
    kept = Path(row["planner_path"])
    assert kept.is_file() and kept.read_bytes() == (tmp_path / "planner.json").read_bytes()
    (tmp_path / "planner.json").write_text("{}")
    assert kept.read_bytes() != b"{}"
    assert json.loads(row["levels_json"])["pivot"] == "100"


def test_second_start_for_the_same_symbol_and_session_is_refused(tmp_path):
    clock = Clock(TODAY.open - timedelta(minutes=5))
    runner, store, _ = _runner(tmp_path, [], clock)
    _start(runner, tmp_path)
    with pytest.raises(DuplicateSession):
        _start(runner, tmp_path)
    assert len(store.sessions()) == 1


def test_stop_ends_the_session_and_allows_a_new_one(tmp_path):
    clock = Clock(TODAY.open - timedelta(minutes=5))
    runner, store, _ = _runner(tmp_path, [], clock)
    sid = _start(runner, tmp_path)
    runner.stop(sid, "operator")
    assert store.session(sid)["state"] == "ENDED"
    assert store.session(sid)["end_reason"] == "operator"
    assert runner.poll_once(sid).skipped == "SESSION_ENDED"
    _start(runner, tmp_path)


def test_concurrent_poll_of_one_session_is_refused(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, _ = _runner(tmp_path, [{"status": "WAIT", "mode": "live"}], clock)
    sid = _start(runner, tmp_path)
    with runner.session_lock(sid):
        with pytest.raises(SessionBusy):
            runner.poll_once(sid)


# -- evaluation, budget and the outbox --------------------------------------


def test_alert_ready_is_saved_with_its_alert_in_one_record(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, ev = _runner(tmp_path, [_alert(SIGNAL_CLOSE + timedelta(seconds=19))], clock)
    sid = _start(runner, tmp_path)
    out = runner.poll_once(sid)
    assert out.status == "ALERT_READY" and out.event_id
    assert ev.calls[0]["mode"] == "live"
    assert ev.calls[0]["claim_dir"] is not None
    evals = store.evaluations(sid)
    assert len(evals) == 1 and evals[0]["notify_candidate"] == 1
    assert evals[0]["as_of"] and evals[0]["received_at"] and evals[0]["decided_at"]
    alerts = store.alerts()
    assert [a["state"] for a in alerts] == ["PENDING"]
    assert alerts[0]["event_id"] == alert_event_id("TEST", DAY.isoformat(), SIGNAL_START.isoformat())
    # Signal expires when the next bar closes.
    assert alerts[0]["deliver_by"] == (SIGNAL_CLOSE + SLOT).astimezone(timezone.utc).isoformat()
    # One alert per plan and session: the session ends.
    assert store.session(sid)["state"] == "ENDED"
    assert store.session(sid)["end_reason"] == "ALERT_ISSUED"


def test_decision_over_ninety_seconds_after_bar_close_is_not_an_alert(tmp_path):
    # The judge itself took long: decided_at is read after evaluation.
    start = SIGNAL_CLOSE + timedelta(seconds=60)
    clock = Clock(start)
    runner, store, _ = _runner(tmp_path, [_alert(start)], clock,
                               on_call=lambda: clock.advance(timedelta(seconds=40)))
    sid = _start(runner, tmp_path)
    out = runner.poll_once(sid)
    assert out.status == "STALE"
    ev = store.evaluations(sid)[0]
    assert ev["origin"] == "hermes_budget"
    assert ev["reason"] == "HERMES_DECISION_BUDGET_EXCEEDED"
    assert ev["decision_latency_seconds"] > DECISION_BUDGET.total_seconds()
    assert store.alerts() == []


def test_alert_at_exactly_ninety_seconds_passes(tmp_path):
    start = SIGNAL_CLOSE + DECISION_BUDGET
    runner, store, _ = _runner(tmp_path, [_alert(start)], Clock(start))
    sid = _start(runner, tmp_path)
    assert runner.poll_once(sid).status == "ALERT_READY"


def test_decision_after_the_next_bar_closed_is_expired(tmp_path):
    start = SIGNAL_CLOSE + SLOT + timedelta(seconds=1)
    runner, store, _ = _runner(tmp_path, [_alert(start)], Clock(start))
    sid = _start(runner, tmp_path)
    assert runner.poll_once(sid).status == "EXPIRED"
    assert store.alerts() == []


@pytest.mark.parametrize("status", ["CONFIRMED", "REPLAY_ELIGIBLE"])
def test_offline_statuses_never_reach_the_outbox(tmp_path, status):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, _ = _runner(tmp_path, [{"status": status, "mode": None}], clock)
    sid = _start(runner, tmp_path)
    runner.poll_once(sid)
    assert store.alerts() == []
    assert store.evaluations(sid)[0]["notify_candidate"] == 0


def test_wait_keeps_the_session_and_invalidated_ends_it(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, _ = _runner(tmp_path, [{"status": "WAIT", "mode": "live"},
                                          {"status": "INVALIDATED", "mode": "live"}], clock)
    sid = _start(runner, tmp_path)
    runner.poll_once(sid)
    assert store.session(sid)["state"] == "ACTIVE"
    runner.poll_once(sid)
    assert store.session(sid)["state"] == "ENDED"
    assert store.session(sid)["end_reason"] == "INVALIDATED"
    assert [e["seq"] for e in store.evaluations(sid)] == [1, 2]


def test_precheck_failure_is_recorded_without_calling_the_judge(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, ev = _runner(tmp_path, [], clock)
    runner.data = FakeData(lambda: (series([]), clock.now, clock.now))
    sid = _start(runner, tmp_path)
    out = runner.poll_once(sid)
    assert out.status == "DATA_INSUFFICIENT"
    assert ev.calls == []
    assert store.evaluations(sid)[0]["origin"] == "hermes_precheck"


def test_session_past_close_ends_without_evaluating(tmp_path):
    clock = Clock(TODAY.close + timedelta(minutes=1))
    runner, store, ev = _runner(tmp_path, [], clock)
    sid = _start(runner, tmp_path)
    assert runner.poll_once(sid).skipped == "SESSION_CLOSED"
    assert store.session(sid)["end_reason"] == "SESSION_CLOSED"
    assert ev.calls == []


# -- crash points ------------------------------------------------------------


class Boom(RuntimeError):
    pass


def test_crash_after_evaluate_before_save_leaves_no_record(tmp_path, monkeypatch):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, _ = _runner(tmp_path, [_alert(clock.now)], clock)
    sid = _start(runner, tmp_path)

    def crash(*a, **k):
        raise Boom()
    monkeypatch.setattr(store, "record_evaluation", crash)
    with pytest.raises(Boom):
        runner.poll_once(sid)
    assert store.evaluations(sid) == [] and store.alerts() == []


def test_duplicate_without_a_saved_alert_is_flagged_as_a_possible_loss(tmp_path):
    # After the crash above, CTS already claimed the alert: the next poll says
    # DUPLICATE. Hermes cannot resend it and records the suspected loss.
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=30))
    dup = _alert(clock.now, status="DUPLICATE", reason="ALERT_ALREADY_CLAIMED")
    runner, store, _ = _runner(tmp_path, [dup], clock)
    sid = _start(runner, tmp_path)
    out = runner.poll_once(sid)
    assert out.status == "DUPLICATE"
    ev = store.evaluations(sid)[0]
    assert ev["notify_candidate"] == 0
    assert "LOST_ALERT_SUSPECTED" in ev["note"]
    assert store.alerts() == []


def test_save_is_atomic_evaluation_and_alert_together(tmp_path, monkeypatch):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, _ = _runner(tmp_path, [_alert(clock.now)], clock)
    sid = _start(runner, tmp_path)
    real = store._insert_alert

    def crash(db, **kw):
        real(db, **kw)
        raise Boom()
    monkeypatch.setattr(store, "_insert_alert", crash)
    with pytest.raises(Boom):
        runner.poll_once(sid)
    assert store.evaluations(sid) == [] and store.alerts() == []


# -- delivery ------------------------------------------------------------------


def _saved_alert(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, _ = _runner(tmp_path, [_alert(clock.now)], clock)
    sid = _start(runner, tmp_path)
    runner.poll_once(sid)
    return runner, store, clock


def test_local_delivery_writes_once_and_records_the_attempt(tmp_path):
    runner, store, clock = _saved_alert(tmp_path)
    channel = LocalDelivery(tmp_path / "state")
    report = runner.deliver_pending(channel)
    assert report == {"delivered": 1, "expired": 0, "failed": 0, "skipped": 0}
    (alert,) = store.alerts()
    assert alert["state"] == "DELIVERED"
    path = tmp_path / "state" / "outbox" / "vcp" / f"{alert['event_id']}.json"
    data = json.loads(path.read_text())
    assert data["event_id"] == alert["event_id"] and data["order_submitted"] is False
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert [a["outcome"] for a in store.attempts(alert["event_id"])] == ["delivered"]
    assert runner.deliver_pending(channel) == {"delivered": 0, "expired": 0, "failed": 0, "skipped": 0}


def test_crash_after_write_before_mark_is_found_on_resume(tmp_path, monkeypatch):
    runner, store, clock = _saved_alert(tmp_path)
    channel = LocalDelivery(tmp_path / "state")
    monkeypatch.setattr(store, "mark_delivered", lambda *a, **k: (_ for _ in ()).throw(Boom()))
    with pytest.raises(Boom):
        runner.deliver_pending(channel)
    monkeypatch.undo()
    assert runner.deliver_pending(channel)["delivered"] == 1
    (alert,) = store.alerts()
    assert [a["outcome"] for a in store.attempts(alert["event_id"])][-1] == "already_present"
    assert len(list((tmp_path / "state" / "outbox" / "vcp").glob("*.json"))) == 1


def test_failed_delivery_stays_pending_and_is_retried_until_the_deadline(tmp_path):
    runner, store, clock = _saved_alert(tmp_path)

    class Broken:
        name = "broken"

        def deliver(self, event_id, payload):  # noqa: ANN001
            raise OSError("disk full")

    assert runner.deliver_pending(Broken())["failed"] == 1
    assert store.alerts()[0]["state"] == "PENDING"
    clock.advance(SLOT)  # past the next bar close
    assert runner.deliver_pending(LocalDelivery(tmp_path / "state"))["expired"] == 1
    (alert,) = store.alerts()
    assert alert["state"] == "EXPIRED"
    outcomes = [a["outcome"] for a in store.attempts(alert["event_id"])]
    assert outcomes == ["failed", "expired_before_attempt"]
    assert not (tmp_path / "state" / "outbox" / "vcp" / f"{alert['event_id']}.json").exists()


def test_resume_expires_old_alerts_and_never_revives_them(tmp_path):
    runner, store, clock = _saved_alert(tmp_path)
    clock.advance(timedelta(hours=2))  # process restarted much later
    fresh = ShadowStore(tmp_path / "state", now=clock)
    resumed = ShadowRunner(store=fresh, availability=_available(), evaluator=FakeEvaluator([]),
                           data=FakeData(_payload(clock)), clock=clock, calendar=_calendar)
    assert resumed.resume() == {"expired": 1}
    assert fresh.alerts()[0]["state"] == "EXPIRED"
    assert resumed.deliver_pending(LocalDelivery(tmp_path / "state"))["delivered"] == 0


def test_ack_after_delivery_only(tmp_path):
    runner, store, clock = _saved_alert(tmp_path)
    (alert,) = store.alerts()
    with pytest.raises(ValueError, match="PENDING"):
        store.ack(alert["event_id"], by="me")
    runner.deliver_pending(LocalDelivery(tmp_path / "state"))
    store.ack(alert["event_id"], by="me")
    assert store.alerts()[0]["state"] == "ACKED"


# -- storage hygiene ---------------------------------------------------------


def test_store_is_private_and_outside_the_profile(tmp_path):
    clock = Clock(TODAY.open)
    store = ShadowStore(tmp_path / "state", now=clock)
    assert oct(store.path.stat().st_mode & 0o777) == "0o600"
    assert store.path.parent == tmp_path / "state" / "vcp"
    with sqlite3.connect(store.path) as db:
        names = {r[0] for r in db.execute("select name from sqlite_master where type='table'")}
    assert {"sessions", "evaluations", "alerts", "delivery_attempts"} <= names


def test_shadow_modules_import_no_order_code():
    import hermes_trading_runtime.vcp as pkg

    root = Path(pkg.__file__).parent
    text = "\n".join(p.read_text() for p in root.glob("*.py"))
    for forbidden in ("TradingClient", "submit_order", "place_order", "OrderRequest", "cancel_order",
                      "adapters.alpaca"):
        assert forbidden not in text, forbidden


# -- review follow-ups: exception paths, labels, plan, revision, races -------


def test_fetch_error_is_recorded_and_the_judge_not_called(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, ev = _runner(tmp_path, [], clock)

    class Down:
        def fetch(self, **kw):  # noqa: ANN003
            raise ConnectionError("feed down")
    runner.data = Down()
    sid = _start(runner, tmp_path)
    assert runner.poll_once(sid).status == "DATA_ERROR"
    row = store.evaluations(sid)[0]
    assert (row["origin"], row["reason"]) == ("hermes_error", "ConnectionError")
    assert ev.calls == [] and store.session(sid)["state"] == "ACTIVE"


def test_judge_timeout_is_recorded_as_a_possible_loss(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, _ = _runner(tmp_path, [{"status": "CLI_TIMEOUT"}], clock)
    sid = _start(runner, tmp_path)
    assert runner.poll_once(sid).status == "CLI_TIMEOUT"
    assert "LOST_ALERT_SUSPECTED" in store.evaluations(sid)[0]["note"]
    assert store.alerts() == []


@pytest.mark.parametrize("bad", [
    {"status": "ALERT_READY", "mode": "live"},  # no signal times
    {"status": "ALERT_READY", "mode": "live", "signal_start": "nonsense", "signal_close_at": "x"},
])
def test_malformed_cts_result_is_recorded_not_raised(tmp_path, bad):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, _ = _runner(tmp_path, [bad], clock)
    sid = _start(runner, tmp_path)
    assert runner.poll_once(sid).status == "INVALID_OUTPUT"
    row = store.evaluations(sid)[0]
    assert row["origin"] == "hermes_error" and row["notify_candidate"] == 0 and row["cts_status"] == "ALERT_READY"
    assert store.alerts() == []


def test_duplicate_after_hermes_held_the_alert_back_is_not_called_a_crash(tmp_path):
    start = SIGNAL_CLOSE + timedelta(seconds=95)
    clock = Clock(start)
    dup = _alert(start, status="DUPLICATE", reason="ALERT_ALREADY_CLAIMED")
    runner, store, _ = _runner(tmp_path, [_alert(start), {**dup, "mode": "live"}], clock)
    sid = _start(runner, tmp_path)
    assert runner.poll_once(sid).status == "STALE"
    runner.poll_once(sid)
    first, second = store.evaluations(sid)
    assert first["cts_status"] == "ALERT_READY" and first["status"] == "STALE"
    assert "LOST_ALERT_SUSPECTED" not in (second["note"] or "")
    assert "held back" in second["note"]


def test_cts_levels_that_differ_from_the_frozen_plan_raise_no_alert(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, _ = _runner(tmp_path, [_alert(clock.now, pivot=99.5)], clock)
    sid = _start(runner, tmp_path)
    assert runner.poll_once(sid).status == "PLAN_MISMATCH"
    assert store.alerts() == []
    assert store.session(sid)["end_reason"] == "PLAN_MISMATCH"


def test_cts_revision_change_mid_session_stops_the_session(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, ev = _runner(tmp_path, [_alert(clock.now)], clock)
    sid = _start(runner, tmp_path)
    runner.recheck = lambda: Availability(Capability.AVAILABLE, "pulled", cts_revision="d" * 40, pinned_revision="d" * 40)
    assert runner.poll_once(sid).status == "CTS_REVISION_CHANGED"
    assert ev.calls == [] and store.session(sid)["state"] == "ENDED"


def test_capability_lost_mid_session_stops_the_session(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, ev = _runner(tmp_path, [], clock)
    sid = _start(runner, tmp_path)
    runner.recheck = lambda: Availability(Capability.UNPINNED, "dirty", PIN, PIN)
    assert runner.poll_once(sid).status == "CAPABILITY_UNAVAILABLE"
    assert ev.calls == []
    assert store.session(sid)["state"] == "ENDED"


def test_a_check_that_could_not_run_does_not_end_the_session(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, ev = _runner(tmp_path, [{"status": "WAIT", "mode": "live"}], clock)
    sid = _start(runner, tmp_path)
    flaky = [Availability(Capability.UNPINNED, "git timed out", PIN, PIN, transient=True), _available()]
    runner.recheck = lambda: flaky.pop(0)
    assert runner.poll_once(sid).status == "CAPABILITY_UNAVAILABLE"
    assert store.session(sid)["state"] == "ACTIVE"
    assert runner.poll_once(sid).status == "WAIT"


def test_judge_raising_is_recorded(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, ev = _runner(tmp_path, [], clock)

    def boom(*a, **k):
        raise FileNotFoundError("cli gone")
    runner.evaluator.evaluate = boom
    sid = _start(runner, tmp_path)
    assert runner.poll_once(sid).status == "CLI_ERROR"
    row = store.evaluations(sid)[0]
    assert row["origin"] == "hermes_error" and "claim state unknown" in row["note"]


def test_broken_close_time_keeps_signal_start_for_the_duplicate_label(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    broken = _alert(clock.now, signal_close_at="garbage")
    dup = _alert(clock.now, status="DUPLICATE", reason="ALERT_ALREADY_CLAIMED")
    runner, store, _ = _runner(tmp_path, [broken, dup], clock)
    sid = _start(runner, tmp_path)
    assert runner.poll_once(sid).status == "INVALID_OUTPUT"
    runner.poll_once(sid)
    first, second = store.evaluations(sid)
    assert first["signal_start"] == SIGNAL_START.isoformat()
    assert "held back" in second["note"]


def test_terminal_verdict_with_garbled_times_still_ends_the_session(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, _ = _runner(tmp_path, [{"status": "SKIP", "mode": "live", "signal_start": "x"}], clock)
    sid = _start(runner, tmp_path)
    runner.poll_once(sid)
    assert store.session(sid)["end_reason"] == "SKIP"


def test_stop_during_a_poll_raises_no_alert(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    holder = {}
    runner, store, _ = _runner(tmp_path, [_alert(clock.now)], clock,
                               on_call=lambda: store.end_session(holder["sid"], "operator"))
    holder["sid"] = sid = _start(runner, tmp_path)
    out = runner.poll_once(sid)
    assert out.event_id is None and out.status == "SESSION_ENDED_DURING_POLL"
    assert store.alerts() == []
    row = store.evaluations(sid)[0]
    assert row["notify_candidate"] == 0 and "SESSION_ENDED_DURING_POLL" in row["note"]


def test_fatal_precheck_ends_the_session(tmp_path):
    clock = Clock(SIGNAL_CLOSE + timedelta(seconds=20))
    runner, store, _ = _runner(tmp_path, [], clock)
    runner.data = FakeData(lambda: (series([], feed="sip"), clock.now, clock.now))
    sid = _start(runner, tmp_path)
    assert runner.poll_once(sid).status == "INVALID"
    assert store.session(sid)["end_reason"] == "INVALID:FEED_MISMATCH"


def test_partial_outbox_file_is_not_taken_as_delivered(tmp_path):
    runner, store, clock = _saved_alert(tmp_path)
    (alert,) = store.alerts()
    outbox = tmp_path / "state" / "outbox" / "vcp"
    outbox.mkdir(parents=True)
    (outbox / f"{alert['event_id']}.json").write_text("{\"trunc")
    report = runner.deliver_pending(LocalDelivery(tmp_path / "state"))
    assert report["failed"] == 1 and store.alerts()[0]["state"] == "PENDING"
    assert "different content" in store.attempts(alert["event_id"])[0]["detail"]


def test_two_deliver_runs_do_not_crash_on_the_same_alert(tmp_path):
    runner, store, clock = _saved_alert(tmp_path)
    channel = LocalDelivery(tmp_path / "state")
    other = ShadowStore(tmp_path / "state", now=clock)
    real = channel.deliver

    def deliver_and_race(event_id, payload):  # noqa: ANN001
        out = real(event_id, payload)
        other.mark_delivered(event_id, "local", out)  # the other run wins the mark
        return out
    channel.deliver = deliver_and_race
    report = runner.deliver_pending(channel)
    assert report["skipped"] == 1 and store.alerts()[0]["state"] == "DELIVERED"


def test_planner_copy_is_verified_on_reuse(tmp_path):
    clock = Clock(TODAY.open - timedelta(minutes=5))
    runner, store, _ = _runner(tmp_path, [], clock)
    sid = _start(runner, tmp_path)
    kept = Path(store.session(sid)["planner_path"])
    runner.stop(sid)
    os.chmod(kept, 0o600)
    kept.write_text("{}")
    with pytest.raises(ValueError, match="hash"):
        _start(runner, tmp_path)
