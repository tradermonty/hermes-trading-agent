"""Stop modes and mechanical protection (HERMES-09c).

Stop modes separate two things that a single "stop" switch would mix up:
opening new positions, and protecting the shares already held.

* ``NORMAL``: entries and exits as the checks allow.
* ``ENTRIES_HALTED``: no new entry is prepared or sent. Exits, including
  protective stops, continue: held shares stay protected.
* ``FROZEN``: this component prepares and sends nothing, entries or exits.
  Orders already at the broker stay as they are and positions stay open;
  the operator manages them at the broker.

No mode cancels orders or closes positions. ``set_stop_mode`` takes no
broker at all, so it cannot: there is no cancel-all or liquidate-all here,
by default or by option. Cancelling one order stays ``lifecycle.cancel_intent``
and selling one position stays an exit intent.

Mechanical protection reads broker figures only (``gate.account_breaches``):
equity floor, loss since the previous close, gross exposure. It is separate
from the CTS drawdown-circuit-breaker, which reads the realized-P&L journal;
a journal with no theses says nothing about the account. A breach moves
``NORMAL`` to ``ENTRIES_HALTED`` automatically. Nothing is lifted
automatically: only an operator returns the mode to ``NORMAL``.

Per position, the protective stop is ``protective_stop_bps`` below the
average entry price of the shares the ledger attributes to this component.
``protective_stops`` lists the positions at or below it; turning one into an
exit intent is ``exits.prepare_exit`` with reason ``protective_stop``.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal

from .gate import AccountView, account_breaches
from .ledger import STOP_MODES, ExecutionLedger
from .policy import ExecutionPolicy

NORMAL, ENTRIES_HALTED, FROZEN = STOP_MODES
AUTO_HALT = "auto:mechanical_protection"
PROTECTIVE_STOP_RULE = "mechanical:protective_stop"
# Status of an intent whose order no longer describes shares in the ledger.
_NOT_ATTRIBUTED = ("CONFLICT", "OPERATOR_CLOSED")


class ProtectionError(Exception):
    """The request was refused; nothing was recorded."""


@dataclass(frozen=True)
class ProtectiveStop:
    symbol: str
    quantity: Decimal
    average_entry_price: Decimal
    stop_price: Decimal
    current_price: Decimal


@dataclass
class ProtectionReport:
    checked_at: datetime
    mode_before: str
    mode_after: str
    breaches: list[str] = field(default_factory=list)
    protective_stops: list[ProtectiveStop] = field(default_factory=list)
    # Held symbols whose stop could not be checked, with the reason.
    unchecked: list[str] = field(default_factory=list)

    @property
    def halted_now(self) -> bool:
        return self.mode_before == NORMAL and self.mode_after == ENTRIES_HALTED


def _require_operator(policy: ExecutionPolicy, by: str) -> None:
    if not isinstance(by, str) or by not in policy.authorized_operators:
        raise ProtectionError(f"{by!r} is not an authorized operator in the execution policy")


def set_stop_mode(ledger: ExecutionLedger, policy: ExecutionPolicy, mode: str, *, by: str, reason: str,
                  now: datetime) -> dict:
    """An operator sets the stop mode. Records it and returns the new mode; contacts no broker."""
    _require_operator(policy, by)
    if mode not in STOP_MODES:
        raise ProtectionError(f"unknown stop mode {mode!r}; one of {', '.join(STOP_MODES)}")
    if not isinstance(reason, str) or not reason.strip():
        raise ProtectionError("a reason is required")
    with ledger.tx() as db:
        before = ledger.stop_mode()["mode"]
        ledger.record_stop_mode(db, mode, now, set_by=f"operator:{by}", reason=reason,
                                detail={"from": before, "orders_cancelled": 0, "positions_closed": 0})
    return ledger.stop_mode()


def entry_costs(ledger: ExecutionLedger) -> dict[str, Decimal]:
    """Average entry price per symbol of the shares still held (average cost of the current position).

    Intents are walked in creation order. An exit lowers the shares at the
    same average; when the position goes back to zero the basis starts over,
    so a closed round trip never moves the stop of a later position. Entries
    and exits of one symbol cannot overlap (an exit waits for every entry to be
    final, and an active exit blocks new entries), so creation order is fill
    order. A symbol is left out (its stop is then unchecked) when the basis
    cannot be determined: an intent of the current position is in CONFLICT or
    OPERATOR_CLOSED, a filled entry has no price, or the result does not match
    ``ledger.holdings``.
    """
    shares: dict[str, Decimal] = {}
    cost: dict[str, Decimal] = {}
    unknown: set[str] = set()
    for row in ledger.intents():
        symbol = row["symbol"]
        qty = Decimal(row["filled_qty"] or "0")
        if row["status"] in _NOT_ATTRIBUTED:
            unknown.add(symbol)
            continue
        if qty <= 0:
            continue
        held = shares.get(symbol, Decimal(0))
        if row["purpose"] == "entry":
            if row["filled_avg_price"] is None:
                unknown.add(symbol)
                continue
            shares[symbol] = held + qty
            cost[symbol] = cost.get(symbol, Decimal(0)) + qty * Decimal(row["filled_avg_price"])
        else:
            remaining = held - qty
            if remaining <= 0:
                # Position closed: the next entry starts a new basis.
                shares[symbol], cost[symbol] = Decimal(0), Decimal(0)
                unknown.discard(symbol)
            else:
                cost[symbol] = cost[symbol] / held * remaining
                shares[symbol] = remaining
    holdings = ledger.holdings()
    return {
        s: cost[s] / shares[s]
        for s in shares
        if shares[s] > 0 and s not in unknown and holdings.get(s) == shares[s]
    }


def stop_price(policy: ExecutionPolicy, average_entry_price: Decimal) -> Decimal:
    raw = average_entry_price * (1 - Decimal(policy.limits.protective_stop_bps) / Decimal(10000))
    places = Decimal("0.01") if raw >= 1 else Decimal("0.0001")
    return raw.quantize(places, rounding=ROUND_DOWN)


def current_price(account: AccountView | None, symbol: str) -> Decimal | None:
    """Market value / quantity from the broker account view, or None when not observed."""
    if account is None or account.market_values is None:
        return None
    qty = account.positions.get(symbol)
    value = account.market_values.get(symbol)
    if qty is None or value is None or qty <= 0:
        return None
    return value / qty


def protective_stops(ledger: ExecutionLedger, policy: ExecutionPolicy,
                     account: AccountView | None) -> tuple[list[ProtectiveStop], list[str]]:
    """Held positions at or below their protective stop, and those that could not be checked."""
    hits: list[ProtectiveStop] = []
    unchecked: list[str] = []
    costs = entry_costs(ledger)
    for symbol, qty in sorted(ledger.holdings().items()):
        if qty <= 0:
            continue
        average = costs.get(symbol)
        price = current_price(account, symbol)
        if average is None:
            unchecked.append(f"{symbol}: no filled entry price in the ledger")
            continue
        if price is None:
            unchecked.append(f"{symbol}: no broker position or market value observed")
            continue
        stop = stop_price(policy, average)
        if price <= stop:
            hits.append(ProtectiveStop(symbol, qty, average, stop, price))
    return hits, unchecked


def _fresh_view(policy: ExecutionPolicy, account: AccountView | None, now: datetime) -> list[str]:
    if account is None:
        return []  # account_breaches reports it
    found = []
    if account.provider != policy.provider or account.environment != "paper" or account.account_id != policy.account_id:
        found.append(f"account view is {account.provider} {account.environment} {account.account_id}, "
                     f"not the bound {policy.provider} paper {policy.account_id}")
    age = now - account.observed_at if account.observed_at.tzinfo else None
    if age is None or not timedelta(seconds=-60) <= age <= timedelta(seconds=policy.limits.max_account_age_seconds):
        found.append(f"account view is older than max_account_age_seconds {policy.limits.max_account_age_seconds}")
    return found


def check_protection(ledger: ExecutionLedger, policy: ExecutionPolicy, account: AccountView | None, *,
                     now: datetime) -> ProtectionReport:
    """Check the broker limits and the protective stops; halt entries on a breach. Sends nothing.

    A breach in ``NORMAL`` records ``ENTRIES_HALTED`` (set by
    ``auto:mechanical_protection``). ``ENTRIES_HALTED`` and ``FROZEN`` are
    kept as they are. Nothing here lifts a halt, cancels an order or closes
    a position.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    before = ledger.stop_mode()["mode"]
    breaches = _fresh_view(policy, account, now) + account_breaches(policy, account, ledger.reserved_notional())
    stops, unchecked = protective_stops(ledger, policy, account)
    after = before
    if breaches and before == NORMAL:
        with ledger.tx() as db:
            ledger.record_stop_mode(db, ENTRIES_HALTED, now, set_by=AUTO_HALT,
                                    reason="mechanical protection: " + "; ".join(breaches),
                                    detail={"breaches": breaches, "orders_cancelled": 0, "positions_closed": 0})
        after = ENTRIES_HALTED
    return ProtectionReport(checked_at=now, mode_before=before, mode_after=after, breaches=breaches,
                            protective_stops=stops, unchecked=unchecked)


def describe(report: ProtectionReport) -> Mapping[str, object]:
    return {
        "checked_at": report.checked_at.isoformat(),
        "mode_before": report.mode_before,
        "mode_after": report.mode_after,
        "breaches": list(report.breaches),
        "protective_stops": [
            {"symbol": s.symbol, "quantity": str(s.quantity), "average_entry_price": str(s.average_entry_price),
             "stop_price": str(s.stop_price), "current_price": str(s.current_price)}
            for s in report.protective_stops
        ],
        "unchecked": list(report.unchecked),
    }
