"""HERMES-09b: order status, partial fills, cancels and REST reconciliation.

All broker state comes from ``FakePaperBroker`` (in memory) and the order
fixtures. Nothing here reaches Alpaca.
"""
from __future__ import annotations

import sqlite3
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from execution_fakes import ACCOUNT_ID, NOW, SendFailed, FakeOrderSender, context, request, write_policy
from paper_fakes import FakePaperBroker, fill, order_fixture

from hermes_trading_runtime.execution.entry import EntryRefused, prepare_entry, send_prepared
from hermes_trading_runtime.execution.ledger import ExecutionLedger, LedgerError
from hermes_trading_runtime.execution.lifecycle import (
    LifecycleError,
    cancel_intent,
    resolve_conflict,
    reconcile_intents,
    resolve_not_found,
)
from hermes_trading_runtime.execution.policy import EXECUTION_DIR_ENV, load_execution_policy

NEXT_DAY = NOW + timedelta(days=4)  # old enough for NOT_FOUND
RESERVED = Decimal("1001.0")  # 10 x 100.10


@pytest.fixture
def exec_dir(tmp_path):
    return tmp_path / "exec"


@pytest.fixture
def policy(env, exec_dir):
    write_policy(exec_dir)
    return load_execution_policy({**env, EXECUTION_DIR_ENV: str(exec_dir)}).policy


@pytest.fixture
def ledger(exec_dir, policy):
    with ExecutionLedger.open_writer(exec_dir, policy) as led:
        yield led


@pytest.fixture
def broker():
    return FakePaperBroker()


def _sent(ledger, policy, broker, mode="accept", req=None):
    broker.submit_mode = mode
    intent = prepare_entry(ledger, policy, req or request(), context(), now=NOW)
    return send_prepared(ledger, policy, intent["intent_id"], broker, context(), now=NOW)


def _kinds(ledger, intent_id):
    return [e["kind"] for e in ledger.events(intent_id)]


# --- timeout: SUBMIT_UNKNOWN, never resent, resolved from broker state ---------


def test_a_timeout_after_the_broker_accepted_is_resolved_by_lookup(ledger, policy, broker):
    intent = _sent(ledger, policy, broker, "accept_then_timeout")
    assert intent["status"] == "SUBMIT_UNKNOWN"
    report = reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=1))
    row = ledger.intent(intent["intent_id"])
    assert row["status"] == "SUBMITTED"
    assert row["broker_order_id"] == next(iter(broker.orders))
    assert report.outcomes[0].action == "updated"
    assert len(broker.submitted) == 1  # looked up, never resent
    assert "submit" not in broker.calls[1:]


def test_a_timeout_is_never_resent_under_the_same_or_a_new_id(ledger, policy, broker):
    intent = _sent(ledger, policy, broker, "timeout_before_accept")
    with pytest.raises(EntryRefused, match="SUBMIT_UNKNOWN"):
        send_prepared(ledger, policy, intent["intent_id"], broker, context(), now=NOW)
    with pytest.raises(EntryRefused) as exc:  # a new intent (new client_order_id) for the same symbol
        prepare_entry(ledger, policy, request(request_id="req-2"), context(), now=NOW)
    assert "active intent" in " | ".join(exc.value.reasons)
    reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=1))
    assert len(broker.submitted) == 1


def test_a_crash_while_submitting_is_resolved_from_the_broker(ledger, policy, broker):
    class Crash(BaseException):
        pass

    class CrashingBroker(FakePaperBroker):
        def submit_order(self, order):  # noqa: ANN001
            super().submit_order(order)
            raise Crash

    crashing = CrashingBroker()
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    with pytest.raises(Crash):
        send_prepared(ledger, policy, intent["intent_id"], crashing, context(), now=NOW)
    assert ledger.intent(intent["intent_id"])["status"] == "SUBMITTING"
    reconcile_intents(ledger, crashing, now=NOW + timedelta(minutes=1))
    assert ledger.intent(intent["intent_id"])["status"] == "SUBMITTED"
    assert len(crashing.submitted) == 1


# --- 404: an observation, never a conclusion ------------------------------------


def test_a_404_changes_nothing_and_keeps_the_reservation(ledger, policy, broker):
    intent = _sent(ledger, policy, broker, "timeout_before_accept")
    report = reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=1))
    row = ledger.intent(intent["intent_id"])
    assert row["status"] == "SUBMIT_UNKNOWN"
    assert ledger.reserved_notional() == RESERVED
    assert report.outcomes[0].action == "not_found"
    assert "not_found_observation" in _kinds(ledger, intent["intent_id"])
    assert not report.orders_clean


def test_a_lagging_404_then_the_order(ledger, policy, broker):
    intent = _sent(ledger, policy, broker, "accept_then_timeout")
    broker.lookup_404s = 1
    reconcile_intents(ledger, broker, now=NOW + timedelta(seconds=5))
    assert ledger.intent(intent["intent_id"])["status"] == "SUBMIT_UNKNOWN"
    reconcile_intents(ledger, broker, now=NOW + timedelta(seconds=30))
    assert ledger.intent(intent["intent_id"])["status"] == "SUBMITTED"


def test_a_404_for_a_known_broker_id_is_recorded_not_concluded(ledger, policy, broker):
    intent = _sent(ledger, policy, broker)
    broker.orders.clear()
    report = reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=1))
    assert ledger.intent(intent["intent_id"])["status"] == "SUBMITTED"
    assert "lookup_not_found" in _kinds(ledger, intent["intent_id"])
    assert report.outcomes[0].action == "not_found"


def test_not_found_needs_the_day_to_have_ended(ledger, policy, broker):
    intent = _sent(ledger, policy, broker, "timeout_before_accept")
    with pytest.raises(LifecycleError, match="needs 4 days"):
        resolve_not_found(ledger, broker, policy, intent["intent_id"], by="operator-a", reason="r",
                          now=NOW + timedelta(hours=2))
    assert ledger.intent(intent["intent_id"])["status"] == "SUBMIT_UNKNOWN"
    assert "not_found_refused" in _kinds(ledger, intent["intent_id"])
    assert "by_client" not in " ".join(broker.calls)  # nothing was asked before the day ended


def test_not_found_needs_a_complete_listing(ledger, policy, broker):
    intent = _sent(ledger, policy, broker, "timeout_before_accept")
    broker.listing_down = True
    with pytest.raises(LifecycleError, match="listing"):
        resolve_not_found(ledger, broker, policy, intent["intent_id"], by="operator-a", reason="r", now=NEXT_DAY)
    assert ledger.intent(intent["intent_id"])["status"] == "SUBMIT_UNKNOWN"


def test_not_found_needs_the_lookup_to_answer(ledger, policy, broker):
    intent = _sent(ledger, policy, broker, "timeout_before_accept")
    broker.lookup_down = True
    with pytest.raises(LifecycleError, match="nothing is concluded"):
        resolve_not_found(ledger, broker, policy, intent["intent_id"], by="operator-a", reason="r", now=NEXT_DAY)


def test_not_found_is_refused_when_the_order_turns_up(ledger, policy, broker):
    intent = _sent(ledger, policy, broker, "accept_then_timeout")
    broker.lookup_404s = 1  # the lookup says 404, the listing has it
    with pytest.raises(LifecycleError, match="listing has the order"):
        resolve_not_found(ledger, broker, policy, intent["intent_id"], by="operator-a", reason="r", now=NEXT_DAY)
    assert ledger.intent(intent["intent_id"])["status"] == "SUBMITTED"


def test_not_found_with_all_evidence_releases_the_reservation(ledger, policy, broker):
    intent = _sent(ledger, policy, broker, "timeout_before_accept")
    result = resolve_not_found(ledger, broker, policy, intent["intent_id"], by="operator-a",
                               reason="checked the Paper dashboard", now=NEXT_DAY)
    assert result["status"] == "NOT_FOUND"
    assert ledger.reserved_notional() == 0
    assert len(broker.submitted) == 1
    with pytest.raises(EntryRefused, match="NOT_FOUND"):
        send_prepared(ledger, policy, intent["intent_id"], broker, context(), now=NEXT_DAY)


@pytest.mark.parametrize(("by", "reason", "match"), [("intruder", "r", "not an authorized operator"),
                                                     ("operator-a", " ", "reason")])
def test_not_found_needs_an_operator_and_a_reason(ledger, policy, broker, by, reason, match):
    intent = _sent(ledger, policy, broker, "timeout_before_accept")
    with pytest.raises(LifecycleError, match=match):
        resolve_not_found(ledger, broker, policy, intent["intent_id"], by=by, reason=reason, now=NEXT_DAY)


def test_a_resurfaced_not_found_order_is_reported(ledger, policy, broker):
    intent = _sent(ledger, policy, broker, "timeout_before_accept")
    resolve_not_found(ledger, broker, policy, intent["intent_id"], by="operator-a", reason="r", now=NEXT_DAY)
    broker.add_order(order_fixture(client_order_id=intent["client_order_id"]))  # submitted 4 days ago
    report = reconcile_intents(ledger, broker, now=NEXT_DAY + timedelta(days=30))  # far outside the listing window
    assert [o.client_order_id for o in report.resurfaced_orders] == [intent["client_order_id"]]
    assert not report.orders_clean


# --- partial fills ------------------------------------------------------------------


def test_partial_fills_then_filled(ledger, policy, broker):
    intent = _sent(ledger, policy, broker)
    broker_id = ledger.intent(intent["intent_id"])["broker_order_id"]
    broker.orders[broker_id] = fill(broker.orders[broker_id], "4")
    reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=1))
    row = ledger.intent(intent["intent_id"])
    assert (row["status"], row["filled_qty"]) == ("PARTIALLY_FILLED", "4")
    assert ledger.reserved_notional() == RESERVED  # the whole reservation stays while working

    broker.orders[broker_id] = fill(broker.orders[broker_id], "7", "100.06")
    reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=2))
    row = ledger.intent(intent["intent_id"])
    assert (row["status"], row["filled_qty"], row["filled_avg_price"]) == ("PARTIALLY_FILLED", "7", "100.06")

    report = reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=3))
    assert report.outcomes[0].action == "unchanged"

    broker.orders[broker_id] = fill(broker.orders[broker_id], "10", "100.07")
    reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=4))
    row = ledger.intent(intent["intent_id"])
    assert (row["status"], row["filled_qty"]) == ("FILLED", "10")
    assert ledger.reserved_notional() == 0
    assert _kinds(ledger, intent["intent_id"]).count("broker_state") == 3


def test_the_partially_filled_fixture(ledger, policy, broker):
    intent = _sent(ledger, policy, broker)
    broker_id = ledger.intent(intent["intent_id"])["broker_order_id"]
    payload = order_fixture("order_partially_filled", id=broker_id, client_order_id=intent["client_order_id"])
    broker.orders[broker_id] = payload
    reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=1))
    row = ledger.intent(intent["intent_id"])
    assert (row["status"], row["filled_qty"], row["filled_avg_price"]) == ("PARTIALLY_FILLED", "4", "100.05")


def test_pending_cancel_after_a_partial_fill_stays_partially_filled(ledger, policy, broker):
    intent = _sent(ledger, policy, broker)
    broker_id = ledger.intent(intent["intent_id"])["broker_order_id"]
    broker.orders[broker_id] = {**fill(broker.orders[broker_id], "4"), "status": "pending_cancel"}
    reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=1))
    assert ledger.intent(intent["intent_id"])["status"] == "PARTIALLY_FILLED"


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"qty": "11"}, "quantity"),
        ({"symbol": "MSFT"}, "symbol"),
        ({"limit_price": "101"}, "limit_price"),
        ({"side": "sell"}, "side"),
        ({"time_in_force": "gtc"}, "time_in_force"),
        ({"status": "replaced"}, "never replaces"),
        ({"status": "filled", "filled_qty": "9"}, "filled_qty 9"),
        ({"status": "partially_filled", "filled_qty": "12"}, "outside"),
    ],
)
def test_a_broker_order_that_does_not_match_is_a_conflict(ledger, policy, broker, change, why):
    intent = _sent(ledger, policy, broker)
    broker_id = ledger.intent(intent["intent_id"])["broker_order_id"]
    broker.orders[broker_id].update(change)
    report = reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=1))
    row = ledger.intent(intent["intent_id"])
    assert row["status"] == "CONFLICT"
    assert why in report.outcomes[0].detail
    assert ledger.reserved_notional() == RESERVED  # kept, symbol blocked, until a person looks
    report = reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=2))
    assert report.outcomes == []  # CONFLICT is not followed automatically


def test_a_fill_that_goes_down_is_a_conflict(ledger, policy, broker):
    intent = _sent(ledger, policy, broker)
    broker_id = ledger.intent(intent["intent_id"])["broker_order_id"]
    broker.orders[broker_id] = fill(broker.orders[broker_id], "5")
    reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=1))
    broker.orders[broker_id] = fill(broker.orders[broker_id], "3")
    report = reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=2))
    assert ledger.intent(intent["intent_id"])["status"] == "CONFLICT"
    assert "went down" in report.outcomes[0].detail
    assert ledger.intent(intent["intent_id"])["filled_qty"] == "5"


def test_an_unknown_broker_status_is_not_guessed(ledger, policy, broker):
    intent = _sent(ledger, policy, broker)
    broker_id = ledger.intent(intent["intent_id"])["broker_order_id"]
    broker.orders[broker_id]["status"] = "some_new_status"
    report = reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=1))
    assert ledger.intent(intent["intent_id"])["status"] == "SUBMITTED"
    assert report.outcomes[0].action == "unexpected_status"


@pytest.mark.parametrize(("fixture", "status"), [("order_filled", "FILLED"), ("order_expired", "EXPIRED"),
                                                 ("order_canceled_after_partial", "CANCELED")])
def test_final_broker_states_release_the_reservation(ledger, policy, broker, fixture, status):
    intent = _sent(ledger, policy, broker)
    broker_id = ledger.intent(intent["intent_id"])["broker_order_id"]
    broker.orders[broker_id] = order_fixture(fixture, id=broker_id, client_order_id=intent["client_order_id"])
    reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=10))
    assert ledger.intent(intent["intent_id"])["status"] == status
    assert ledger.reserved_notional() == 0


# --- cancel ------------------------------------------------------------------------


def test_cancel_is_recorded_before_the_delete_and_settled_by_reconcile(ledger, policy, broker):
    intent = _sent(ledger, policy, broker)
    broker_id = ledger.intent(intent["intent_id"])["broker_order_id"]
    seen = []

    class Watching(FakePaperBroker):
        def cancel_order(self, oid):  # noqa: ANN001
            conn = sqlite3.connect(ledger.path)
            seen.append([r[0] for r in conn.execute(
                "SELECT kind FROM intent_events WHERE intent_id = ? ORDER BY event_id", (intent["intent_id"],))])
            conn.close()
            return super().cancel_order(oid)

    watching = Watching()
    watching.orders = broker.orders
    answer = cancel_intent(ledger, watching, policy, intent["intent_id"], by="operator-a", now=NOW + timedelta(minutes=1))
    assert answer.outcome == "accepted"
    assert seen[0][-1] == "cancel_requested"
    assert ledger.intent(intent["intent_id"])["status"] == "SUBMITTED"  # not until the broker says so
    watching.orders[broker_id]["status"] = "canceled"
    reconcile_intents(ledger, watching, now=NOW + timedelta(minutes=2))
    assert ledger.intent(intent["intent_id"])["status"] == "CANCELED"
    assert ledger.reserved_notional() == 0


def test_cancel_after_a_partial_fill_keeps_the_fill(ledger, policy, broker):
    intent = _sent(ledger, policy, broker)
    broker_id = ledger.intent(intent["intent_id"])["broker_order_id"]
    broker.orders[broker_id] = fill(broker.orders[broker_id], "4")
    reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=1))
    cancel_intent(ledger, broker, policy, intent["intent_id"], by="operator-a", now=NOW + timedelta(minutes=2))
    broker.orders[broker_id]["status"] = "canceled"
    reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=3))
    row = ledger.intent(intent["intent_id"])
    assert (row["status"], row["filled_qty"]) == ("CANCELED", "4")


def test_a_fill_that_wins_the_cancel_race_is_filled(ledger, policy, broker):
    intent = _sent(ledger, policy, broker)
    broker_id = ledger.intent(intent["intent_id"])["broker_order_id"]
    broker.cancel_mode = "not_cancelable"
    broker.orders[broker_id] = fill(broker.orders[broker_id], "10")
    answer = cancel_intent(ledger, broker, policy, intent["intent_id"], by="operator-a", now=NOW + timedelta(minutes=1))
    assert answer.outcome == "not_cancelable"
    reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=2))
    assert ledger.intent(intent["intent_id"])["status"] == "FILLED"


def test_a_lost_cancel_answer_is_recorded_and_not_retried(ledger, policy, broker):
    intent = _sent(ledger, policy, broker)
    broker.cancel_mode = "lost"
    assert cancel_intent(ledger, broker, policy, intent["intent_id"], by="operator-a", now=NOW) is None
    assert _kinds(ledger, intent["intent_id"])[-1] == "cancel_unknown"
    assert len(broker.cancels) == 1


def test_cancel_refuses_an_unknown_submission_and_strangers(ledger, policy, broker):
    unknown = _sent(ledger, policy, broker, "timeout_before_accept")
    with pytest.raises(LifecycleError, match="Reconcile"):
        cancel_intent(ledger, broker, policy, unknown["intent_id"], by="operator-a", now=NOW)
    with pytest.raises(LifecycleError, match="not an authorized operator"):
        cancel_intent(ledger, broker, policy, unknown["intent_id"], by="someone", now=NOW)
    assert broker.cancels == []


# --- reconciliation after a disconnect --------------------------------------------


def test_reconcile_after_a_disconnect_records_failures_and_changes_nothing(ledger, policy, broker):
    intent = _sent(ledger, policy, broker)
    broker.lookup_down = True
    broker.listing_down = True
    report = reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=1))
    assert ledger.intent(intent["intent_id"])["status"] == "SUBMITTED"
    assert report.outcomes[0].action == "lookup_failed"
    assert report.listing_error.startswith("incomplete_listing")
    assert not report.orders_clean
    broker.lookup_down = broker.listing_down = False
    broker.orders[ledger.intent(intent["intent_id"])["broker_order_id"]] = fill(
        broker.orders[ledger.intent(intent["intent_id"])["broker_order_id"]], "10")
    report = reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=5))
    assert ledger.intent(intent["intent_id"])["status"] == "FILLED"
    assert report.orders_clean


def test_reconcile_reports_orders_the_ledger_does_not_know(ledger, policy, broker):
    _sent(ledger, policy, broker)
    broker.add_order(order_fixture(id="00000000-0000-4000-8000-0000000000aa", client_order_id="hte-unknown"))
    broker.add_order(order_fixture(id="00000000-0000-4000-8000-0000000000bb", client_order_id="manual-1"))
    broker.add_order(order_fixture("order_filled", id="00000000-0000-4000-8000-0000000000cc",
                                   client_order_id="manual-2"))
    report = reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=1))
    assert [o.client_order_id for o in report.unledgered_orders] == ["hte-unknown"]
    assert [o.client_order_id for o in report.foreign_open_orders] == ["manual-1"]  # filled manual-2 is not open
    assert not report.orders_clean


def test_reconcile_with_nothing_open_is_clean(ledger, policy, broker):
    report = reconcile_intents(ledger, broker, now=NOW)
    assert report.outcomes == [] and report.orders_clean


def test_reconcile_never_sends(ledger, policy, broker):
    _sent(ledger, policy, broker, "timeout_before_accept")
    _ = [reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=i)) for i in range(3)]
    assert broker.calls.count("submit") == 1


# --- ledger schema 2 ------------------------------------------------------------------


def test_the_broker_order_id_never_changes(ledger, policy, broker):
    intent = _sent(ledger, policy, broker)
    with pytest.raises(sqlite3.IntegrityError, match="broker order id never changes"):
        with ledger.tx() as db:
            db.execute("UPDATE intents SET broker_order_id = 'x' WHERE intent_id = ?", (intent["intent_id"],))


def test_final_states_have_no_way_out(ledger, policy, broker):
    intent = _sent(ledger, policy, broker, "timeout_before_accept")
    resolve_not_found(ledger, broker, policy, intent["intent_id"], by="operator-a", reason="r", now=NEXT_DAY)
    with pytest.raises(LedgerError):
        with ledger.tx() as db:
            ledger.move(db, intent["intent_id"], "SUBMITTED", NEXT_DAY, "x", None)
    with pytest.raises(sqlite3.IntegrityError, match="transition not allowed"):
        with ledger.tx() as db:
            db.execute("UPDATE intents SET status = 'SUBMITTED' WHERE intent_id = ?", (intent["intent_id"],))


def test_a_schema_1_ledger_is_migrated(exec_dir, policy):
    sql = (Path(__file__).parent / "fixtures" / "execution" / "ledger_schema_v1.sql").read_text()
    exec_dir.mkdir(parents=True, exist_ok=True)
    path = exec_dir / "ledger.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript(sql)
    conn.execute("PRAGMA user_version = 1")
    conn.execute("INSERT INTO binding VALUES (1, 'alpaca', 'paper', ?, 'alpaca-paper-main', 'manual_swing', 'z')",
                 (ACCOUNT_ID,))
    row = ("int-1", "hte-1", "req-1", "alpaca", "paper", ACCOUNT_ID, "manual_swing", "AAPL", "buy", "limit", "day",
           "10", "100.10", "1001.0", None, "operator-a", "2026-12-07T14:59:00Z", "sha", "2026-12-07T15:00:00Z",
           "2026-12-07", "PREPARED", "2026-12-07T15:00:00Z", None, None)
    conn.execute(f"INSERT INTO intents VALUES ({', '.join('?' * len(row))})", row)
    conn.execute("UPDATE intents SET status = 'SUBMITTING' WHERE intent_id = 'int-1'")
    conn.execute("UPDATE intents SET status = 'SUBMIT_UNKNOWN', detail = 'ReadTimeout' WHERE intent_id = 'int-1'")
    conn.execute("INSERT INTO intent_events (intent_id, at, kind, from_status, to_status, detail) "
                 "VALUES ('int-1', 'z', 'send_failed', 'SUBMITTING', 'SUBMIT_UNKNOWN', '\"ReadTimeout\"')")
    conn.commit()
    conn.close()
    path.chmod(0o600)

    with ExecutionLedger.open_writer(exec_dir, policy) as led:
        assert led.conn.execute("PRAGMA user_version").fetchone()[0] == 3
        migrated = led.intent("int-1")
        assert migrated["status"] == "SUBMIT_UNKNOWN"
        assert migrated["detail"] == "ReadTimeout"
        assert migrated["filled_qty"] == "0"
        assert migrated["purpose"] == "entry" and migrated["exit_reason"] is None
        assert [e["kind"] for e in led.events("int-1")] == ["send_failed"]
        assert led.reserved_notional() == RESERVED
        with pytest.raises(sqlite3.IntegrityError, match="intents are kept"):
            with led.tx() as db:
                db.execute("DELETE FROM intents")
        with led.tx() as db:  # a schema 2 transition now works
            led.move(db, "int-1", "SUBMITTED", NOW, "broker_state", None, broker_order_id="b-1")
        assert led.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with ExecutionLedger.open_writer(exec_dir, policy) as led:  # a second open does not migrate again
        assert led.intent("int-1")["status"] == "SUBMITTED"


def test_09a_fake_sender_still_works_with_schema_2(ledger, policy):
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    result = send_prepared(ledger, policy, intent["intent_id"], FakeOrderSender(), context(), now=NOW)
    assert result["status"] == "SUBMITTED"
    assert result["filled_qty"] == "0"


# --- review follow-ups --------------------------------------------------------------


@pytest.mark.parametrize("age", [timedelta(minutes=15), timedelta(days=1), timedelta(days=3, hours=23)])
def test_not_found_is_refused_before_four_days(ledger, policy, broker, age):
    # e.g. a POST that timed out at 23:50 New York: the next calendar day is not enough
    late = NOW.replace(hour=4, minute=50)  # 23:50 New York the night before NOW
    broker.submit_mode = "timeout_before_accept"
    req = request()
    ctx = context()
    from dataclasses import replace as _replace

    ctx = _replace(ctx, quote=_replace(ctx.quote, as_of=late), account=_replace(ctx.account, observed_at=late),
                   reconciliation=_replace(ctx.reconciliation, checked_at=late))
    auth = _replace(req.authorization, authorized_at=late)
    req = _replace(req, authorization=auth)
    ctx = _replace(ctx, discipline_gate={**ctx.discipline_gate, "generated_at": late.isoformat(), "as_of": late.isoformat()},
                   circuit_breaker={**ctx.circuit_breaker, "generated_at": late.isoformat(), "as_of_date": "2026-12-06"})
    intent = prepare_entry(ledger, policy, req, ctx, now=late)
    send_prepared(ledger, policy, intent["intent_id"], broker, ctx, now=late)
    with pytest.raises(LifecycleError, match="needs 4 days"):
        resolve_not_found(ledger, broker, policy, intent["intent_id"], by="operator-a", reason="r", now=late + age)
    assert ledger.intent(intent["intent_id"])["status"] == "SUBMIT_UNKNOWN"


def test_a_403_at_send_is_checked_again_by_reconcile(ledger, policy, broker):
    from hermes_trading_runtime.execution.broker import OrderRejected

    class GatewayForbidden(FakePaperBroker):
        def submit_order(self, order):  # noqa: ANN001 - the broker took it, the answer said 403
            super().submit_order(order)
            raise OrderRejected(403, "forbidden")

    gw = GatewayForbidden()
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    result = send_prepared(ledger, policy, intent["intent_id"], gw, context(), now=NOW)
    assert result["status"] == "REJECTED"
    report = reconcile_intents(ledger, gw, now=NOW + timedelta(minutes=1))
    assert [o.client_order_id for o in report.resurfaced_orders] == [intent["client_order_id"]]
    assert not report.orders_clean


def test_an_abandoned_intent_with_a_broker_order_is_reported(ledger, policy, broker):
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    ledger.abandon(intent["intent_id"], by="operator-a", reason="x", now=NOW)
    broker.add_order(order_fixture(client_order_id=intent["client_order_id"]))
    report = reconcile_intents(ledger, broker, now=NOW + timedelta(hours=2))
    assert [o.client_order_id for o in report.resurfaced_orders] == [intent["client_order_id"]]


def test_the_listing_always_reaches_a_day_back(ledger, policy, broker):
    seen = {}

    class Recording(FakePaperBroker):
        def list_orders(self, *, after, until):  # noqa: ANN001
            seen["after"] = after
            return super().list_orders(after=after, until=until)

    reconcile_intents(ledger, Recording(), now=NOW)
    assert seen["after"] <= NOW - timedelta(days=1)


def _conflicted(ledger, policy, broker):
    intent = _sent(ledger, policy, broker)
    broker_id = ledger.intent(intent["intent_id"])["broker_order_id"]
    broker.orders[broker_id]["qty"] = "11"
    reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=1))
    assert ledger.intent(intent["intent_id"])["status"] == "CONFLICT"
    return intent, broker_id


def test_a_conflict_is_resolved_by_an_operator_once_the_order_is_final(ledger, policy, broker):
    intent, broker_id = _conflicted(ledger, policy, broker)
    with pytest.raises(LifecycleError, match="must be final"):
        resolve_conflict(ledger, broker, policy, intent["intent_id"], by="operator-a", reason="r", now=NOW)
    assert ledger.reserved_notional() == RESERVED
    broker.orders[broker_id]["status"] = "canceled"
    result = resolve_conflict(ledger, broker, policy, intent["intent_id"], by="operator-a",
                              reason="cancelled the 11-share order by hand", now=NOW + timedelta(minutes=5))
    # the order still does not match the intent: the ledger stops describing it
    assert result["status"] == "OPERATOR_CLOSED"
    assert ledger.reserved_notional() == 0
    event = ledger.events(intent["intent_id"])[-1]
    assert event["kind"] == "resolved_conflict" and "quantity" in event["detail"]


@pytest.mark.parametrize("failure", ["404", "down", "stranger"])
def test_a_conflict_is_not_resolved_without_evidence(ledger, policy, broker, failure):
    intent, broker_id = _conflicted(ledger, policy, broker)
    by = "operator-a"
    if failure == "404":
        broker.orders.clear()
    elif failure == "down":
        broker.lookup_down = True
    else:
        by = "someone"
    with pytest.raises(LifecycleError):
        resolve_conflict(ledger, broker, policy, intent["intent_id"], by=by, reason="r", now=NOW)
    assert ledger.intent(intent["intent_id"])["status"] == "CONFLICT"


def test_numeric_fields_are_compared_as_numbers(ledger, policy, broker):
    intent = _sent(ledger, policy, broker)
    broker_id = ledger.intent(intent["intent_id"])["broker_order_id"]
    reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=1))
    events = len(ledger.events(intent["intent_id"]))
    broker.orders[broker_id]["filled_qty"] = "0.0"
    report = reconcile_intents(ledger, broker, now=NOW + timedelta(minutes=2))
    assert report.outcomes[0].action == "unchanged"
    assert len(ledger.events(intent["intent_id"])) == events


def test_send_failed_fake_is_still_unknown(ledger, policy):
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    result = send_prepared(ledger, policy, intent["intent_id"], FakeOrderSender(fail=SendFailed("x")), context(), now=NOW)
    assert result["status"] == "SUBMIT_UNKNOWN"


def test_a_conflict_whose_order_matches_again_takes_the_broker_state(ledger, policy, broker):
    intent, broker_id = _conflicted(ledger, policy, broker)
    broker.orders[broker_id] = fill({**broker.orders[broker_id], "qty": "10"}, "10", "100.09")
    result = resolve_conflict(ledger, broker, policy, intent["intent_id"], by="operator-a", reason="r", now=NOW)
    assert (result["status"], result["filled_qty"], result["filled_avg_price"], result["broker_order_id"]) == (
        "FILLED", "10", "100.09", broker_id)


@pytest.mark.parametrize("change", [{"status": "rejected", "filled_qty": "3", "qty": "10"},
                                    {"status": "filled", "filled_qty": "6", "qty": "10"},
                                    {"status": "replaced", "qty": "10"}])
def test_a_conflict_with_fills_or_a_replacement_is_closed_by_the_operator(ledger, policy, broker, change):
    intent, broker_id = _conflicted(ledger, policy, broker)
    broker.orders[broker_id].update(change)
    result = resolve_conflict(ledger, broker, policy, intent["intent_id"], by="operator-a", reason="r", now=NOW)
    assert result["status"] == "OPERATOR_CLOSED"  # never REJECTED/FILLED with fills the intent cannot explain
    assert ledger.reserved_notional() == 0


def test_only_resolve_conflict_leaves_conflict(ledger, policy, broker):
    intent, _ = _conflicted(ledger, policy, broker)
    with pytest.raises(LedgerError, match="resolve_conflict"):
        with ledger.tx() as db:
            ledger.move(db, intent["intent_id"], "CANCELED", NOW, "broker_state", None)
    assert ledger.intent(intent["intent_id"])["status"] == "CONFLICT"


def test_a_failed_recheck_is_not_clean(ledger, policy, broker):
    intent = _sent(ledger, policy, broker, "timeout_before_accept")
    resolve_not_found(ledger, broker, policy, intent["intent_id"], by="operator-a", reason="r", now=NEXT_DAY)
    broker.lookup_down = True
    report = reconcile_intents(ledger, broker, now=NEXT_DAY)
    assert report.recheck_errors and not report.orders_clean
