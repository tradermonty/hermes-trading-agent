"""Checks for a new long entry, run when the intent is prepared and again right before the send.

Every check returns a reason string when it refuses; an empty list means the
entry may proceed. Inputs are plain values the caller observed (account view,
reconciliation result, quote, CTS gate JSON); this module fetches nothing.

* A research ticket's ``APPROVED`` is not an authorization. The request
  carries only the ticket id for reference; an ``ExecutionAuthorization``
  from an operator listed in the policy, covering exactly this order and not
  expired, is required.
* CTS gate reports are read by their JSON status, never by exit code:
  pre-trade-discipline-gate ``overall_decision`` and the candidate for this
  symbol must both be ``GO``; drawdown-circuit-breaker ``recommendation``
  must be ``TRADING_ALLOWED`` with ``data_quality`` ``OK``.
* The circuit breaker reads the realized-P&L journal. The broker equity
  floor and buying power are separate mechanical limits and are always
  checked; an empty journal is not evidence that the account is healthy.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from zoneinfo import ZoneInfo

from .policy import ExecutionPolicy

SYMBOL = re.compile(r"^[A-Z]{1,5}(?:\.[A-Z])?$")
DISCIPLINE_GO = "GO"
CIRCUIT_ALLOWED = "TRADING_ALLOWED"
# CTS drawdown-circuit-breaker data_quality that may allow an entry. EMPTY_STATE
# (no theses) is refused: a missing or wrong state dir looks the same, and the
# journal limits would silently not apply. PARTIAL is refused by CTS itself.
CIRCUIT_QUALITY_OK = ("OK",)
MAX_PRICE = Decimal("1000000")
MARKET_TZ = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class ExecutionAuthorization:
    """An operator's explicit go for one order. Never derived from a research ticket."""

    authorized_by: str
    authorized_at: datetime
    request_id: str
    symbol: str
    side: str
    quantity: int
    limit_price: Decimal


@dataclass(frozen=True)
class EntryRequest:
    request_id: str
    strategy: str
    symbol: str
    side: str
    quantity: int
    limit_price: Decimal
    authorization: ExecutionAuthorization | None
    # Reference only. The ticket's review state is deliberately not a field.
    research_ticket_id: str | None = None


@dataclass(frozen=True)
class AccountView:
    provider: str
    environment: str
    account_id: str
    status: str
    trading_blocked: bool
    equity: Decimal
    buying_power: Decimal
    positions: Mapping[str, Decimal]
    open_order_symbols: frozenset[str]
    observed_at: datetime
    # HERMES-09c: the broker's equity at the previous close and the market
    # value of each position. None means not observed: the daily-loss and
    # exposure limits then cannot be checked, which refuses a new entry.
    last_equity: Decimal | None = None
    market_values: Mapping[str, Decimal] | None = None


@dataclass(frozen=True)
class Reconciliation:
    """The caller's result of matching broker state to the ledger and memory."""

    account_id: str
    complete: bool
    attributed: bool
    checked_at: datetime
    detail: str = ""


@dataclass(frozen=True)
class Quote:
    symbol: str
    bid: Decimal
    ask: Decimal
    as_of: datetime


@dataclass(frozen=True)
class EntryContext:
    account: AccountView | None
    reconciliation: Reconciliation | None
    quote: Quote | None
    discipline_gate: Mapping | None
    circuit_breaker: Mapping | None


@dataclass(frozen=True)
class LedgerView:
    """What the ledger already holds, excluding the intent being re-checked."""

    reserved_notional: Decimal
    active_symbols: frozenset[str]
    entries_today: int
    # HERMES-09c: shares the ledger attributes to this component, and the stop mode.
    holdings: Mapping[str, Decimal] = field(default_factory=dict)
    stop_mode: str = "NORMAL"


@dataclass
class GateResult:
    reasons: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.reasons


def notional(request: EntryRequest) -> Decimal:
    return Decimal(request.quantity) * request.limit_price


def _aware(value: object) -> bool:
    return isinstance(value, datetime) and value.tzinfo is not None


def _age(then: datetime, now: datetime) -> timedelta:
    return now - then


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _report_date(value: object) -> str | None:
    """A CTS report date as a New York date string: a date, or an aware datetime."""
    if not isinstance(value, str):
        return None
    if len(value) == 10:
        try:
            return datetime.fromisoformat(value).date().isoformat()
        except ValueError:
            return None
    parsed = _parse_time(value)
    return parsed.astimezone(MARKET_TZ).date().isoformat() if parsed else None


def _fresh(then: datetime | None, now: datetime, limit: timedelta) -> bool:
    if then is None:
        return False
    age = _age(then, now)
    return timedelta(seconds=-60) <= age <= limit


def _check_authorization(policy: ExecutionPolicy, req: EntryRequest, now: datetime, out: GateResult) -> None:
    auth = req.authorization
    if auth is None:
        out.reasons.append(
            "no execution authorization: a research ticket's APPROVED is a review state, not an order; "
            "an operator listed in the execution policy must authorize this exact order"
        )
        return
    if auth.authorized_by not in policy.authorized_operators:
        out.reasons.append(f"authorization by {auth.authorized_by!r}, who is not in authorized_operators")
    terms = ("request_id", "symbol", "side", "quantity", "limit_price")
    differ = [t for t in terms if getattr(auth, t) != getattr(req, t)]
    if differ:
        out.reasons.append(f"authorization does not cover this order ({', '.join(differ)} differ)")
    ttl = timedelta(minutes=policy.limits.authorization_ttl_minutes)
    if not _aware(auth.authorized_at) or not _fresh(auth.authorized_at, now, ttl):
        out.reasons.append(f"authorization expired or undated (valid for {policy.limits.authorization_ttl_minutes} min)")


def _check_shape(policy: ExecutionPolicy, req: EntryRequest, out: GateResult) -> bool:
    shape_ok = True
    if req.strategy != policy.strategy:
        out.reasons.append(f"strategy {req.strategy!r} is not the policy strategy {policy.strategy!r}")
    if req.side != "buy":
        out.reasons.append(f"side {req.side!r}: this stage places long entries (buy) only")
    if not isinstance(req.symbol, str) or not SYMBOL.match(req.symbol):
        out.reasons.append(f"symbol {req.symbol!r} is not a US equity/ETF ticker (A-Z, up to 5, optional .X)")
    if isinstance(req.quantity, bool) or not isinstance(req.quantity, int) or req.quantity <= 0:
        out.reasons.append(f"quantity {req.quantity!r} must be a positive whole number of shares")
        shape_ok = False
    elif req.quantity > policy.limits.max_quantity:
        out.reasons.append(f"quantity {req.quantity} exceeds max_quantity {policy.limits.max_quantity}")
    price = req.limit_price
    if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
        out.reasons.append(f"limit_price {price!r} must be a positive Decimal")
        shape_ok = False
    elif price > MAX_PRICE:
        out.reasons.append(f"limit_price {price} is above {MAX_PRICE}")
        shape_ok = False
    else:
        places = 2 if price >= 1 else 4
        try:
            on_tick = price == price.quantize(Decimal(1).scaleb(-places))
        except InvalidOperation:
            on_tick = False
        if not on_tick:
            out.reasons.append(f"limit_price {price} has more than {places} decimal places")
    return shape_ok


def _check_account(policy: ExecutionPolicy, ctx: EntryContext, now: datetime, out: GateResult) -> None:
    acct = ctx.account
    if acct is None:
        out.reasons.append("no account view")
        return
    if acct.provider != policy.provider or acct.environment != "paper":
        out.reasons.append(f"account view is {acct.provider} {acct.environment}; this stage runs on paper only")
    if acct.account_id != policy.account_id:
        out.reasons.append(f"account view is for {acct.account_id!r}; the ledger is bound to {policy.account_id!r}")
    if acct.status != "ACTIVE" or acct.trading_blocked:
        out.reasons.append(f"account status {acct.status}, trading blocked={acct.trading_blocked}")
    limit = timedelta(seconds=policy.limits.max_account_age_seconds)
    if not _aware(acct.observed_at) or not _fresh(acct.observed_at, now, limit):
        out.reasons.append(f"account view is older than max_account_age_seconds {policy.limits.max_account_age_seconds}")


def _check_reconciliation(policy: ExecutionPolicy, ctx: EntryContext, now: datetime, out: GateResult) -> None:
    rec = ctx.reconciliation
    if rec is None:
        out.reasons.append("no reconciliation result: a new entry needs complete, attributed reconciliation")
        return
    if rec.account_id != policy.account_id:
        out.reasons.append(f"reconciliation is for {rec.account_id!r}, not the bound account")
    if not rec.complete:
        out.reasons.append(f"reconciliation is not complete; no new entry ({rec.detail or 'no detail'})")
    if not rec.attributed:
        out.reasons.append(f"reconciliation is not attributed; no new entry ({rec.detail or 'no detail'})")
    limit = timedelta(seconds=policy.limits.max_reconciliation_age_seconds)
    if not _aware(rec.checked_at) or not _fresh(rec.checked_at, now, limit):
        out.reasons.append(
            f"reconciliation result is older than max_reconciliation_age_seconds "
            f"{policy.limits.max_reconciliation_age_seconds} or undated"
        )


def _check_quote(policy: ExecutionPolicy, req: EntryRequest, ctx: EntryContext, now: datetime, out: GateResult) -> None:
    q = ctx.quote
    if q is None or q.symbol != req.symbol:
        out.reasons.append(f"no quote for {req.symbol}")
        return
    limit = timedelta(seconds=policy.limits.max_quote_age_seconds)
    if not _aware(q.as_of) or not _fresh(q.as_of, now, limit):
        out.reasons.append(f"quote is older than max_quote_age_seconds {policy.limits.max_quote_age_seconds}")
    valid = all(isinstance(v, Decimal) and v.is_finite() and v > 0 for v in (q.bid, q.ask))
    if not valid or q.ask < q.bid:
        out.reasons.append(f"quote bid {q.bid} / ask {q.ask} is not usable")
        return
    if isinstance(req.limit_price, Decimal) and req.limit_price.is_finite():
        ceiling = q.ask * (1 + Decimal(policy.limits.max_limit_above_ask_bps) / Decimal(10000))
        if req.limit_price > ceiling:
            out.reasons.append(
                f"limit {req.limit_price} is above the ask {q.ask} by more than {policy.limits.max_limit_above_ask_bps} bps"
            )


def _check_money(policy: ExecutionPolicy, req: EntryRequest, ctx: EntryContext, view: LedgerView, out: GateResult) -> None:
    amount = notional(req)
    lim = policy.limits
    if amount > lim.max_order_notional:
        out.reasons.append(f"order notional {amount} exceeds max_order_notional {lim.max_order_notional}")
    if view.reserved_notional + amount > lim.max_reserved_notional:
        out.reasons.append(
            f"reserved {view.reserved_notional} + {amount} exceeds max_reserved_notional {lim.max_reserved_notional}"
        )
    acct = ctx.account
    if acct is None:
        return
    # Conservative: reservations of earlier intents are subtracted even if the
    # broker already counts their open orders in buying power.
    available = acct.buying_power - view.reserved_notional
    if amount > available:
        out.reasons.append(f"buying power {acct.buying_power} less reserved {view.reserved_notional} is below {amount}")
    out.reasons.extend(account_breaches(policy, acct, view.reserved_notional + amount))


def account_breaches(policy: ExecutionPolicy, acct: AccountView | None, reserved: Decimal) -> list[str]:
    """Mechanical limits on broker figures (HERMES-09c). An empty list means none is breached.

    These read the broker account, never the CTS journal: equity floor, the
    loss since the previous close (``last_equity - equity``), and gross
    exposure (market value of every position plus ``reserved``, the notional
    of entries not yet filled). A figure that was not observed is a breach:
    the limit cannot be shown to hold.
    """
    lim = policy.limits
    if acct is None:
        return ["no account view: the broker limits cannot be checked"]
    found = []
    if acct.equity < lim.min_equity:
        found.append(f"broker equity {acct.equity} is below min_equity {lim.min_equity}")
    if acct.last_equity is None:
        found.append("broker last_equity was not observed; the daily loss limit cannot be checked")
    elif acct.last_equity - acct.equity > lim.max_daily_loss:
        found.append(
            f"broker equity fell {acct.last_equity - acct.equity} since the previous close "
            f"({acct.last_equity} -> {acct.equity}); max_daily_loss is {lim.max_daily_loss}"
        )
    held = [s for s, q in acct.positions.items() if q != 0]
    values = acct.market_values
    missing = [s for s in held if values is None or s not in values]
    if missing:
        found.append(f"no market value observed for {', '.join(sorted(missing))}; exposure cannot be checked")
    else:
        gross = sum((abs(values[s]) for s in held), Decimal(0)) + reserved
        if gross > lim.max_gross_exposure:
            found.append(f"gross exposure {gross} (positions plus reserved entries) exceeds max_gross_exposure "
                         f"{lim.max_gross_exposure}")
    return found


def _check_exposure(policy: ExecutionPolicy, req: EntryRequest, ctx: EntryContext, view: LedgerView, out: GateResult) -> None:
    acct = ctx.account
    held = {s for s, q in (acct.positions.items() if acct else []) if q != 0}
    if req.symbol in held:
        out.reasons.append(f"account already holds {req.symbol}; this stage opens new entries only")
    if acct is not None and req.symbol in acct.open_order_symbols:
        out.reasons.append(f"an open broker order exists for {req.symbol}")
    if req.symbol in view.active_symbols:
        out.reasons.append(f"an active intent exists for {req.symbol}")
    open_count = len(held | set(view.active_symbols) | ({*acct.open_order_symbols} if acct else set()))
    if open_count + 1 > policy.limits.max_open_positions:
        out.reasons.append(
            f"{open_count} positions, orders or intents open; max_open_positions is {policy.limits.max_open_positions}"
        )
    if view.entries_today + 1 > policy.limits.max_new_entries_per_day:
        out.reasons.append(
            f"{view.entries_today} entries today (New York date); max_new_entries_per_day is "
            f"{policy.limits.max_new_entries_per_day}"
        )


def _check_reports(policy: ExecutionPolicy, req: EntryRequest, ctx: EntryContext, view: LedgerView, now: datetime,
                   out: GateResult) -> None:
    limit = timedelta(minutes=policy.limits.max_gate_report_age_minutes)
    today = now.astimezone(MARKET_TZ).date().isoformat()

    gate = ctx.discipline_gate
    if not isinstance(gate, Mapping):
        out.reasons.append("no pre-trade discipline gate JSON")
    else:
        decision = gate.get("overall_decision")
        candidates = [c for c in gate.get("candidate_results") or [] if isinstance(c, Mapping) and c.get("symbol") == req.symbol]
        if decision != DISCIPLINE_GO:
            out.reasons.append(f"pre-trade discipline gate overall_decision is {decision!r}, not GO")
        elif not candidates or not all(c.get("actionable") is True and c.get("decision") == DISCIPLINE_GO for c in candidates):
            out.reasons.append(f"pre-trade discipline gate has no actionable GO candidate for {req.symbol}")
        if not _fresh(_parse_time(gate.get("generated_at")), now, limit):
            out.reasons.append("pre-trade discipline gate report is stale or has no timezone-aware generated_at")
        if _report_date(gate.get("as_of")) != today:
            out.reasons.append(f"pre-trade discipline gate as_of {gate.get('as_of')!r} is not today ({today}, New York)")

    breaker = ctx.circuit_breaker
    if not isinstance(breaker, Mapping):
        out.reasons.append("no drawdown circuit breaker JSON")
        return
    if breaker.get("recommendation") != CIRCUIT_ALLOWED:
        out.reasons.append(f"circuit breaker recommendation is {breaker.get('recommendation')!r}, not TRADING_ALLOWED")
    quality = breaker.get("data_quality")
    if quality == "EMPTY_STATE":
        out.reasons.append(
            "circuit breaker data_quality is 'EMPTY_STATE': it found no theses, which a missing or wrong state dir "
            "also produces, so its loss limits did not run. Register the thesis in trader-memory-core and rerun it"
        )
    elif quality not in CIRCUIT_QUALITY_OK:
        out.reasons.append(f"circuit breaker data_quality is {quality!r}, not OK")
    if not _fresh(_parse_time(breaker.get("generated_at")), now, limit):
        out.reasons.append("circuit breaker report is stale or has no timezone-aware generated_at")
    if _report_date(breaker.get("as_of_date")) != today:
        out.reasons.append(f"circuit breaker as_of_date {breaker.get('as_of_date')!r} is not today ({today}, New York)")
    metrics = breaker.get("metrics") if isinstance(breaker.get("metrics"), Mapping) else {}
    scanned = metrics.get("theses_scanned")
    held = sorted({s for s, q in (ctx.account.positions.items() if ctx.account else []) if q != 0}
                  | {s for s, q in view.holdings.items() if q != 0})
    if (scanned == 0 or scanned is None) and held:
        # HERMES-09c: shares are held, yet the journal the breaker read has no
        # theses. Its loss limits did not see those positions.
        out.reasons.append(
            f"circuit breaker read {'no' if scanned == 0 else 'an unknown number of'} theses while "
            f"{', '.join(held)} {'is' if len(held) == 1 else 'are'} held; an empty journal is not evidence that "
            "the account is healthy. Register the theses in trader-memory-core and rerun the breaker"
        )
    elif scanned == 0:
        out.notes.append(
            "circuit breaker read an empty journal; that says nothing about the account, "
            "so only the broker equity, daily loss, exposure and buying-power checks speak for it"
        )


def evaluate_entry(
    policy: ExecutionPolicy,
    req: EntryRequest,
    ctx: EntryContext,
    view: LedgerView,
    now: datetime,
) -> GateResult:
    if not _aware(now):
        raise ValueError("now must be timezone-aware")
    out = GateResult()
    if view.stop_mode != "NORMAL":
        out.reasons.append(
            f"stop mode is {view.stop_mode}: no new entry. Held shares stay protected; an operator returns the "
            "mode to NORMAL"
        )
    _check_authorization(policy, req, now, out)
    shape_ok = _check_shape(policy, req, out)
    _check_account(policy, ctx, now, out)
    _check_reconciliation(policy, ctx, now, out)
    _check_quote(policy, req, ctx, now, out)
    if shape_ok:
        _check_money(policy, req, ctx, view, out)
    _check_exposure(policy, req, ctx, view, out)
    _check_reports(policy, req, ctx, view, now, out)
    return out
