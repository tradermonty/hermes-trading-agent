"""HERMES-09a: execution intents, the ledger, and the checks before a send.

Only a fake sender is used. Nothing here reaches a broker.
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
    FakeOrderSender,
    SendFailed,
    authorization,
    circuit_report,
    context,
    discipline_report,
    policy_doc,
    request,
    write_policy,
)

from hermes_trading_runtime.execution.entry import EntryRefused, prepare_entry, send_prepared
from hermes_trading_runtime.execution.gate import AccountView, Quote, Reconciliation
from hermes_trading_runtime.execution.ledger import (
    ExecutionLedger,
    LedgerBindingError,
    LedgerBusy,
    LedgerError,
)
from hermes_trading_runtime.execution.policy import EXECUTION_DIR_ENV, load_execution_policy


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


def _count(ledger, table):
    return ledger.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608 - test table names


def _refused(ledger, policy, req, ctx, now=NOW):
    with pytest.raises(EntryRefused) as exc:
        prepare_entry(ledger, policy, req, ctx, now=now)
    assert _count(ledger, "intents") == 0
    return " | ".join(exc.value.reasons)


# --- a research ticket's APPROVED is not an order --------------------------


def test_approved_research_ticket_without_execution_authorization_is_refused(ledger, policy):
    req = request(authorization=None, research_ticket_id="TKT-20261207-abc123")
    sender = FakeOrderSender()
    reasons = _refused(ledger, policy, req, context())
    assert "no execution authorization" in reasons
    assert "APPROVED" in reasons
    assert sender.sent == []
    refusal = ledger.conn.execute("SELECT request_json, reasons_json FROM refusals").fetchone()
    assert "TKT-20261207-abc123" in refusal["request_json"]


def test_entry_request_has_no_ticket_status_to_lean_on():
    """The request type carries only the ticket id, never its review state."""
    from hermes_trading_runtime.execution.gate import EntryRequest

    assert "research_ticket_id" in EntryRequest.__dataclass_fields__
    assert not [f for f in EntryRequest.__dataclass_fields__ if "status" in f or "approv" in f]


def test_authorization_from_an_unlisted_operator_is_refused(ledger, policy):
    req = request()
    req = replace(req, authorization=replace(req.authorization, authorized_by="someone-else"))
    assert "not in authorized_operators" in _refused(ledger, policy, req, context())


@pytest.mark.parametrize(
    "change",
    [{"symbol": "MSFT"}, {"quantity": 11}, {"limit_price": Decimal("100.11")}, {"request_id": "req-2"}],
)
def test_authorization_must_cover_exactly_this_order(ledger, policy, change):
    req = replace(request(), authorization=authorization(**change))
    assert "authorization does not cover" in _refused(ledger, policy, req, context())


def test_expired_authorization_is_refused(ledger, policy):
    req = replace(request(), authorization=authorization(authorized_at=NOW - timedelta(minutes=31)))
    assert "authorization expired" in _refused(ledger, policy, req, context())


# --- disabled / binding -------------------------------------------------------


def test_disabled_policy_has_no_writer(env, exec_dir):
    write_policy(exec_dir, policy_doc(enabled=False))
    state = load_execution_policy({**env, EXECUTION_DIR_ENV: str(exec_dir)})
    with pytest.raises(LedgerError, match="disabled"):
        ExecutionLedger.open_writer(exec_dir, state.policy)


def test_ledger_binds_to_one_account_and_strategy(env, exec_dir, policy):
    with ExecutionLedger.open_writer(exec_dir, policy):
        pass
    other = replace(policy, account_id="PA-OTHER")
    with pytest.raises(LedgerBindingError, match="PA-OTHER"):
        ExecutionLedger.open_writer(exec_dir, other)
    other = replace(policy, strategy="vcp_intraday")
    with pytest.raises(LedgerBindingError, match="vcp_intraday"):
        ExecutionLedger.open_writer(exec_dir, other)


def test_account_view_of_another_account_is_refused(ledger, policy):
    ctx = context()
    ctx = replace(ctx, account=replace(ctx.account, account_id="PA-OTHER"))
    assert "bound to" in _refused(ledger, policy, request(), ctx)


def test_live_account_view_is_refused(ledger, policy):
    ctx = context()
    ctx = replace(ctx, account=replace(ctx.account, environment="live"))
    assert "paper" in _refused(ledger, policy, request(), ctx)


def test_blocked_account_is_refused(ledger, policy):
    ctx = context()
    ctx = replace(ctx, account=replace(ctx.account, trading_blocked=True))
    assert "blocked" in _refused(ledger, policy, request(), ctx)


# --- reconciliation -----------------------------------------------------------


@pytest.mark.parametrize(
    ("complete", "attributed", "text"),
    [(False, True, "not complete"), (True, False, "not attributed"), (False, False, "not complete")],
)
def test_no_new_entry_without_complete_and_attributed_reconciliation(ledger, policy, complete, attributed, text):
    ctx = replace(
        context(),
        reconciliation=Reconciliation(
            account_id=ACCOUNT_ID, complete=complete, attributed=attributed, checked_at=NOW - timedelta(minutes=1)
        ),
    )
    assert text in _refused(ledger, policy, request(), ctx)


def test_missing_reconciliation_is_refused(ledger, policy):
    assert "reconciliation" in _refused(ledger, policy, request(), replace(context(), reconciliation=None))


def test_reconciliation_of_another_account_or_stale_is_refused(ledger, policy):
    rec = Reconciliation(account_id="PA-OTHER", complete=True, attributed=True, checked_at=NOW)
    assert "reconciliation" in _refused(ledger, policy, request(), replace(context(), reconciliation=rec))
    rec = Reconciliation(account_id=ACCOUNT_ID, complete=True, attributed=True, checked_at=NOW - timedelta(hours=2))
    assert "reconciliation" in _refused(ledger, policy, request(), replace(context(), reconciliation=rec))


# --- order shape ------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "text"),
    [
        ({"side": "sell"}, "long entries"),
        ({"symbol": "aapl"}, "symbol"),
        ({"symbol": "BTC/USD"}, "symbol"),
        ({"quantity": 0}, "quantity"),
        ({"quantity": 501}, "max_quantity"),
        ({"limit_price": Decimal("0")}, "limit_price"),
        ({"limit_price": Decimal("100.101")}, "limit_price"),
        ({"strategy": "vcp_intraday"}, "strategy"),
    ],
)
def test_order_shape_is_checked(ledger, policy, change, text):
    assert text in _refused(ledger, policy, request(**change), context())


def test_float_prices_are_refused(ledger, policy):
    req = request(limit_price=100.1)
    assert "limit_price" in _refused(ledger, policy, req, context())


# --- quote --------------------------------------------------------------------


def test_stale_quote_is_refused(ledger, policy):
    ctx = replace(context(), quote=Quote(symbol="AAPL", bid=Decimal("100"), ask=Decimal("100.05"), as_of=NOW - timedelta(seconds=16)))
    assert "quote" in _refused(ledger, policy, request(), ctx)


def test_quote_for_another_symbol_or_missing_is_refused(ledger, policy):
    ctx = replace(context(), quote=Quote(symbol="MSFT", bid=Decimal("100"), ask=Decimal("100.05"), as_of=NOW))
    assert "quote" in _refused(ledger, policy, request(), ctx)
    assert "quote" in _refused(ledger, policy, request(), replace(context(), quote=None))


def test_limit_far_above_ask_is_refused(ledger, policy):
    # 25 bps above 100.05 is 100.300125
    req = request(limit_price=Decimal("100.31"))
    assert "above the ask" in _refused(ledger, policy, req, context())


def test_crossed_quote_is_refused(ledger, policy):
    ctx = replace(context(), quote=Quote(symbol="AAPL", bid=Decimal("100.10"), ask=Decimal("100.05"), as_of=NOW))
    assert "quote" in _refused(ledger, policy, request(), ctx)


# --- money and exposure ------------------------------------------------------


def test_order_notional_over_limit_is_refused(ledger, policy):
    req = request(quantity=20, limit_price=Decimal("100.10"))  # 2002 > 2000
    assert "max_order_notional" in _refused(ledger, policy, req, context())


def test_buying_power_net_of_reservations_is_checked(ledger, policy):
    ctx = context()
    ctx = replace(ctx, account=replace(ctx.account, buying_power=Decimal("1000")))
    assert "buying power" in _refused(ledger, policy, request(), ctx)


def test_equity_floor_from_the_broker_is_checked(ledger, policy):
    ctx = context()
    ctx = replace(ctx, account=replace(ctx.account, equity=Decimal("19999.99")))
    assert "min_equity" in _refused(ledger, policy, request(), ctx)


def test_stale_account_view_is_refused(ledger, policy):
    ctx = context()
    ctx = replace(ctx, account=replace(ctx.account, observed_at=NOW - timedelta(seconds=61)))
    assert "account view" in _refused(ledger, policy, request(), ctx)


def test_reservations_add_up_across_intents(ledger, policy):
    symbols = ["AAPL", "MSFT", "NVDA"]
    for i, sym in enumerate(symbols[:2]):
        req = request(request_id=f"req-{i}", symbol=sym, quantity=19, limit_price=Decimal("100.00"))
        ctx = replace(context(), quote=Quote(symbol=sym, bid=Decimal("99.9"), ask=Decimal("100"), as_of=NOW))
        ctx = replace(ctx, discipline_gate=discipline_report(symbol=sym))
        prepare_entry(ledger, policy, req, ctx, now=NOW)
    assert ledger.reserved_notional() == Decimal("3800")
    # third would reserve 5700 > 5000; but daily entries (2) also stop it
    req = request(request_id="req-9", symbol="NVDA", quantity=19, limit_price=Decimal("100.00"))
    ctx = replace(context(), quote=Quote(symbol="NVDA", bid=Decimal("99.9"), ask=Decimal("100"), as_of=NOW))
    ctx = replace(ctx, discipline_gate=discipline_report(symbol="NVDA"))
    with pytest.raises(EntryRefused) as exc:
        prepare_entry(ledger, policy, req, ctx, now=NOW)
    reasons = " | ".join(exc.value.reasons)
    assert "max_reserved_notional" in reasons
    assert "max_new_entries_per_day" in reasons


def test_open_positions_limit_counts_holdings_and_pending_intents(ledger, policy):
    ctx = context()
    ctx = replace(ctx, account=replace(ctx.account, positions={"MSFT": Decimal("5"), "NVDA": Decimal("1"), "TSLA": Decimal("2")}))
    assert "max_open_positions" in _refused(ledger, policy, request(), ctx)


# --- duplicates ---------------------------------------------------------------


def test_existing_position_open_order_or_intent_in_the_symbol_is_refused(ledger, policy):
    ctx = context()
    held = replace(ctx, account=replace(ctx.account, positions={"AAPL": Decimal("3")}))
    assert "already holds" in _refused(ledger, policy, request(), held)
    open_order = replace(ctx, account=replace(ctx.account, open_order_symbols=frozenset({"AAPL"})))
    assert "open broker order" in _refused(ledger, policy, request(), open_order)
    prepare_entry(ledger, policy, request(), ctx, now=NOW)
    with pytest.raises(EntryRefused) as exc:
        prepare_entry(ledger, policy, request(request_id="req-2"), ctx, now=NOW)
    assert "active intent" in " | ".join(exc.value.reasons)


def test_same_request_id_returns_the_same_intent(ledger, policy):
    first = prepare_entry(ledger, policy, request(), context(), now=NOW)
    again = prepare_entry(ledger, policy, request(), context(), now=NOW + timedelta(seconds=5))
    assert again["intent_id"] == first["intent_id"]
    assert again["client_order_id"] == first["client_order_id"]
    assert _count(ledger, "intents") == 1


def test_same_request_id_with_other_terms_is_a_conflict(ledger, policy):
    prepare_entry(ledger, policy, request(), context(), now=NOW)
    with pytest.raises(EntryRefused, match="request_id"):
        prepare_entry(ledger, policy, request(quantity=9), context(), now=NOW)


# --- CTS gate reports: JSON status, not exit codes --------------------------


@pytest.mark.parametrize("decision", ["REVIEW_REQUIRED", "NO_GO", "NO_ACTIONABLE_ORDERS", "go", ""])
def test_discipline_gate_must_say_go(ledger, policy, decision):
    ctx = replace(context(), discipline_gate=discipline_report(decision=decision))
    assert "discipline" in _refused(ledger, policy, request(), ctx)


def test_discipline_gate_must_cover_this_symbol(ledger, policy):
    ctx = replace(context(), discipline_gate=discipline_report(symbol="MSFT"))
    assert "discipline" in _refused(ledger, policy, request(), ctx)


def test_discipline_gate_missing_or_stale_is_refused(ledger, policy):
    assert "discipline" in _refused(ledger, policy, request(), replace(context(), discipline_gate=None))
    stale = discipline_report(generated_at=(NOW - timedelta(minutes=61)).isoformat())
    assert "discipline" in _refused(ledger, policy, request(), replace(context(), discipline_gate=stale))
    naive = discipline_report(generated_at="2026-12-07T09:55:00")
    assert "discipline" in _refused(ledger, policy, request(), replace(context(), discipline_gate=naive))


@pytest.mark.parametrize("recommendation", ["COOLDOWN", "HALTED", None])
def test_circuit_breaker_must_allow_trading(ledger, policy, recommendation):
    ctx = replace(context(), circuit_breaker=circuit_report(recommendation=recommendation))
    assert "circuit breaker" in _refused(ledger, policy, request(), ctx)


def test_circuit_breaker_with_partial_data_is_refused(ledger, policy):
    ctx = replace(context(), circuit_breaker=circuit_report(data_quality="PARTIAL"))
    assert "circuit breaker" in _refused(ledger, policy, request(), ctx)


def _reasons(ledger, policy, req, ctx):
    with pytest.raises(EntryRefused) as exc:
        prepare_entry(ledger, policy, req, ctx, now=NOW)
    return exc.value.reasons


def test_partial_journal_is_refused(ledger, policy):
    partial = replace(context(), circuit_breaker=circuit_report(data_quality="PARTIAL"))
    assert _reasons(ledger, policy, request(), partial) == ["circuit breaker data_quality is 'PARTIAL', not OK"]


def test_empty_journal_is_refused_not_taken_as_a_healthy_account(ledger, policy):
    """CTS says EMPTY_STATE for no theses and for a missing state dir alike."""
    ctx = replace(
        context(), circuit_breaker=circuit_report(data_quality="EMPTY_STATE", metrics={"theses_scanned": 0})
    )
    reasons = _reasons(ledger, policy, request(), ctx)
    assert len(reasons) == 1
    assert "EMPTY_STATE" in reasons[0]
    assert _count(ledger, "intents") == 0


def test_breaker_allowing_trading_does_not_waive_the_broker_equity_floor(ledger, policy):
    ctx = context()
    low = replace(ctx, account=replace(ctx.account, equity=Decimal("1000"), last_equity=Decimal("1000")))
    assert _reasons(ledger, policy, request(), low) == ["broker equity 1000 is below min_equity 20000"]


def test_a_healthy_context_prepares_with_no_reasons(ledger, policy):
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    assert intent["status"] == "PREPARED"
    assert intent["notes"] == []


# --- persisted before sent ---------------------------------------------------


def test_intent_and_client_order_id_are_committed_before_the_send(ledger, policy, exec_dir):
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    assert intent["status"] == "PREPARED"
    assert intent["client_order_id"]
    sender = FakeOrderSender(ledger_path=ledger.path)
    result = send_prepared(ledger, policy, intent["intent_id"], sender, context(), now=NOW + timedelta(seconds=2))
    assert len(sender.sent) == 1
    seen = sender.ledger_rows_at_send[0]
    assert seen == {"intent_id": intent["intent_id"], "client_order_id": intent["client_order_id"], "status": "SUBMITTING"}
    assert sender.sent[0].client_order_id == intent["client_order_id"]
    assert result["status"] == "SUBMITTED"
    assert result["broker_order_id"] == "broker-1"


def test_prepare_does_not_send(ledger, policy):
    sender = FakeOrderSender()
    prepare_entry(ledger, policy, request(), context(), now=NOW)
    assert sender.sent == []


def test_a_failed_send_is_unknown_and_is_never_resent(ledger, policy):
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    sender = FakeOrderSender(ledger_path=ledger.path, fail=SendFailed("timeout"))
    result = send_prepared(ledger, policy, intent["intent_id"], sender, context(), now=NOW)
    assert result["status"] == "SUBMIT_UNKNOWN"
    assert "timeout" in result["detail"]
    with pytest.raises(EntryRefused, match="SUBMIT_UNKNOWN"):
        send_prepared(ledger, policy, intent["intent_id"], sender, context(), now=NOW)
    assert len(sender.sent) == 1
    # a new request for the same symbol is refused while the first is unresolved
    with pytest.raises(EntryRefused) as exc:
        prepare_entry(ledger, policy, request(request_id="req-2"), context(), now=NOW)
    assert "active intent" in " | ".join(exc.value.reasons)


def test_a_submitted_intent_is_not_sent_twice(ledger, policy):
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    sender = FakeOrderSender()
    send_prepared(ledger, policy, intent["intent_id"], sender, context(), now=NOW)
    with pytest.raises(EntryRefused, match="SUBMITTED"):
        send_prepared(ledger, policy, intent["intent_id"], sender, context(), now=NOW)
    assert len(sender.sent) == 1


def test_checks_are_repeated_right_before_the_send(ledger, policy):
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    sender = FakeOrderSender()
    later = NOW + timedelta(seconds=30)  # the quote in context() is now 33 s old
    with pytest.raises(EntryRefused) as exc:
        send_prepared(ledger, policy, intent["intent_id"], sender, context(), now=later)
    assert "quote" in " | ".join(exc.value.reasons)
    assert sender.sent == []
    assert ledger.intent(intent["intent_id"])["status"] == "PREPARED"
    events = ledger.events(intent["intent_id"])
    assert events[-1]["kind"] == "recheck_refused"


def test_recheck_does_not_count_the_intent_against_itself(ledger, policy):
    # the reservation and the active intent of this very intent do not block its own send
    intent = prepare_entry(ledger, policy, request(quantity=19, limit_price=Decimal("100.00")), context(
        quote=Quote(symbol="AAPL", bid=Decimal("99.9"), ask=Decimal("100"), as_of=NOW)), now=NOW)
    ctx = replace(context(), quote=Quote(symbol="AAPL", bid=Decimal("99.9"), ask=Decimal("100"), as_of=NOW))
    ctx = replace(ctx, account=replace(ctx.account, buying_power=Decimal("1900")))
    result = send_prepared(ledger, policy, intent["intent_id"], FakeOrderSender(), ctx, now=NOW)
    assert result["status"] == "SUBMITTED"


def test_send_rechecks_the_policy_that_prepared_it(ledger, policy):
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    changed = replace(policy, sha256="0" * 64)
    with pytest.raises(EntryRefused, match="policy changed"):
        send_prepared(ledger, changed, intent["intent_id"], FakeOrderSender(), context(), now=NOW)


def test_abandon_releases_the_reservation(ledger, policy):
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    assert ledger.reserved_notional() == Decimal("1001.0")
    ledger.abandon(intent["intent_id"], by="operator-a", reason="changed my mind", now=NOW)
    assert ledger.reserved_notional() == 0
    with pytest.raises(EntryRefused, match="ABANDONED"):
        send_prepared(ledger, policy, intent["intent_id"], FakeOrderSender(), context(), now=NOW)


def test_only_prepared_intents_can_be_abandoned(ledger, policy):
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    send_prepared(ledger, policy, intent["intent_id"], FakeOrderSender(fail=SendFailed("x")), context(), now=NOW)
    with pytest.raises(LedgerError, match="SUBMIT_UNKNOWN"):
        ledger.abandon(intent["intent_id"], by="operator-a", reason="x", now=NOW)


# --- single writer, append-only history --------------------------------------


def test_a_second_writer_is_refused(exec_dir, policy):
    with ExecutionLedger.open_writer(exec_dir, policy):
        with pytest.raises(LedgerBusy):
            ExecutionLedger.open_writer(exec_dir, policy)
    with ExecutionLedger.open_writer(exec_dir, policy):
        pass  # released on close


def test_reader_does_not_take_the_writer_lock(exec_dir, policy):
    with ExecutionLedger.open_writer(exec_dir, policy) as writer:
        prepare_entry(writer, policy, request(), context(), now=NOW)
        with ExecutionLedger.open_reader(exec_dir) as reader:
            assert len(reader.intents()) == 1
            with pytest.raises(LedgerError, match="read-only"):
                reader.abandon("x", by="a", reason="b", now=NOW)


def test_history_tables_are_append_only(ledger, policy):
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    with pytest.raises(EntryRefused):  # leaves one refusal row
        prepare_entry(ledger, policy, request(request_id="req-x", authorization=None), context(), now=NOW)
    assert _count(ledger, "refusals") == 1
    for statement in (
        "UPDATE intent_events SET kind = 'x'",
        "DELETE FROM intent_events",
        "DELETE FROM intents",
        "UPDATE intents SET client_order_id = 'x'",
        "UPDATE intents SET quantity = '1'",
        "DELETE FROM refusals",
    ):
        with pytest.raises(sqlite3.DatabaseError):
            ledger.conn.execute(statement)
    assert ledger.intent(intent["intent_id"])["client_order_id"] == intent["client_order_id"]


def test_ledger_file_is_private(ledger):
    assert (ledger.path.stat().st_mode & 0o777) == 0o600
    assert (ledger.directory.stat().st_mode & 0o777) == 0o700


def test_client_order_ids_are_unique_and_short(ledger, policy):
    ids = set()
    for i, sym in enumerate(["AAPL", "MSFT"]):
        ctx = replace(context(), quote=Quote(symbol=sym, bid=Decimal("100"), ask=Decimal("100.05"), as_of=NOW),
                      discipline_gate=discipline_report(symbol=sym))
        intent = prepare_entry(ledger, policy, request(request_id=f"r{i}", symbol=sym), ctx, now=NOW)
        ids.add(intent["client_order_id"])
        assert len(intent["client_order_id"]) <= 48  # Alpaca's limit
    assert len(ids) == 2


def test_new_entries_per_day_use_the_new_york_date(ledger, policy):
    # 2026-12-07 04:30 UTC is still 2026-12-06 in New York
    early = NOW.replace(hour=4, minute=30)
    for i, sym in enumerate(["AAPL", "MSFT"]):
        ctx = replace(
            context(),
            account=replace(context().account, observed_at=early),
            reconciliation=Reconciliation(account_id=ACCOUNT_ID, complete=True, attributed=True, checked_at=early),
            quote=Quote(symbol=sym, bid=Decimal("100"), ask=Decimal("100.05"), as_of=early),
            discipline_gate=discipline_report(symbol=sym, generated_at=early.isoformat(), as_of=early.isoformat()),
            circuit_breaker=circuit_report(generated_at=early.isoformat(), as_of_date="2026-12-06"),
        )
        req = replace(request(request_id=f"r{i}", symbol=sym), authorization=authorization(
            request_id=f"r{i}", symbol=sym, authorized_at=early))
        prepare_entry(ledger, policy, req, ctx, now=early)
    ctx = replace(context(), quote=Quote(symbol="NVDA", bid=Decimal("100"), ask=Decimal("100.05"), as_of=NOW),
                  discipline_gate=discipline_report(symbol="NVDA"))
    intent = prepare_entry(ledger, policy, request(request_id="r9", symbol="NVDA"), ctx, now=NOW)
    assert intent["status"] == "PREPARED"


def test_account_view_type_has_no_order_methods():
    assert not [name for name in dir(AccountView) if "order" in name and callable(getattr(AccountView, name))]


# --- review follow-ups ---------------------------------------------------------


def test_reports_for_another_day_are_refused(ledger, policy):
    old_gate = discipline_report(as_of="2026-12-06")
    assert "as_of" in _refused(ledger, policy, request(), replace(context(), discipline_gate=old_gate))
    old_breaker = circuit_report(as_of_date="2026-12-06")
    assert "as_of_date" in _refused(ledger, policy, request(), replace(context(), circuit_breaker=old_breaker))
    no_date = circuit_report()
    del no_date["as_of_date"]
    assert "as_of_date" in _refused(ledger, policy, request(), replace(context(), circuit_breaker=no_date))


def test_reconciliation_has_its_own_age_limit(ledger, policy):
    rec = Reconciliation(account_id=ACCOUNT_ID, complete=True, attributed=True, checked_at=NOW - timedelta(seconds=301))
    assert "max_reconciliation_age_seconds" in _refused(ledger, policy, request(), replace(context(), reconciliation=rec))


def test_an_intent_from_an_earlier_new_york_day_is_not_sent(ledger, policy):
    # 23:50 New York on 12-07, sent at 00:10 on 12-08
    late = NOW.replace(day=8, hour=4, minute=50)
    ctx = replace(
        context(),
        account=replace(context().account, observed_at=late),
        reconciliation=Reconciliation(account_id=ACCOUNT_ID, complete=True, attributed=True, checked_at=late),
        quote=Quote(symbol="AAPL", bid=Decimal("100"), ask=Decimal("100.05"), as_of=late),
        discipline_gate=discipline_report(generated_at=late.isoformat(), as_of=late.isoformat()),
        circuit_breaker=circuit_report(generated_at=late.isoformat(), as_of_date="2026-12-07"),
    )
    req = replace(request(), authorization=authorization(authorized_at=late))
    intent = prepare_entry(ledger, policy, req, ctx, now=late)
    after = late + timedelta(minutes=20)
    sender = FakeOrderSender()
    with pytest.raises(EntryRefused, match="prepared for 2026-12-07"):
        send_prepared(ledger, policy, intent["intent_id"], sender, ctx, now=after)
    assert sender.sent == []


def test_exponent_prices_are_stored_and_sent_in_plain_form(ledger, policy):
    req = request(limit_price=Decimal("1.0005E+2"))
    intent = prepare_entry(ledger, policy, req, context(), now=NOW)
    assert intent["limit_price"] == "100.05"
    assert "E" not in intent["notional"]
    sender = FakeOrderSender()
    send_prepared(ledger, policy, intent["intent_id"], sender, context(), now=NOW)
    assert format(sender.sent[0].limit_price, "f") == "100.05"


def test_absurd_prices_are_refused_not_raised(ledger, policy):
    assert "limit_price" in _refused(ledger, policy, request(limit_price=Decimal("1E+30")), context())


def test_a_new_intent_must_match_the_binding(ledger, policy):
    prepare_entry(ledger, policy, request(), context(), now=NOW)
    row = dict(ledger.intents()[0])
    row.update(intent_id="int-x", client_order_id="hte-x", request_id="req-x", account_id="PA-OTHER")
    cols = ", ".join(row)
    with pytest.raises(sqlite3.DatabaseError, match="binding"):
        ledger.conn.execute(f"INSERT INTO intents ({cols}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
    row.update(account_id=ACCOUNT_ID, status="SUBMITTED")
    with pytest.raises(sqlite3.DatabaseError, match="PREPARED"):
        ledger.conn.execute(f"INSERT INTO intents ({cols}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


class _Crash(BaseException):
    pass


def test_a_crash_after_submitting_keeps_the_intent_reserved_and_unsent(exec_dir, policy):
    with ExecutionLedger.open_writer(exec_dir, policy) as led:
        intent = prepare_entry(led, policy, request(), context(), now=NOW)
        with pytest.raises(_Crash):
            send_prepared(led, policy, intent["intent_id"], FakeOrderSender(fail=_Crash()), context(), now=NOW)
    with ExecutionLedger.open_writer(exec_dir, policy) as led:
        assert led.intent(intent["intent_id"])["status"] == "SUBMITTING"
        assert led.reserved_notional() == Decimal("1001")
        with pytest.raises(EntryRefused, match="SUBMITTING"):
            send_prepared(led, policy, intent["intent_id"], FakeOrderSender(), context(), now=NOW)
        with pytest.raises(EntryRefused) as exc:
            prepare_entry(led, policy, request(request_id="req-2"), context(), now=NOW)
        assert "active intent" in " | ".join(exc.value.reasons)
