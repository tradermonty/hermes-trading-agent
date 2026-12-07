"""Exits of held shares (HERMES-09c): CTS exit evaluation, protective stops, partial holdings.

The exit decision belongs to CTS ``exit-manager`` (pinned revision). This
module reads its JSON; it does not compute stop loss, take profit, trailing
stops or timeouts itself. The one rule computed here is the mechanical
protective stop (``protection``), a broker-price floor below the average
entry price that does not depend on CTS.

* ``read_exit_report`` reads the exit-manager JSON by its fields, never by
  the process exit code. Every position must carry ``decision`` ``SELL`` or
  ``HOLD`` and a reason; anything else (another word, a missing field, counts
  that do not add up, a symbol twice) makes the report unusable. A report
  that does not mention a held symbol is not a HOLD for it.
* ``plan_exits`` lists what could be done: protective stops first, then CTS
  ``SELL`` decisions. It sends nothing and prepares nothing.
* ``prepare_exit`` commits a sell intent for shares this component holds:
  at most the smaller of what the ledger attributes to it and what the
  broker shows, as whole shares. It refuses while an entry order for the
  symbol is still working (cancel it with ``lifecycle.cancel_intent`` and
  reconcile first) or another exit is active. A protective-stop exit needs
  no operator authorization, but the stop must hold on the fresh quote; a
  CTS or operator exit needs an execution authorization covering it.
* ``send_prepared_exit`` re-checks and sends once, like an entry. Partial
  fills, unknown submissions, cancels and recovery are ``lifecycle``.

Exits do not need the pre-trade discipline gate or the circuit breaker to
say GO: those gate new risk, and an exit reduces it. They do need a fresh,
bound account view and a fresh quote. ``FROZEN`` stops exits too;
``ENTRIES_HALTED`` does not.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation

from .entry import EntryRefused, OrderSender, send_once
from .gate import (
    MAX_PRICE,
    SYMBOL,
    AccountView,
    ExecutionAuthorization,
    GateResult,
    Quote,
    _check_account,
    _check_authorization,
    _fresh,
)
from .ledger import UNSETTLED, ExecutionLedger, market_date, parse_iso
from .policy import ExecutionPolicy
from .protection import FROZEN, PROTECTIVE_STOP_RULE, current_price, entry_costs, stop_price

EXIT_DECISIONS = ("SELL", "HOLD")
CTS_EXIT = "cts_exit"
PROTECTIVE_STOP = "protective_stop"
OPERATOR_EXIT = "operator"
EXIT_REASONS = (CTS_EXIT, PROTECTIVE_STOP, OPERATOR_EXIT)
# Entry statuses whose order may still buy shares: no exit while one is open.
_WORKING_ENTRY = ("PREPARED", *UNSETTLED, "CONFLICT")


class ExitReportInvalid(ValueError):
    """The CTS exit-manager JSON cannot be read as a decision for every position."""


class ExitRefused(EntryRefused):
    """The exit was refused; the reasons say why. Nothing was sent."""


@dataclass(frozen=True)
class ExitDecision:
    symbol: str
    decision: str
    reason: str
    quantity: Decimal


@dataclass(frozen=True)
class ExitReport:
    """A read exit-manager report. ``evaluated_at`` is when the caller ran it (CTS writes no time)."""

    evaluated_at: datetime
    profile: str | None
    decisions: Mapping[str, ExitDecision]


@dataclass(frozen=True)
class ExitRequest:
    request_id: str
    strategy: str
    symbol: str
    quantity: int
    limit_price: Decimal
    reason: str
    authorization: ExecutionAuthorization | None
    side: str = "sell"
    research_ticket_id: str | None = None


@dataclass(frozen=True)
class ExitContext:
    account: AccountView | None
    quote: Quote | None
    exit_report: ExitReport | None = None


@dataclass(frozen=True)
class PlannedExit:
    symbol: str
    quantity: int
    reason: str
    detail: str
    needs_authorization: bool


@dataclass
class ExitPlan:
    stop_mode: str
    exits: list[PlannedExit] = field(default_factory=list)
    # Held symbols with no usable decision: the report is missing, stale, or silent on them.
    undecided: list[str] = field(default_factory=list)
    # Held symbols where no exit can be prepared now, with the reason.
    blocked: list[str] = field(default_factory=list)
    # Ledger and broker disagree on the shares held.
    mismatches: list[str] = field(default_factory=list)
    unchecked_stops: list[str] = field(default_factory=list)


def _number(value: object, where: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise ExitReportInvalid(f"{where}={value!r} is not a number")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ExitReportInvalid(f"{where}={value!r} is not a number") from None
    if not number.is_finite():
        raise ExitReportInvalid(f"{where}={value!r} is not finite")
    return number


def read_exit_report(data: object, *, evaluated_at: datetime) -> ExitReport:
    """Read CTS exit-manager JSON (``decisions`` with ``SELL``/``HOLD`` per position)."""
    if not isinstance(evaluated_at, datetime) or evaluated_at.tzinfo is None:
        raise ExitReportInvalid("evaluated_at must be a timezone-aware time: exit-manager output carries none")
    if not isinstance(data, Mapping):
        raise ExitReportInvalid("exit report is not a JSON object")
    decisions = data.get("decisions")
    if not isinstance(decisions, list):
        raise ExitReportInvalid("exit report has no decisions list")
    for key in ("total_positions", "sells", "holds"):
        if isinstance(data.get(key), bool) or not isinstance(data.get(key), int):
            raise ExitReportInvalid(f"exit report {key} is missing or not an integer")
    read: dict[str, ExitDecision] = {}
    for i, item in enumerate(decisions):
        where = f"decisions[{i}]"
        if not isinstance(item, Mapping):
            raise ExitReportInvalid(f"{where} is not an object")
        symbol = item.get("symbol")
        if not isinstance(symbol, str) or not SYMBOL.match(symbol):
            raise ExitReportInvalid(f"{where}.symbol={symbol!r} is not a US equity/ETF ticker")
        if symbol in read:
            raise ExitReportInvalid(f"{symbol} appears twice in the exit report")
        decision = item.get("decision")
        if decision not in EXIT_DECISIONS:
            raise ExitReportInvalid(f"{where}.decision={decision!r} is not SELL or HOLD")
        reason = item.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ExitReportInvalid(f"{where}.reason is missing")
        if decision == "SELL" and reason == "none":
            raise ExitReportInvalid(f"{where} says SELL with reason 'none'")
        qty = _number(item.get("qty"), f"{where}.qty")
        if qty <= 0:
            raise ExitReportInvalid(f"{where}.qty={qty} must be positive (long positions only)")
        read[symbol] = ExitDecision(symbol, decision, reason, qty)
    sells = sum(1 for d in read.values() if d.decision == "SELL")
    if data["total_positions"] != len(read) or data["sells"] != sells or data["holds"] != len(read) - sells:
        raise ExitReportInvalid(
            f"exit report counts (total {data['total_positions']}, sells {data['sells']}, holds {data['holds']}) "
            f"do not match its decisions ({len(read)}, {sells}, {len(read) - sells})"
        )
    profile = data.get("profile") if isinstance(data.get("profile"), str) else None
    return ExitReport(evaluated_at=evaluated_at, profile=profile, decisions=read)


def report_is_fresh(policy: ExecutionPolicy, report: ExitReport | None, now: datetime) -> bool:
    if report is None:
        return False
    return _fresh(report.evaluated_at, now, timedelta(minutes=policy.limits.max_gate_report_age_minutes))


def sellable(ledger: ExecutionLedger, account: AccountView | None, symbol: str) -> tuple[int, str | None]:
    """Whole shares this component may sell: min(ledger attributed, broker position), and any mismatch."""
    held = ledger.holdings().get(symbol, Decimal(0))
    broker = account.positions.get(symbol, Decimal(0)) if account is not None else Decimal(0)
    mismatch = None
    if account is not None and broker != held:
        mismatch = f"{symbol}: ledger attributes {held} shares, the broker shows {broker}"
    shares = min(held, broker)
    return (int(shares.to_integral_value(rounding=ROUND_DOWN)) if shares > 0 else 0), mismatch


def _blocking_intents(ledger: ExecutionLedger, symbol: str, exclude: str | None = None) -> list[str]:
    found = []
    for row in ledger.intents():
        if row["symbol"] != symbol or row["intent_id"] == exclude:
            continue
        if row["purpose"] == "entry" and row["status"] in _WORKING_ENTRY:
            found.append(
                f"entry intent {row['intent_id']} is {row['status']}: cancel its order (lifecycle.cancel_intent) and "
                "reconcile until it is final before an exit"
            )
        elif row["purpose"] == "exit" and row["status"] in ("PREPARED", *UNSETTLED, "CONFLICT"):
            found.append(f"exit intent {row['intent_id']} is already {row['status']}")
    return found


def _open_order_block(account: AccountView | None, symbol: str) -> list[str]:
    """A broker order already working on the symbol. Our own intents for it are blocked separately,
    and an exit is prepared only when none of ours is active, so any open order here is another one
    (for example a sell the operator placed by hand) that could cover the same shares."""
    if account is not None and symbol in account.open_order_symbols:
        return [f"an open broker order exists for {symbol}; two working sells could cover the same shares. "
                "Settle it at the broker and reconcile first"]
    return []


def plan_exits(ledger: ExecutionLedger, policy: ExecutionPolicy, account: AccountView | None,
               report: ExitReport | None, *, now: datetime) -> ExitPlan:
    """What could be exited now. Proposals only: nothing is prepared or sent."""
    from .protection import protective_stops  # local: protection imports nothing from here

    mode = ledger.stop_mode()["mode"]
    plan = ExitPlan(stop_mode=mode)
    stops, plan.unchecked_stops = protective_stops(ledger, policy, account)
    by_symbol = {s.symbol: s for s in stops}
    fresh = report_is_fresh(policy, report, now)
    for symbol in sorted(s for s, q in ledger.holdings().items() if q > 0):
        quantity, mismatch = sellable(ledger, account, symbol)
        if mismatch:
            plan.mismatches.append(mismatch)
        if mode == FROZEN:
            plan.blocked.append(f"{symbol}: stop mode FROZEN; this component sends nothing")
            continue
        blockers = _blocking_intents(ledger, symbol) or _open_order_block(account, symbol)
        if blockers:
            plan.blocked.append(f"{symbol}: " + "; ".join(blockers))
            continue
        if quantity <= 0:
            plan.blocked.append(f"{symbol}: no whole share both attributed by the ledger and held at the broker")
            continue
        stop = by_symbol.get(symbol)
        if stop is not None:
            plan.exits.append(PlannedExit(symbol, quantity, PROTECTIVE_STOP,
                                          f"price {stop.current_price} <= stop {stop.stop_price} "
                                          f"(average entry {stop.average_entry_price})", False))
            continue
        decision = report.decisions.get(symbol) if (fresh and report is not None) else None
        if decision is None:
            why = "no exit report" if report is None else ("exit report is stale" if not fresh else
                                                          "exit report has no decision for it")
            plan.undecided.append(f"{symbol}: {why}; not treated as HOLD")
            continue
        if decision.decision == "SELL":
            plan.exits.append(PlannedExit(symbol, quantity, f"{CTS_EXIT}:{decision.reason}",
                                          f"exit-manager SELL ({decision.reason})", True))
    return plan


def _check_exit_shape(policy: ExecutionPolicy, req: ExitRequest, out: GateResult) -> bool:
    ok = True
    if req.strategy != policy.strategy:
        out.reasons.append(f"strategy {req.strategy!r} is not the policy strategy {policy.strategy!r}")
    if req.side != "sell":
        out.reasons.append(f"side {req.side!r}: an exit sells held shares")
    if req.reason not in EXIT_REASONS:
        out.reasons.append(f"exit reason {req.reason!r} is not one of {', '.join(EXIT_REASONS)}")
    if not isinstance(req.symbol, str) or not SYMBOL.match(req.symbol):
        out.reasons.append(f"symbol {req.symbol!r} is not a US equity/ETF ticker")
        ok = False
    if isinstance(req.quantity, bool) or not isinstance(req.quantity, int) or req.quantity <= 0:
        out.reasons.append(f"quantity {req.quantity!r} must be a positive whole number of shares")
        ok = False
    price = req.limit_price
    if not isinstance(price, Decimal) or not price.is_finite() or price <= 0 or price > MAX_PRICE:
        out.reasons.append(f"limit_price {price!r} must be a positive Decimal up to {MAX_PRICE}")
        ok = False
    else:
        places = 2 if price >= 1 else 4
        if price != price.quantize(Decimal(1).scaleb(-places)):
            out.reasons.append(f"limit_price {price} has more than {places} decimal places")
    return ok


def evaluate_exit(ledger: ExecutionLedger, policy: ExecutionPolicy, req: ExitRequest, ctx: ExitContext,
                  now: datetime, *, exclude: str | None = None) -> GateResult:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    out = GateResult()
    if ledger.stop_mode()["mode"] == FROZEN:
        out.reasons.append("stop mode is FROZEN: this component prepares and sends nothing, exits included")
    shape_ok = _check_exit_shape(policy, req, out)
    if req.reason == PROTECTIVE_STOP:
        if req.authorization is not None:
            _check_authorization(policy, req, now, out)
    else:
        _check_authorization(policy, req, now, out)
    _check_account(policy, ctx, now, out)
    if not shape_ok:
        return out
    q = ctx.quote
    quote_ok = False
    if q is None or q.symbol != req.symbol:
        out.reasons.append(f"no quote for {req.symbol}")
    elif not _fresh(q.as_of if q.as_of.tzinfo else None, now, timedelta(seconds=policy.limits.max_quote_age_seconds)):
        out.reasons.append(f"quote is older than max_quote_age_seconds {policy.limits.max_quote_age_seconds}")
    elif not all(isinstance(v, Decimal) and v.is_finite() and v > 0 for v in (q.bid, q.ask)) or q.ask < q.bid:
        out.reasons.append(f"quote bid {q.bid} / ask {q.ask} is not usable")
    else:
        quote_ok = True
        floor = q.bid * (1 - Decimal(policy.limits.max_limit_below_bid_bps) / Decimal(10000))
        if req.limit_price < floor:
            out.reasons.append(
                f"limit {req.limit_price} is below the bid {q.bid} by more than {policy.limits.max_limit_below_bid_bps} bps"
            )
    quantity, mismatch = sellable(ledger, ctx.account, req.symbol)
    if req.quantity > quantity:
        out.reasons.append(
            f"quantity {req.quantity} exceeds the {quantity} whole shares both attributed by the ledger and held at "
            "the broker"
        )
    if mismatch:
        out.notes.append(mismatch)
    out.reasons.extend(_blocking_intents(ledger, req.symbol, exclude))
    out.reasons.extend(_open_order_block(ctx.account, req.symbol))
    if req.reason == PROTECTIVE_STOP:
        average = entry_costs(ledger).get(req.symbol)
        if average is None:
            out.reasons.append(f"no filled entry price for {req.symbol}; the protective stop cannot be computed")
        else:
            stop = stop_price(policy, average)
            seen = [p for p in (current_price(ctx.account, req.symbol), q.bid if quote_ok else None) if p is not None]
            if not seen or min(seen) > stop:
                out.reasons.append(
                    f"protective stop {stop} for {req.symbol} is not reached (price {min(seen) if seen else 'unknown'}); "
                    "a sell without an authorization needs the stop to hold"
                )
    elif req.reason == CTS_EXIT:
        report = ctx.exit_report
        decision = report.decisions.get(req.symbol) if report is not None else None
        if report is None:
            out.reasons.append("no exit-manager report")
        elif not report_is_fresh(policy, report, now):
            out.reasons.append("exit-manager report is stale or undated")
        elif decision is None or decision.decision != "SELL":
            out.reasons.append(
                f"exit-manager decision for {req.symbol} is {decision.decision if decision else 'missing'}, not SELL"
            )
    return out


def prepare_exit(ledger: ExecutionLedger, policy: ExecutionPolicy, req: ExitRequest, ctx: ExitContext, *,
                 now: datetime) -> dict:
    """Check and persist one exit intent. Sends nothing. Returns the intent with ``notes``."""
    refused: list[str] | None = None
    with ledger.tx() as db:
        existing = ledger.by_request(req.request_id) if isinstance(req.request_id, str) else None
        if existing is not None:
            same = (existing["purpose"] == "exit" and existing["symbol"] == req.symbol
                    and existing["quantity"] == str(req.quantity) and existing["exit_reason"] == req.reason
                    and isinstance(req.limit_price, Decimal) and Decimal(existing["limit_price"]) == req.limit_price)
            if same:
                return {**existing, "notes": []}
            refused = [f"request_id {req.request_id!r} was already used with other terms (intent {existing['intent_id']})"]
        else:
            result = evaluate_exit(ledger, policy, req, ctx, now)
            if result.ok:
                rule = PROTECTIVE_STOP_RULE if req.authorization is None else None
                row = ledger.insert_intent(db, policy, req, now, result.notes, purpose="exit",
                                           exit_reason=req.reason, authorized_by=rule)
                return {**row, "notes": result.notes}
            refused = result.reasons
        ledger.record_refusal(db, req, refused, now)
    raise ExitRefused(refused)


def _exit_request_of(row: dict) -> ExitRequest:
    quantity = int(row["quantity"])
    price = Decimal(row["limit_price"])
    auth = None
    if row["authorized_by"] != PROTECTIVE_STOP_RULE:
        auth = ExecutionAuthorization(
            authorized_by=row["authorized_by"], authorized_at=parse_iso(row["authorized_at"]),
            request_id=row["request_id"], symbol=row["symbol"], side=row["side"], quantity=quantity, limit_price=price,
        )
    return ExitRequest(request_id=row["request_id"], strategy=row["strategy"], symbol=row["symbol"],
                       quantity=quantity, limit_price=price, reason=row["exit_reason"], authorization=auth,
                       side=row["side"], research_ticket_id=row["research_ticket_id"])


def send_prepared_exit(ledger: ExecutionLedger, policy: ExecutionPolicy, intent_id: str, sender: OrderSender,
                       ctx: ExitContext, *, now: datetime) -> dict:
    """Re-check, mark SUBMITTING (committed), then send once. Returns the intent."""
    refused: list[str] | None = None
    with ledger.tx() as db:
        row = ledger.intent(intent_id)
        if row is None:
            refused = [f"no intent {intent_id}"]
        elif row["purpose"] != "exit":
            refused = [f"intent {intent_id} is an entry; it is sent by entry.send_prepared"]
        elif row["status"] != "PREPARED":
            refused = [f"intent {intent_id} is {row['status']}; only PREPARED intents are sent, and nothing is resent"]
        elif row["market_date"] != market_date(now):
            refused = [f"intent {intent_id} was prepared for {row['market_date']} (New York); abandon it and prepare "
                       "a new one"]
        elif row["policy_sha256"] != policy.sha256:
            refused = ["the execution policy changed since this intent was prepared; abandon it and prepare a new one"]
        else:
            result = evaluate_exit(ledger, policy, _exit_request_of(row), ctx, now, exclude=intent_id)
            if result.ok:
                ledger.move(db, intent_id, "SUBMITTING", now, "submitting", {"notes": result.notes})
            else:
                refused = result.reasons
                ledger.note(db, intent_id, now, "recheck_refused", {"reasons": refused})
    if refused is not None:
        raise ExitRefused(refused)
    return send_once(ledger, intent_id, row, sender, now=now)
