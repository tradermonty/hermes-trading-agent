"""HERMES-09c: exits, mechanical protection, partial holdings, recovery and stop modes.

All broker state comes from ``FakePaperBroker`` and the order fixtures.
Nothing here reaches Alpaca.
"""
from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from execution_fakes import (
    ACCOUNT_ID,
    NOW,
    authorization,
    circuit_report,
    context,
    discipline_report,
    request,
    write_policy,
)
from paper_fakes import FakePaperBroker, fill

from hermes_trading_runtime.execution import cli as execution_cli
from hermes_trading_runtime.execution.entry import EntryRefused, prepare_entry, send_prepared
from hermes_trading_runtime.execution.exits import (
    CTS_EXIT,
    OPERATOR_EXIT,
    PROTECTIVE_STOP,
    ExitContext,
    ExitRefused,
    ExitReportInvalid,
    ExitRequest,
    plan_exits,
    prepare_exit,
    read_exit_report,
    send_prepared_exit,
)
from hermes_trading_runtime.execution.gate import Quote
from hermes_trading_runtime.execution.ledger import ExecutionLedger, LedgerError
from hermes_trading_runtime.execution.lifecycle import cancel_intent, reconcile_intents
from hermes_trading_runtime.execution.policy import EXECUTION_DIR_ENV, load_execution_policy
from hermes_trading_runtime.execution.protection import (
    AUTO_HALT,
    ENTRIES_HALTED,
    FROZEN,
    NORMAL,
    ProtectionError,
    check_protection,
    set_stop_mode,
)

LATER = NOW + timedelta(minutes=30)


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


# -- helpers ---------------------------------------------------------------------


def _held(ledger, policy, broker, qty="10", avg="100.08"):
    """An AAPL entry of 10 sent and filled (``qty`` of them) per a reconcile."""
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    sent = send_prepared(ledger, policy, intent["intent_id"], broker, context(), now=NOW)
    broker.set_state(sent["broker_order_id"], **fill(broker.orders[sent["broker_order_id"]], qty, avg))
    reconcile_intents(ledger, broker, now=NOW)
    return ledger.intent(intent["intent_id"])


def _account(held=Decimal("10"), price=Decimal("100"), **changes):
    ctx = context()
    acct = replace(ctx.account, positions={"AAPL": held} if held else {},
                   market_values={"AAPL": held * price} if held else {},
                   observed_at=LATER - timedelta(seconds=5))
    return replace(acct, **changes)


def _quote(bid="99.90", ask="99.95", at=None):
    return Quote(symbol="AAPL", bid=Decimal(bid), ask=Decimal(ask), as_of=at or LATER - timedelta(seconds=2))


def _report(decision="SELL", reason="stop_loss", symbol="AAPL", qty=10, **overrides):
    data = {
        "profile": "moderate",
        "rules": {},
        "breadth_score": None,
        "cooldown_days": 0,
        "total_positions": 1,
        "sells": 1 if decision == "SELL" else 0,
        "holds": 0 if decision == "SELL" else 1,
        "decisions": [{"symbol": symbol, "qty": qty, "decision": decision, "reason": reason,
                       "entry_price": 100.08, "current_price": 97.0}],
    }
    data.update(overrides)
    return data


def _exit_req(reason=CTS_EXIT, qty=10, price="99.80", auth="default", request_id="exit-1"):
    limit = Decimal(price)
    if auth == "default":
        auth = authorization(request_id=request_id, side="sell", quantity=qty, limit_price=limit,
                             authorized_at=LATER - timedelta(minutes=1))
    return ExitRequest(request_id=request_id, strategy="manual_swing", symbol="AAPL", quantity=qty,
                       limit_price=limit, reason=reason, authorization=auth)


def _exit_ctx(account=None, quote=None, report="default"):
    if report == "default":
        report = read_exit_report(_report(), evaluated_at=LATER - timedelta(minutes=2))
    return ExitContext(account=account or _account(), quote=quote or _quote(), exit_report=report)


def _entry_ctx_later(**overrides):
    """An entry context that is fresh at LATER (for MSFT)."""
    ctx = context(**overrides)
    gate = discipline_report(symbol="MSFT", generated_at=(LATER - timedelta(minutes=5)).isoformat(),
                             as_of=(LATER - timedelta(minutes=5)).isoformat())
    breaker = overrides.get("circuit_breaker") or circuit_report(generated_at=(LATER - timedelta(minutes=5)).isoformat())
    acct = overrides.get("account") or replace(ctx.account, observed_at=LATER - timedelta(seconds=5))
    rec = replace(ctx.reconciliation, checked_at=LATER - timedelta(minutes=1))
    quote = Quote(symbol="MSFT", bid=Decimal("100.00"), ask=Decimal("100.05"), as_of=LATER - timedelta(seconds=2))
    return replace(ctx, account=acct, reconciliation=rec, quote=quote, discipline_gate=gate, circuit_breaker=breaker)


def _msft(request_id="req-m"):
    return request(request_id=request_id, symbol="MSFT",
                   authorization=authorization(request_id=request_id, symbol="MSFT",
                                               authorized_at=LATER - timedelta(minutes=1)))


# -- stop modes: new entries stop, protection of held shares continues ------------


def test_entries_halted_refuses_new_entries_but_exits_continue(ledger, policy, broker):
    _held(ledger, policy, broker)
    set_stop_mode(ledger, policy, ENTRIES_HALTED, by="operator-a", reason="drawdown review", now=LATER)

    with pytest.raises(EntryRefused, match="stop mode is ENTRIES_HALTED: no new entry"):
        prepare_entry(ledger, policy, _msft(), _entry_ctx_later(account=_account()), now=LATER)

    # The held AAPL shares stay protected: a protective-stop exit is still prepared and sent.
    low = _account(price=Decimal("94"))
    ctx = _exit_ctx(account=low, quote=_quote(bid="94.00", ask="94.05"))
    intent = prepare_exit(ledger, policy, _exit_req(PROTECTIVE_STOP, price="93.90", auth=None), ctx, now=LATER)
    sent = send_prepared_exit(ledger, policy, intent["intent_id"], broker, ctx, now=LATER)
    assert sent["status"] == "SUBMITTED"
    assert broker.submitted[-1].side == "sell" and broker.submitted[-1].quantity == 10


def test_a_prepared_entry_is_not_sent_once_entries_are_halted(ledger, policy, broker):
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    set_stop_mode(ledger, policy, ENTRIES_HALTED, by="operator-a", reason="halt", now=NOW)
    with pytest.raises(EntryRefused, match="ENTRIES_HALTED"):
        send_prepared(ledger, policy, intent["intent_id"], broker, context(), now=NOW)
    assert broker.submitted == []


def test_frozen_sends_nothing_not_even_exits(ledger, policy, broker):
    _held(ledger, policy, broker)
    set_stop_mode(ledger, policy, FROZEN, by="operator-a", reason="incident", now=LATER)
    low = _account(price=Decimal("94"))
    with pytest.raises(ExitRefused, match="FROZEN"):
        prepare_exit(ledger, policy, _exit_req(PROTECTIVE_STOP, price="93.90", auth=None),
                     _exit_ctx(account=low, quote=_quote(bid="94.00", ask="94.05")), now=LATER)
    plan = plan_exits(ledger, policy, low, None, now=LATER)
    assert plan.exits == [] and plan.blocked and "FROZEN" in plan.blocked[0]


@pytest.mark.parametrize("mode", [ENTRIES_HALTED, FROZEN, NORMAL])
def test_no_stop_mode_cancels_orders_or_closes_positions(ledger, policy, broker, mode):
    held = _held(ledger, policy, broker, qty="4")  # partially filled entry: an open buy order remains
    calls = list(broker.calls)
    set_stop_mode(ledger, policy, mode, by="operator-a", reason="test", now=LATER)
    check_protection(ledger, policy, _account(held=Decimal("4"), equity=Decimal("1000")), now=LATER)
    assert broker.calls == calls  # no broker call at all, so no cancel-all and no liquidation
    assert broker.cancels == []
    assert ledger.intent(held["intent_id"])["status"] == "PARTIALLY_FILLED"
    assert ledger.holdings() == {"AAPL": Decimal("4")}


def test_stop_mode_takes_no_broker():
    import inspect

    assert "broker" not in inspect.signature(set_stop_mode).parameters
    assert "broker" not in inspect.signature(check_protection).parameters


def test_only_listed_operators_set_the_stop_mode(ledger, policy):
    with pytest.raises(ProtectionError, match="not an authorized operator"):
        set_stop_mode(ledger, policy, NORMAL, by="mallory", reason="x", now=NOW)
    with pytest.raises(ProtectionError, match="reason"):
        set_stop_mode(ledger, policy, ENTRIES_HALTED, by="operator-a", reason=" ", now=NOW)
    with pytest.raises(ProtectionError, match="unknown stop mode"):
        set_stop_mode(ledger, policy, "LIQUIDATE", by="operator-a", reason="x", now=NOW)
    assert ledger.stop_mode()["mode"] == NORMAL


def test_stop_mode_history_is_append_only(ledger, policy):
    set_stop_mode(ledger, policy, ENTRIES_HALTED, by="operator-a", reason="one", now=NOW)
    set_stop_mode(ledger, policy, NORMAL, by="operator-a", reason="two", now=LATER)
    assert [r["mode"] for r in ledger.stop_mode_history()] == [ENTRIES_HALTED, NORMAL]
    for sql in ("UPDATE stop_modes SET mode = 'FROZEN'", "DELETE FROM stop_modes"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            with ledger.tx() as db:
                db.execute(sql)


# -- mechanical protection: broker figures, not the journal ------------------------


def test_daily_loss_breach_halts_entries_even_when_the_breaker_allows_with_an_empty_journal(ledger, policy):
    # The CTS breaker read an empty journal and says TRADING_ALLOWED; the broker shows a large loss.
    acct = _account(held=None, equity=Decimal("47000"), last_equity=Decimal("50200"))
    report = check_protection(ledger, policy, acct, now=LATER)
    assert report.halted_now and ledger.stop_mode()["mode"] == ENTRIES_HALTED
    assert ledger.stop_mode()["set_by"] == AUTO_HALT
    assert any("max_daily_loss" in b for b in report.breaches)
    empty_breaker = circuit_report(generated_at=(LATER - timedelta(minutes=5)).isoformat(),
                                   metrics={"theses_scanned": 0})
    with pytest.raises(EntryRefused) as exc:
        prepare_entry(ledger, policy, _msft(), _entry_ctx_later(account=acct, circuit_breaker=empty_breaker),
                      now=LATER)
    assert any("ENTRIES_HALTED" in r for r in exc.value.reasons)
    assert any("max_daily_loss" in r for r in exc.value.reasons)


def test_unobserved_broker_figures_are_breaches(ledger, policy):
    acct = _account(last_equity=None, market_values=None)
    report = check_protection(ledger, policy, acct, now=LATER)
    assert any("last_equity was not observed" in b for b in report.breaches)
    assert any("no market value observed for AAPL" in b for b in report.breaches)
    assert ledger.stop_mode()["mode"] == ENTRIES_HALTED


def test_gross_exposure_counts_positions_and_the_new_entry(ledger, policy):
    acct = _account(held=Decimal("295"), price=Decimal("100"))  # 29,500 held; limit 30,000
    with pytest.raises(EntryRefused, match="max_gross_exposure"):
        prepare_entry(ledger, policy, _msft(), _entry_ctx_later(account=acct), now=LATER)


def test_a_breach_never_lifts_a_halt_and_a_clean_check_never_lifts_one_either(ledger, policy):
    set_stop_mode(ledger, policy, FROZEN, by="operator-a", reason="incident", now=NOW)
    check_protection(ledger, policy, _account(equity=Decimal("1000")), now=LATER)
    assert ledger.stop_mode()["mode"] == FROZEN  # a breach does not lower FROZEN to ENTRIES_HALTED
    set_stop_mode(ledger, policy, ENTRIES_HALTED, by="operator-a", reason="review", now=LATER)
    report = check_protection(ledger, policy, _account(), now=LATER)
    assert report.breaches == [] and ledger.stop_mode()["mode"] == ENTRIES_HALTED  # only an operator lifts it


def test_a_stale_or_foreign_account_view_is_a_breach(ledger, policy):
    stale = _account(observed_at=LATER - timedelta(minutes=10))
    assert any("older than" in b for b in check_protection(ledger, policy, stale, now=LATER).breaches)


def test_protective_stop_is_below_the_average_entry_price(ledger, policy, broker):
    _held(ledger, policy, broker, avg="100.00")  # stop: 500 bps below = 95.00
    report = check_protection(ledger, policy, _account(price=Decimal("95.50")), now=LATER)
    assert report.protective_stops == []
    report = check_protection(ledger, policy, _account(price=Decimal("95.00")), now=LATER)
    assert [(s.symbol, s.quantity, s.stop_price) for s in report.protective_stops] == [
        ("AAPL", Decimal("10"), Decimal("95.00"))
    ]


def _round_trip(ledger, policy, broker, buy_avg, sell_avg):
    """Buy 10 AAPL, sell all 10 through an exit; the ledger then holds nothing."""
    _held(ledger, policy, broker, avg=buy_avg)
    intent = prepare_exit(ledger, policy, _exit_req(OPERATOR_EXIT), _exit_ctx(), now=LATER)
    sent = send_prepared_exit(ledger, policy, intent["intent_id"], broker, _exit_ctx(), now=LATER)
    broker.set_state(sent["broker_order_id"], **fill(broker.orders[sent["broker_order_id"]], "10", sell_avg))
    reconcile_intents(ledger, broker, now=LATER)
    assert ledger.holdings() == {}


def test_a_closed_round_trip_does_not_move_the_stop_of_a_new_position(ledger, policy, broker):
    from hermes_trading_runtime.execution.protection import entry_costs

    _round_trip(ledger, policy, broker, buy_avg="200.00", sell_avg="99.90")
    # A new position at 100: its stop is 95.00, not one from the 200 average of the closed trade.
    later = LATER + timedelta(minutes=5)
    again = request(request_id="req-2", authorization=authorization(request_id="req-2",
                                                                    authorized_at=later - timedelta(minutes=1)))
    ctx = _entry_ctx_later(account=replace(_account(held=None), observed_at=later - timedelta(seconds=5)))
    ctx = replace(ctx, quote=Quote(symbol="AAPL", bid=Decimal("100.00"), ask=Decimal("100.05"),
                                   as_of=later - timedelta(seconds=2)),
                  reconciliation=replace(ctx.reconciliation, checked_at=later - timedelta(minutes=1)),
                  discipline_gate=discipline_report(generated_at=(LATER - timedelta(minutes=5)).isoformat(),
                                                    as_of=(LATER - timedelta(minutes=5)).isoformat()))
    intent = prepare_entry(ledger, policy, again, ctx, now=later)
    sent = send_prepared(ledger, policy, intent["intent_id"], broker, ctx, now=later)
    broker.set_state(sent["broker_order_id"], **fill(broker.orders[sent["broker_order_id"]], "10", "100.00"))
    reconcile_intents(ledger, broker, now=later)
    assert entry_costs(ledger) == {"AAPL": Decimal("100.00")}
    report = check_protection(ledger, policy, _account(price=Decimal("100")), now=LATER)
    assert report.protective_stops == []
    with pytest.raises(ExitRefused, match="is not reached"):
        prepare_exit(ledger, policy, _exit_req(PROTECTIVE_STOP, auth=None, request_id="exit-9"), _exit_ctx(),
                     now=LATER)


def test_a_partial_exit_keeps_the_average_entry_price(ledger, policy, broker):
    from hermes_trading_runtime.execution.protection import entry_costs

    _held(ledger, policy, broker, avg="100.00")
    intent = prepare_exit(ledger, policy, _exit_req(OPERATOR_EXIT, qty=4), _exit_ctx(), now=LATER)
    sent = send_prepared_exit(ledger, policy, intent["intent_id"], broker, _exit_ctx(), now=LATER)
    broker.set_state(sent["broker_order_id"], **fill(broker.orders[sent["broker_order_id"]], "4", "99.90"))
    reconcile_intents(ledger, broker, now=LATER)
    assert ledger.holdings() == {"AAPL": Decimal("6")}
    assert entry_costs(ledger) == {"AAPL": Decimal("100.00")}


def test_a_conflicting_exit_still_counts_its_fill_as_sold_and_leaves_the_stop_unchecked(ledger, policy, broker):
    from hermes_trading_runtime.execution.protection import entry_costs

    _held(ledger, policy, broker)
    intent = prepare_exit(ledger, policy, _exit_req(), _exit_ctx(), now=LATER)
    sent = send_prepared_exit(ledger, policy, intent["intent_id"], broker, _exit_ctx(), now=LATER)
    broker.set_state(sent["broker_order_id"], **fill(broker.orders[sent["broker_order_id"]], "3", "99.85"))
    reconcile_intents(ledger, broker, now=LATER)
    broker.set_state(sent["broker_order_id"], qty="20")  # the broker order no longer matches the intent
    reconcile_intents(ledger, broker, now=LATER)
    assert ledger.intent(intent["intent_id"])["status"] == "CONFLICT"
    assert ledger.holdings() == {"AAPL": Decimal("7")}  # the 3 shares sold stay subtracted
    assert entry_costs(ledger) == {}
    report = check_protection(ledger, policy, _account(held=Decimal("7")), now=LATER)
    assert report.unchecked == ["AAPL: no filled entry price in the ledger"]
    plan = plan_exits(ledger, policy, _account(held=Decimal("7")), None, now=LATER)
    assert plan.exits == [] and "already CONFLICT" in plan.blocked[0]


def test_a_foreign_open_order_on_the_symbol_blocks_the_exit(ledger, policy, broker):
    _held(ledger, policy, broker)
    acct = _account(open_order_symbols=frozenset({"AAPL"}))  # e.g. a sell placed by hand at the broker
    with pytest.raises(ExitRefused, match="an open broker order exists for AAPL"):
        prepare_exit(ledger, policy, _exit_req(), _exit_ctx(account=acct), now=LATER)
    plan = plan_exits(ledger, policy, acct, read_exit_report(_report(), evaluated_at=LATER), now=LATER)
    assert plan.exits == [] and "open broker order" in plan.blocked[0]
    # Also re-checked at send time.
    intent = prepare_exit(ledger, policy, _exit_req(), _exit_ctx(), now=LATER)
    with pytest.raises(ExitRefused, match="open broker order"):
        send_prepared_exit(ledger, policy, intent["intent_id"], broker, _exit_ctx(account=acct), now=LATER)
    assert [o for o in broker.submitted if o.side == "sell"] == []


def test_a_protective_exit_is_not_sent_once_the_price_recovers(ledger, policy, broker):
    _held(ledger, policy, broker, avg="100.00")
    low = _exit_ctx(account=_account(price=Decimal("94")), quote=_quote(bid="94.00", ask="94.05"))
    intent = prepare_exit(ledger, policy, _exit_req(PROTECTIVE_STOP, price="93.90", auth=None), low, now=LATER)
    with pytest.raises(ExitRefused, match="is not reached"):
        send_prepared_exit(ledger, policy, intent["intent_id"], broker, _exit_ctx(), now=LATER)
    assert [o for o in broker.submitted if o.side == "sell"] == []


# -- the empty journal is not evidence of a healthy account ------------------------


def test_empty_journal_while_shares_are_held_refuses_a_new_entry(ledger, policy, broker):
    _held(ledger, policy, broker)
    breaker = circuit_report(generated_at=(LATER - timedelta(minutes=5)).isoformat(), metrics={"theses_scanned": 0})
    with pytest.raises(EntryRefused) as exc:
        prepare_entry(ledger, policy, _msft(), _entry_ctx_later(account=_account(), circuit_breaker=breaker),
                      now=LATER)
    assert any("an empty journal is not evidence that the account is healthy" in r for r in exc.value.reasons)


def test_breaker_without_a_theses_count_while_held_is_refused(ledger, policy):
    breaker = circuit_report(generated_at=(LATER - timedelta(minutes=5)).isoformat(), metrics={})
    with pytest.raises(EntryRefused, match="an unknown number of theses"):
        prepare_entry(ledger, policy, _msft(), _entry_ctx_later(account=_account(), circuit_breaker=breaker),
                      now=LATER)


# -- CTS exit-manager JSON is read by its fields -------------------------------------


@pytest.mark.parametrize(
    "change, text",
    [
        ({"decisions": None}, "no decisions list"),
        ({"total_positions": 2}, "do not match"),
        ({"sells": 0, "holds": 1}, "do not match"),
        ({"decisions": [{"symbol": "AAPL", "qty": 10, "decision": "sell", "reason": "stop_loss"}]}, "not SELL or HOLD"),
        ({"decisions": [{"symbol": "AAPL", "qty": 10, "decision": "EXIT", "reason": "stop_loss"}]}, "not SELL or HOLD"),
        ({"decisions": [{"symbol": "AAPL", "qty": 10, "decision": "SELL"}]}, "reason is missing"),
        ({"decisions": [{"symbol": "AAPL", "qty": 10, "decision": "SELL", "reason": "none"}]}, "reason 'none'"),
        ({"decisions": [{"symbol": "AAPL", "qty": -10, "decision": "SELL", "reason": "stop_loss"}]}, "positive"),
        ({"decisions": [{"symbol": "aapl", "qty": 10, "decision": "SELL", "reason": "stop_loss"}]}, "ticker"),
    ],
)
def test_an_unusable_exit_report_is_refused(change, text):
    with pytest.raises(ExitReportInvalid, match=text):
        read_exit_report(_report(**change), evaluated_at=LATER)


def test_exit_report_needs_the_time_it_was_run():
    with pytest.raises(ExitReportInvalid, match="timezone-aware"):
        read_exit_report(_report(), evaluated_at=None)


def test_a_symbol_twice_is_refused():
    item = {"symbol": "AAPL", "qty": 10, "decision": "HOLD", "reason": "none"}
    with pytest.raises(ExitReportInvalid, match="twice"):
        read_exit_report(_report(decisions=[item, item], total_positions=2, sells=0, holds=2), evaluated_at=LATER)


def test_a_report_silent_on_a_held_symbol_is_not_a_hold(ledger, policy, broker):
    _held(ledger, policy, broker)
    other = read_exit_report(_report(symbol="MSFT"), evaluated_at=LATER - timedelta(minutes=1))
    plan = plan_exits(ledger, policy, _account(), other, now=LATER)
    assert plan.exits == [] and plan.undecided == ["AAPL: exit report has no decision for it; not treated as HOLD"]
    plan = plan_exits(ledger, policy, _account(), None, now=LATER)
    assert plan.undecided == ["AAPL: no exit report; not treated as HOLD"]


def test_a_stale_report_is_not_acted_on(ledger, policy, broker):
    _held(ledger, policy, broker)
    old = read_exit_report(_report(), evaluated_at=LATER - timedelta(hours=2))
    assert plan_exits(ledger, policy, _account(), old, now=LATER).undecided == [
        "AAPL: exit report is stale; not treated as HOLD"
    ]
    with pytest.raises(ExitRefused, match="stale"):
        prepare_exit(ledger, policy, _exit_req(), _exit_ctx(report=old), now=LATER)


def test_cts_sell_is_planned_and_hold_is_not(ledger, policy, broker):
    _held(ledger, policy, broker)
    sell = read_exit_report(_report(), evaluated_at=LATER - timedelta(minutes=1))
    plan = plan_exits(ledger, policy, _account(), sell, now=LATER)
    assert [(e.symbol, e.quantity, e.reason, e.needs_authorization) for e in plan.exits] == [
        ("AAPL", 10, "cts_exit:stop_loss", True)
    ]
    hold = read_exit_report(_report(decision="HOLD", reason="none"), evaluated_at=LATER - timedelta(minutes=1))
    assert plan_exits(ledger, policy, _account(), hold, now=LATER).exits == []


def test_protective_stop_wins_over_a_cts_hold(ledger, policy, broker):
    _held(ledger, policy, broker, avg="100.00")
    hold = read_exit_report(_report(decision="HOLD", reason="none"), evaluated_at=LATER - timedelta(minutes=1))
    plan = plan_exits(ledger, policy, _account(price=Decimal("94")), hold, now=LATER)
    assert [(e.reason, e.needs_authorization) for e in plan.exits] == [(PROTECTIVE_STOP, False)]


# -- exit intents ---------------------------------------------------------------------


def test_a_cts_exit_needs_an_execution_authorization(ledger, policy, broker):
    _held(ledger, policy, broker)
    with pytest.raises(ExitRefused, match="no execution authorization"):
        prepare_exit(ledger, policy, _exit_req(auth=None), _exit_ctx(), now=LATER)
    intent = prepare_exit(ledger, policy, _exit_req(), _exit_ctx(), now=LATER)
    assert (intent["purpose"], intent["side"], intent["exit_reason"]) == ("exit", "sell", CTS_EXIT)


def test_a_cts_exit_needs_a_sell_decision(ledger, policy, broker):
    _held(ledger, policy, broker)
    hold = read_exit_report(_report(decision="HOLD", reason="none"), evaluated_at=LATER - timedelta(minutes=1))
    with pytest.raises(ExitRefused, match="is HOLD, not SELL"):
        prepare_exit(ledger, policy, _exit_req(), _exit_ctx(report=hold), now=LATER)


def test_a_protective_exit_without_authorization_needs_the_stop_to_hold(ledger, policy, broker):
    _held(ledger, policy, broker, avg="100.00")
    with pytest.raises(ExitRefused, match="is not reached"):
        prepare_exit(ledger, policy, _exit_req(PROTECTIVE_STOP, auth=None), _exit_ctx(), now=LATER)
    low = _account(price=Decimal("94"))
    intent = prepare_exit(ledger, policy, _exit_req(PROTECTIVE_STOP, price="93.90", auth=None),
                          _exit_ctx(account=low, quote=_quote(bid="94.00", ask="94.05")), now=LATER)
    assert intent["authorized_by"] == "mechanical:protective_stop"


def test_an_exit_never_sells_more_than_held_and_attributed(ledger, policy, broker):
    _held(ledger, policy, broker)
    with pytest.raises(ExitRefused, match="exceeds the 10 whole shares"):
        prepare_exit(ledger, policy, _exit_req(OPERATOR_EXIT, qty=11), _exit_ctx(), now=LATER)
    # The broker shows fewer shares than the ledger (sold by hand): the smaller number counts.
    fewer = _account(held=Decimal("6"))
    with pytest.raises(ExitRefused, match="exceeds the 6 whole shares"):
        prepare_exit(ledger, policy, _exit_req(OPERATOR_EXIT), _exit_ctx(account=fewer), now=LATER)
    plan = plan_exits(ledger, policy, fewer, read_exit_report(_report(), evaluated_at=LATER), now=LATER)
    assert plan.mismatches == ["AAPL: ledger attributes 10 shares, the broker shows 6"]
    assert plan.exits[0].quantity == 6


def test_shares_bought_outside_the_component_are_not_sold(ledger, policy, broker):
    _held(ledger, policy, broker)
    more = _account(held=Decimal("25"))  # 15 bought by hand
    with pytest.raises(ExitRefused, match="exceeds the 10 whole shares"):
        prepare_exit(ledger, policy, _exit_req(OPERATOR_EXIT, qty=25), _exit_ctx(account=more), now=LATER)


def test_exit_limit_far_below_the_bid_is_refused(ledger, policy, broker):
    _held(ledger, policy, broker)
    with pytest.raises(ExitRefused, match="below the bid"):
        prepare_exit(ledger, policy, _exit_req(price="90.00"), _exit_ctx(), now=LATER)


def test_an_exit_reserves_no_buying_power_and_is_not_an_entry(ledger, policy, broker):
    _held(ledger, policy, broker)
    before = ledger.view(LATER)
    prepare_exit(ledger, policy, _exit_req(), _exit_ctx(), now=LATER)
    after = ledger.view(LATER)
    assert after.reserved_notional == before.reserved_notional
    assert after.entries_today == before.entries_today
    assert "AAPL" in after.active_symbols


def test_an_exit_is_not_sent_by_the_entry_sender_and_vice_versa(ledger, policy, broker):
    _held(ledger, policy, broker)
    exit_intent = prepare_exit(ledger, policy, _exit_req(), _exit_ctx(), now=LATER)
    with pytest.raises(EntryRefused, match="is an exit"):
        send_prepared(ledger, policy, exit_intent["intent_id"], broker, context(), now=LATER)
    entry = prepare_entry(ledger, policy, _msft(), _entry_ctx_later(account=_account()), now=LATER)
    with pytest.raises(ExitRefused, match="is an entry"):
        send_prepared_exit(ledger, policy, entry["intent_id"], broker, _exit_ctx(), now=LATER)


def test_a_second_exit_for_the_symbol_is_refused(ledger, policy, broker):
    _held(ledger, policy, broker)
    prepare_exit(ledger, policy, _exit_req(qty=5), _exit_ctx(), now=LATER)
    with pytest.raises(ExitRefused, match="already PREPARED"):
        prepare_exit(ledger, policy, _exit_req(qty=5, request_id="exit-2"), _exit_ctx(), now=LATER)


def test_same_exit_request_id_returns_the_same_intent(ledger, policy, broker):
    _held(ledger, policy, broker)
    first = prepare_exit(ledger, policy, _exit_req(), _exit_ctx(), now=LATER)
    again = prepare_exit(ledger, policy, _exit_req(), _exit_ctx(), now=LATER)
    assert again["intent_id"] == first["intent_id"]


# -- partial holdings ----------------------------------------------------------------


def test_a_working_entry_blocks_the_exit_until_it_is_cancelled_and_final(ledger, policy, broker):
    held = _held(ledger, policy, broker, qty="4")  # 4 of 10 filled; the buy order still works
    acct = _account(held=Decimal("4"))
    plan = plan_exits(ledger, policy, acct, read_exit_report(_report(qty=4), evaluated_at=LATER), now=LATER)
    assert plan.exits == [] and "cancel its order" in plan.blocked[0]
    with pytest.raises(ExitRefused, match="cancel its order"):
        prepare_exit(ledger, policy, _exit_req(OPERATOR_EXIT, qty=4), _exit_ctx(account=acct), now=LATER)

    cancel_intent(ledger, broker, policy, held["intent_id"], by="operator-a", now=LATER)
    broker.set_state(held["broker_order_id"], status="canceled")
    reconcile_intents(ledger, broker, now=LATER)
    assert ledger.intent(held["intent_id"])["status"] == "CANCELED"
    assert ledger.holdings() == {"AAPL": Decimal("4")}  # the filled part stays held and attributed

    intent = prepare_exit(ledger, policy, _exit_req(OPERATOR_EXIT, qty=4), _exit_ctx(account=acct), now=LATER)
    sent = send_prepared_exit(ledger, policy, intent["intent_id"], broker, _exit_ctx(account=acct), now=LATER)
    assert sent["status"] == "SUBMITTED" and broker.submitted[-1].quantity == 4


def test_a_partial_exit_fill_reduces_the_holding(ledger, policy, broker):
    _held(ledger, policy, broker)
    intent = prepare_exit(ledger, policy, _exit_req(), _exit_ctx(), now=LATER)
    sent = send_prepared_exit(ledger, policy, intent["intent_id"], broker, _exit_ctx(), now=LATER)
    broker.set_state(sent["broker_order_id"], **fill(broker.orders[sent["broker_order_id"]], "3", "99.85"))
    reconcile_intents(ledger, broker, now=LATER)
    assert ledger.intent(intent["intent_id"])["status"] == "PARTIALLY_FILLED"
    assert ledger.holdings() == {"AAPL": Decimal("7")}
    broker.set_state(sent["broker_order_id"], **fill(broker.orders[sent["broker_order_id"]], "10", "99.84"))
    reconcile_intents(ledger, broker, now=LATER)
    assert ledger.holdings() == {}


# -- recovery ----------------------------------------------------------------------------


def test_an_exit_lost_in_flight_is_unknown_never_resent_and_recovered_from_rest(ledger, policy, broker):
    _held(ledger, policy, broker)
    broker.submit_mode = "accept_then_timeout"
    intent = prepare_exit(ledger, policy, _exit_req(), _exit_ctx(), now=LATER)
    lost = send_prepared_exit(ledger, policy, intent["intent_id"], broker, _exit_ctx(), now=LATER)
    assert lost["status"] == "SUBMIT_UNKNOWN"
    with pytest.raises(ExitRefused, match="nothing is resent"):
        send_prepared_exit(ledger, policy, intent["intent_id"], broker, _exit_ctx(), now=LATER)
    # The symbol stays blocked for another exit while the outcome is unknown.
    with pytest.raises(ExitRefused, match="already SUBMIT_UNKNOWN"):
        prepare_exit(ledger, policy, _exit_req(request_id="exit-2"), _exit_ctx(), now=LATER)
    sells = [o for o in broker.submitted if o.side == "sell"]
    assert len(sells) == 1
    reconcile_intents(ledger, broker, now=LATER)
    assert ledger.intent(intent["intent_id"])["status"] == "SUBMITTED"


def test_holdings_survive_a_restart(exec_dir, policy, broker):
    with ExecutionLedger.open_writer(exec_dir, policy) as led:
        _held(led, policy, broker)
        set_stop_mode(led, policy, ENTRIES_HALTED, by="operator-a", reason="x", now=LATER)
    with ExecutionLedger.open_writer(exec_dir, policy) as led:
        assert led.holdings() == {"AAPL": Decimal("10")}
        assert led.stop_mode()["mode"] == ENTRIES_HALTED


def test_a_schema_2_ledger_is_migrated_to_3(exec_dir, policy):
    from hermes_trading_runtime.execution import ledger as ledger_module

    exec_dir.mkdir(parents=True, exist_ok=True)
    path = exec_dir / "ledger.sqlite3"
    conn = sqlite3.connect(path)
    statements = [ledger_module._intents_table("intents", schema=2),
                  *ledger_module._intents_triggers(ledger_module._TERMS_V2)]
    conn.execute("""CREATE TABLE binding (only_row INTEGER PRIMARY KEY, provider TEXT, environment TEXT,
                    account_id TEXT, account_alias TEXT, strategy TEXT, bound_at TEXT)""")
    conn.execute("""CREATE TABLE intent_events (event_id INTEGER PRIMARY KEY AUTOINCREMENT, intent_id TEXT,
                    at TEXT, kind TEXT, from_status TEXT, to_status TEXT, detail TEXT)""")
    conn.execute("""CREATE TABLE refusals (refusal_id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, request_id TEXT,
                    request_json TEXT, reasons_json TEXT)""")
    for statement in statements:
        conn.execute(statement)
    conn.execute("INSERT INTO binding VALUES (1, 'alpaca', 'paper', ?, 'alpaca-paper-main', 'manual_swing', 'z')",
                 (ACCOUNT_ID,))
    conn.execute(
        "INSERT INTO intents (intent_id, client_order_id, request_id, provider, environment, account_id, strategy, "
        "symbol, side, order_type, time_in_force, quantity, limit_price, notional, authorized_by, authorized_at, "
        "policy_sha256, created_at, market_date, status, status_at) VALUES ('int-1', 'hte-1', 'req-1', 'alpaca', "
        "'paper', ?, 'manual_swing', 'AAPL', 'buy', 'limit', 'day', '10', '100.10', '1001.0', 'operator-a', 'z', "
        "'sha', '2026-12-07T15:00:00Z', '2026-12-07', 'PREPARED', 'z')", (ACCOUNT_ID,))
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()
    path.chmod(0o600)

    with pytest.raises(LedgerError, match="reader never migrates"):
        ExecutionLedger.open_reader(exec_dir)
    with ExecutionLedger.open_writer(exec_dir, policy) as led:
        assert led.conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert led.intent("int-1")["purpose"] == "entry"
        assert led.stop_mode()["mode"] == NORMAL
        with pytest.raises(sqlite3.IntegrityError, match="terms never change"):
            with led.tx() as db:
                db.execute("UPDATE intents SET purpose = 'exit'")
    with ExecutionLedger.open_reader(exec_dir) as led:
        assert led.intent("int-1")["purpose"] == "entry"


# -- CLI ---------------------------------------------------------------------------------


def test_cli_sets_and_shows_the_stop_mode_without_a_broker(env, exec_dir, policy, capsys):
    run_env = {**env, EXECUTION_DIR_ENV: str(exec_dir)}
    code = execution_cli.main(["stop-mode", "--set", "ENTRIES_HALTED", "--by", "operator-a", "--reason", "review"],
                              env=run_env)
    out = capsys.readouterr().out
    assert code == 0
    assert "No order was cancelled and no position closed" in out
    assert execution_cli.main(["stop-mode"], env=run_env) == 0
    assert "ENTRIES_HALTED" in capsys.readouterr().out
    assert execution_cli.main(["status"], env=run_env) == 0
    out = capsys.readouterr().out
    assert "stop mode: ENTRIES_HALTED" in out and "held shares (ledger): none" in out


def test_cli_refuses_an_unlisted_operator_or_a_missing_reason(env, exec_dir, policy, capsys):
    run_env = {**env, EXECUTION_DIR_ENV: str(exec_dir)}
    assert execution_cli.main(["stop-mode", "--set", "NORMAL", "--by", "mallory", "--reason", "x"], env=run_env) == 2
    assert execution_cli.main(["stop-mode", "--set", "NORMAL", "--by", "operator-a"], env=run_env) == 2
    assert "error" in capsys.readouterr().err


def test_cli_cannot_set_a_mode_without_an_enabled_policy(env, tmp_path, capsys):
    run_env = {**env, EXECUTION_DIR_ENV: str(tmp_path / "none")}
    assert execution_cli.main(["stop-mode", "--set", "FROZEN", "--by", "operator-a", "--reason", "x"],
                              env=run_env) == 2
    assert "disabled" in capsys.readouterr().err


def test_policy_requires_the_09c_limits(env, exec_dir):
    from execution_fakes import policy_doc

    from hermes_trading_runtime.execution.policy import ExecutionPolicyError

    for name in ("max_daily_loss", "max_gross_exposure", "protective_stop_bps", "max_limit_below_bid_bps"):
        doc = policy_doc()
        del doc["limits"][name]
        write_policy(exec_dir, doc)
        with pytest.raises(ExecutionPolicyError, match=name):
            load_execution_policy({**env, EXECUTION_DIR_ENV: str(exec_dir)})


def test_write_policy_helper_still_matches(policy):
    assert policy.limits.protective_stop_bps == 500
    assert str(policy.limits.max_daily_loss) == "1500"
