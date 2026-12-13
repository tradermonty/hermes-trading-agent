"""Weekly Investment Review: `review weekly --mode investment | both` (Practice 07B, issue #32).

Reviews a long-term portfolio against the owner's own plan for a period of
New York dates, from a local YAML file the owner keeps (``--portfolio``).
A quiet week with no trades is a normal result: the review says whether
anything changed that is worth checking, or that the data is not enough to
tell, and asks for no trade.

Rules this module keeps:

* Actual and target weights use the same denominator: the market value of
  the holdings in the file plus the cash of the same portfolio. When a
  holding has no market value, weights are withheld instead of being
  computed against an account total.
* A deviation is flagged only when it is outside the configured tolerance.
* Deposits and contributions are cash flows, never investment gains. A
  projected or announced dividend is not a received one, and a missing
  dividend history is ``unknown``, not zero.
* Long-term investors are not graded by trading frequency or win rate.

``both`` puts the trade view (issue #31) and this view in one report with
one shared summary, two sections and separate follow-up questions. Either
view is kept when the other has no data. The file is read only; nothing is
written.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from . import followups, goals, review, weekly_review
from .review import NEW_YORK, ReviewError

TOP_FIELDS = ("as_of", "goal_id", "source", "currency", "cash", "start_value", "tolerance_pct", "holdings",
              "contributions", "transactions", "transactions_cover", "dividends", "dividends_cover",
              "thesis_reviews")
HOLDING_FIELDS = ("symbol", "market_value", "target_weight_pct", "tolerance_pct", "rationale", "invalidation")
CONTRIBUTION_FIELDS = ("scheduled_on", "amount", "symbol", "note")
TRANSACTION_TYPES = ("deposit", "withdrawal", "contribution", "buy", "sell", "dividend")
TRANSACTION_FIELDS = ("date", "type", "symbol", "amount", "note")
DIVIDEND_STATUSES = ("received", "announced", "projected")
DIVIDEND_FIELDS = ("symbol", "pay_date", "amount", "status")
THESIS_FIELDS = ("symbol", "date", "status", "evidence_ref", "note")
THESIS_STATUSES = ("intact", "changed", "invalidated")
_NY = ZoneInfo(NEW_YORK)


# --- input file --------------------------------------------------------------


def _money(value: Any, where: str, *, allow_negative: bool = False) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ReviewError(f"{where} must be a number, got {value!r}")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ReviewError(f"{where} must be a number, got {value!r}") from exc
    if not number.is_finite() or (number < 0 and not allow_negative):
        raise ReviewError(f"{where} must be a {'finite' if allow_negative else 'non-negative'} number, got {value!r}")
    return number


def _fields(item: Any, allowed: tuple[str, ...], where: str) -> dict:
    if not isinstance(item, dict):
        raise ReviewError(f"{where} must be a mapping")
    unknown = sorted(set(item) - set(allowed))
    if unknown:
        raise ReviewError(f"{where}: unknown field(s): {', '.join(unknown)}; allowed: {', '.join(allowed)}")
    return item


def _list(data: dict, key: str) -> list | None:
    """None when the section is absent (unknown), a list when present (possibly empty)."""
    if key not in data or data[key] is None:
        return None
    if not isinstance(data[key], list):
        raise ReviewError(f"{key} must be a list")
    return data[key]


def _cover(data: dict, key: str) -> tuple[str, str] | None:
    raw = data.get(key)
    if raw is None:
        return None
    _fields(raw, ("from", "to"), key)
    first = review._iso_date(raw.get("from"), f"{key}.from")
    last = review._iso_date(raw.get("to"), f"{key}.to")
    if first > last:
        raise ReviewError(f"{key}: from {first} is after to {last}")
    return first, last


def load_portfolio(path: Path) -> tuple[dict, dict]:
    """Read and check the owner's portfolio file. Returns (portfolio, provenance)."""
    try:
        raw = path.read_bytes()
        data = yaml.safe_load(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ReviewError(f"{path}: unreadable portfolio file ({exc.__class__.__name__})") from exc
    data = _fields(data, TOP_FIELDS, path.name)
    snapshot = review._aware_time(data.get("as_of"), "as_of")
    if snapshot is None:
        raise ReviewError(f"{path.name}: as_of (when the values were observed, with a UTC offset) is required")
    currency = data.get("currency", "USD")
    if currency != "USD":
        raise ReviewError(f"{path.name}: only USD portfolios are supported, got {currency!r}")

    holdings = []
    seen = set()
    for n, item in enumerate(_list(data, "holdings") or [], start=1):
        where = f"holdings[{n}]"
        item = _fields(item, HOLDING_FIELDS, where)
        symbol = review._text(item.get("symbol"), f"{where}.symbol", required=True).upper()
        if symbol in seen:
            raise ReviewError(f"{where}: {symbol} listed twice")
        seen.add(symbol)
        holdings.append({
            "symbol": symbol,
            "market_value": _money(item["market_value"], f"{where}.market_value")
            if item.get("market_value") is not None else None,
            "target_weight_pct": _money(item["target_weight_pct"], f"{where}.target_weight_pct")
            if item.get("target_weight_pct") is not None else None,
            "tolerance_pct": _money(item["tolerance_pct"], f"{where}.tolerance_pct")
            if item.get("tolerance_pct") is not None else None,
            "rationale": review._text(item.get("rationale"), f"{where}.rationale", required=False),
            "invalidation": review._text(item.get("invalidation"), f"{where}.invalidation", required=False),
        })
    targets = [h["target_weight_pct"] for h in holdings if h["target_weight_pct"] is not None]
    if sum(targets, Decimal(0)) > 100:
        raise ReviewError(f"{path.name}: target weights add up to more than 100%")

    def rows(key: str, allowed: tuple[str, ...], check) -> list[dict] | None:  # noqa: ANN001
        items = _list(data, key)
        if items is None:
            return None
        return [check(_fields(item, allowed, f"{key}[{n}]"), f"{key}[{n}]") for n, item in enumerate(items, start=1)]

    def contribution(item: dict, where: str) -> dict:
        return {"scheduled_on": review._iso_date(item.get("scheduled_on"), f"{where}.scheduled_on"),
                "amount": _money(item.get("amount"), f"{where}.amount"),
                "symbol": (review._text(item.get("symbol"), f"{where}.symbol", required=False) or "").upper() or None}

    def transaction(item: dict, where: str) -> dict:
        kind = item.get("type")
        if kind not in TRANSACTION_TYPES:
            raise ReviewError(f"{where}.type must be one of {', '.join(TRANSACTION_TYPES)}, got {kind!r}")
        return {"date": review._iso_date(item.get("date"), f"{where}.date"), "type": kind,
                "symbol": (review._text(item.get("symbol"), f"{where}.symbol", required=False) or "").upper() or None,
                "amount": _money(item.get("amount"), f"{where}.amount")}

    def dividend(item: dict, where: str) -> dict:
        status = item.get("status")
        if status not in DIVIDEND_STATUSES:
            raise ReviewError(f"{where}.status must be one of {', '.join(DIVIDEND_STATUSES)}, got {status!r}")
        return {"symbol": review._text(item.get("symbol"), f"{where}.symbol", required=True).upper(),
                "pay_date": review._iso_date(item.get("pay_date"), f"{where}.pay_date"),
                "amount": _money(item.get("amount"), f"{where}.amount"), "status": status}

    def thesis(item: dict, where: str) -> dict:
        status = item.get("status")
        if status not in THESIS_STATUSES:
            raise ReviewError(f"{where}.status must be one of {', '.join(THESIS_STATUSES)}, got {status!r}")
        return {"symbol": review._text(item.get("symbol"), f"{where}.symbol", required=True).upper(),
                "date": review._iso_date(item.get("date"), f"{where}.date"), "status": status,
                "evidence_ref": review._text(item.get("evidence_ref"), f"{where}.evidence_ref", required=False),
                "note": review._text(item.get("note"), f"{where}.note", required=False)}

    portfolio = {
        "as_of": snapshot,
        "source": review._text(data.get("source"), "source", required=False),
        "goal_id": review._text(data.get("goal_id"), "goal_id", required=False),
        "cash": _money(data["cash"], "cash") if data.get("cash") is not None else None,
        "start_value": _money(data["start_value"], "start_value") if data.get("start_value") is not None else None,
        "tolerance_pct": _money(data["tolerance_pct"], "tolerance_pct")
        if data.get("tolerance_pct") is not None else None,
        "holdings": holdings,
        "contributions": rows("contributions", CONTRIBUTION_FIELDS, contribution),
        "transactions": rows("transactions", TRANSACTION_FIELDS, transaction),
        "transactions_cover": _cover(data, "transactions_cover"),
        "dividends": rows("dividends", DIVIDEND_FIELDS, dividend),
        "dividends_cover": _cover(data, "dividends_cover"),
        "thesis_reviews": rows("thesis_reviews", THESIS_FIELDS, thesis),
    }
    meta = {"file": path.name, "sha256": hashlib.sha256(raw).hexdigest(), "values_as_of": snapshot,
            "source": portfolio["source"], "goal_id": portfolio["goal_id"]}
    return portfolio, meta


# --- the review ---------------------------------------------------------------


def _n(value: Decimal | None) -> str | None:
    return None if value is None else format(value.normalize(), "f") if value != 0 else "0"


def _covers(cover: tuple[str, str] | None, day: str) -> bool:
    return cover is not None and cover[0] <= day <= cover[1]


def _weights(pf: dict) -> dict:
    holdings = pf["holdings"]
    if not holdings:
        return {"status": "unavailable", "reason": "no holdings in the file", "rows": []}
    missing = [h["symbol"] for h in holdings if h["market_value"] is None]
    if missing or pf["cash"] is None:
        why = (f"no market value for {', '.join(missing)}" if missing else "no cash figure for this portfolio")
        return {"status": "unavailable", "reason": why + "; weights need the whole portfolio, not an account total",
                "rows": []}
    total = sum((h["market_value"] for h in holdings), Decimal(0)) + pf["cash"]
    if total <= 0:
        return {"status": "unavailable", "reason": "portfolio value is not positive", "rows": []}
    cent = Decimal("0.01")
    rows = []
    for h in holdings:
        # Rounded once to 0.01 pp; the flag and the printed numbers use the same rounded values.
        actual = (h["market_value"] / total * 100).quantize(cent, ROUND_HALF_UP)
        row: dict[str, Any] = {"symbol": h["symbol"], "actual_pct": _n(actual)}
        target, tol = h["target_weight_pct"], h["tolerance_pct"] if h["tolerance_pct"] is not None else pf["tolerance_pct"]
        if target is None:
            row.update(target_pct=None, check="not_checked_no_target")
        else:
            drift = actual - target
            row.update(target_pct=_n(target), drift_pp=_n(drift))
            if tol is None:
                row.update(tolerance_pp=None, check="not_checked_no_tolerance")
            else:
                beyond = abs(drift) - tol
                row.update(tolerance_pp=_n(tol),
                           check="outside_tolerance" if beyond > 0 else "within_tolerance",
                           beyond_tolerance_pp=_n(beyond) if beyond > 0 else "0")
        rows.append(row)
    return {"status": "computed", "denominator": "holdings market value + cash of this portfolio",
            "portfolio_value": _n(total), "cash_pct": _n((pf["cash"] / total * 100).quantize(cent, ROUND_HALF_UP)),
            "rows": rows}


EARLY_DAYS = 3  # a contribution made up to this many days before its scheduled date still counts
LATE_DAYS = 4   # ...or up to this many days after (a weekend plus a holiday); until then it is not a miss


def _shift(day: str, days: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


def _cover_end(first: str, last: str, today: str) -> str:
    """The last day the history must cover: the period end, or today when the period is not over."""
    return min(last, today)


# Most search states kept for one transaction date. It bounds the time per
# transaction, not the history length: a long ordinary history keeps a few
# states per date and stays exact. Past it, a nearest-first pass is used.
MAX_MATCH_STATES = 5_000


def _assign_contributions(schedules: list[dict], pool: list[dict], fits, today: str  # noqa: ANN001
                          ) -> tuple[dict[int, int], bool]:
    """({transaction index: schedule index}, exact), chosen as a whole.

    Cost, compared in order: due schedules (dated on or before the as-of day)
    not paid in full, their shortfall, then the same for schedules not yet
    due (a payment made early still counts, but never at the expense of one
    that is due), then days between payment and schedule, then the amount
    overpaid. Exact: a forward dynamic program over transactions in date
    order; its state is what the schedules open on that date still owe (a
    schedule's window closes LATE_DAYS after it). If the state count passes
    MAX_MATCH_STATES at one date (many unfiltered schedules on the same days), a
    nearest-first pass is used and `exact` is False.
    """
    lo = [date.fromisoformat(_shift(c["scheduled_on"], -EARLY_DAYS)) for c in schedules]
    hi = [date.fromisoformat(_shift(c["scheduled_on"], LATE_DAYS)) for c in schedules]
    due = [c["scheduled_on"] <= today for c in schedules]
    when = [date.fromisoformat(t["date"]) for t in pool]
    options = []
    for i, t in enumerate(pool):
        row = [(k, abs((when[i] - date.fromisoformat(c["scheduled_on"])).days)) for k, c in enumerate(schedules)
               if lo[k] <= when[i] <= hi[k] and fits(c, t)]
        # Tried in this order, so it settles ties: nearest, then a schedule for
        # this symbol before an unfiltered one, then the later schedule.
        options.append(sorted(row, key=lambda o: (o[1], schedules[o[0]]["symbol"] is None,
                                                  -lo[o[0]].toordinal())))
    live = [i for i, o in enumerate(options) if o]
    if not live:
        return {}, True
    zero = Decimal(0)

    def closing(owed: tuple, ks) -> tuple:  # noqa: ANN001
        cost = [0, zero, 0, zero, 0, zero]
        for k in ks:
            x, base = owed[k], 0 if due[k] else 2
            if x > 0:
                cost[base] += 1
                cost[base + 1] += x
            elif x < 0:
                cost[5] -= x
        return tuple(cost)

    def add(a: tuple, b: tuple) -> tuple:
        return tuple(x + y for x, y in zip(a, b))

    days = [when[i] for i in live]
    count = len(live)
    # Schedules whose window closes in [days[n], days[n+1]) are settled after transaction n.
    closes_after = [[k for k in range(len(schedules)) if days[n] <= hi[k]
                     and (n + 1 == count or hi[k] < days[n + 1])] for n in range(count)]
    open_at = [[k for k in range(len(schedules)) if lo[k] <= days[n] <= hi[k]] for n in range(count)]
    initial = [c["amount"] for c in schedules]
    start = (0, zero, 0, zero, 0, zero)
    # A state holds only what the schedules open on the current date still owe;
    # any other schedule not yet settled is untouched and owes its full amount.
    layer: dict[tuple, tuple] = {(): (start, {}, None, None)}
    layers = []
    for n in range(count):
        i = live[n]
        nxt_layer: dict[tuple, tuple] = {}
        for key, (cost, owed, _prev, _k) in layer.items():
            for k, gap in [(None, 0)] + [(k, g) for k, g in options[i] if owed.get(k, initial[k]) > 0]:
                nxt = owed if k is None else {**owed, k: owed.get(k, initial[k]) - pool[i]["amount"]}
                settled = closing({j: nxt.get(j, initial[j]) for j in closes_after[n]}, closes_after[n])
                total = add(add(cost, (0, zero, 0, zero, gap, zero)), settled)
                if n + 1 < count:
                    carry = {j: nxt.get(j, initial[j]) for j in open_at[n + 1]}
                    nkey = tuple(carry.values())
                else:
                    carry, nkey = {}, ()
                if nkey not in nxt_layer or total < nxt_layer[nkey][0]:
                    nxt_layer[nkey] = (total, carry, key, k)
                    if len(nxt_layer) > MAX_MATCH_STATES:
                        return _greedy_contributions(schedules, pool, live, options), False
        layers.append(nxt_layer)
        layer = nxt_layer
    out: dict[int, int] = {}
    key = min(layer, key=lambda kk: layer[kk][0])
    for n in range(count - 1, -1, -1):
        _cost, _owed, prev, k = layers[n][key]
        if k is not None:
            out[live[n]] = k
        key = prev
    return out, True


def _greedy_contributions(schedules: list[dict], pool: list[dict], live: list[int], options: list) -> dict[int, int]:
    owed, out = [c["amount"] for c in schedules], {}
    for i in live:
        for k, _gap in options[i]:
            if owed[k] > 0:
                out[i], owed[k] = k, owed[k] - pool[i]["amount"]
                break
    return out


def _contributions(pf: dict, first: str, last: str, today: str) -> dict:
    """Match scheduled contributions to contribution transactions.

    Transactions dated after the as-of day are ignored. A transaction counts
    for a schedule from EARLY_DAYS before to LATE_DAYS after it; several may
    fill one schedule (a split payment) and each pays at most one schedule.
    The matching covers every schedule and transaction in the file, not just
    this period, so each week reports the same assignment and a payment is
    never credited to two weeks.
    """
    schedule = pf["contributions"]
    tx = pf["transactions"]
    pool = sorted((t for t in (tx or []) if t["type"] == "contribution" and t["date"] <= today),
                  key=lambda t: (t["date"], t["symbol"] or "", t["amount"]))
    in_period_tx = [i for i, t in enumerate(pool) if first <= t["date"] <= last]
    if not schedule:
        return {"status": "unscheduled", "rows": [],
                "unscheduled_contributions": [{**pool[i], "amount": _n(pool[i]["amount"])} for i in in_period_tx],
                "applied_to_other_periods": [], "matching": "exact",
                "note": "no contribution schedule in the file"}
    # All schedules take part; only the period's rows are reported below.
    in_period = sorted(schedule, key=lambda c: (c["scheduled_on"], c["symbol"] or "", c["amount"]))
    used: set[int] = set()
    taken: dict[int, list[int]] = {k: [] for k in range(len(in_period))}

    def fits(c: dict, t: dict) -> bool:
        return c["symbol"] is None or t["symbol"] == c["symbol"]

    # Each transaction pays at most one schedule. The assignment is chosen as a
    # whole (exact search; greedy rules leave fully paid weeks marked missed):
    # most schedules paid in full, then the smallest shortfall, then the
    # nearest dates, then the least overpaid.
    assignment, exact = _assign_contributions(in_period, pool, fits, today)
    for i, k in sorted(assignment.items()):
        used.add(i)
        taken[k].append(i)

    rows = []
    for k, c in enumerate(in_period):
        if not first <= c["scheduled_on"] <= last:
            continue
        row: dict[str, Any] = {"scheduled_on": c["scheduled_on"], "amount": _n(c["amount"]), "symbol": c["symbol"]}
        paid = sum((pool[i]["amount"] for i in taken[k]), Decimal(0))
        grace_end = _shift(c["scheduled_on"], LATE_DAYS)
        if taken[k]:
            row.update(matched=[{"date": pool[i]["date"], "amount": _n(pool[i]["amount"])} for i in taken[k]],
                       matched_amount=_n(paid))
        if paid >= c["amount"]:
            row["status"] = "completed"
        elif c["scheduled_on"] > today:
            row["status"] = "not_yet_due"
        elif tx is None or not _covers(pf["transactions_cover"], c["scheduled_on"]):
            row["status"] = "unknown"
            row["reason"] = "no transaction history covering this date"
        elif today <= grace_end or not _covers(pf["transactions_cover"], min(grace_end, today)):
            # Inside the posting window (weekends, holidays): not a miss yet.
            row["status"] = "awaiting_posting"
        else:
            row["status"] = "partial" if taken[k] else "missed"
        rows.append(row)
    # A payment made this period for a schedule in another period is listed
    # here, so every payment dated in the period is visible somewhere.
    elsewhere = [{**pool[i], "amount": _n(pool[i]["amount"]), "applied_to": in_period[assignment[i]]["scheduled_on"],
                  "applied_to_symbol": in_period[assignment[i]]["symbol"]}
                 for i in in_period_tx if i in assignment
                 and not first <= in_period[assignment[i]]["scheduled_on"] <= last]
    out = {"status": "scheduled" if rows else "none_due_in_period", "rows": rows,
           "unscheduled_contributions": [{**pool[i], "amount": _n(pool[i]["amount"])}
                                         for i in in_period_tx if i not in used],
           "applied_to_other_periods": elsewhere, "matching": "exact" if exact else "approximate"}
    if not exact:
        out["note"] = ("too many overlapping schedules to match exactly; nearest-first matching was used, "
                       "so a schedule may show as partial or missed although it was paid")
    return out


def _flows(pf: dict, first: str, last: str, today: str) -> dict:
    tx = pf["transactions"]
    if tx is None:
        return {"status": "unknown", "note": "no transaction history in the file"}
    end = _cover_end(first, last, today)
    period = [t for t in tx if first <= t["date"] <= end]
    inflow = sum((t["amount"] for t in period if t["type"] in ("deposit", "contribution")), Decimal(0))
    outflow = sum((t["amount"] for t in period if t["type"] == "withdrawal"), Decimal(0))
    covered = _covers(pf["transactions_cover"], first) and _covers(pf["transactions_cover"], end)
    return {"status": "complete" if covered else "partial", "through": end,
            "deposits_and_contributions": _n(inflow), "withdrawals": _n(outflow), "net_flows": _n(inflow - outflow),
            "note": "Cash flows, not investment gains."}


def _change(pf: dict, weights: dict, flows: dict, values_current: bool) -> dict:
    if pf["start_value"] is None or weights["status"] != "computed" or flows["status"] != "complete" \
            or not values_current:
        return {"status": "unavailable",
                "note": ("needs start_value, values observed at the end of the period for the whole portfolio and "
                         "complete transaction history")}
    end = Decimal(weights["portfolio_value"])
    change = end - pf["start_value"] - Decimal(flows["net_flows"])
    return {"status": "computed", "start_value": _n(pf["start_value"]), "end_value": _n(end),
            "net_flows": flows["net_flows"], "change_excluding_flows": _n(change)}


def _dividends(pf: dict, first: str, last: str, today: str) -> dict:
    divs = pf["dividends"]
    end = _cover_end(first, last, today)
    if divs is None or not (_covers(pf["dividends_cover"], first) and _covers(pf["dividends_cover"], end)):
        return {"status": "unknown", "received_total": None,
                "note": "no dividend history covering the whole period; not treated as zero"}
    in_period = [d for d in divs if first <= d["pay_date"] <= last]
    received = [d for d in in_period if d["status"] == "received" and d["pay_date"] <= today]
    future = [d for d in in_period if d["status"] == "received" and d["pay_date"] > today]
    expected = [d for d in in_period if d["status"] != "received"]
    return {"status": "known", "received_total": _n(sum((d["amount"] for d in received), Decimal(0))),
            "received": [{**d, "amount": _n(d["amount"])} for d in received],
            "received_dated_after_as_of": [{**d, "amount": _n(d["amount"])} for d in future],
            "announced_or_projected_not_counted": [{**d, "amount": _n(d["amount"])} for d in expected]}


def _theses(pf: dict, first: str, last: str, today: str) -> tuple[list[dict], list[str]]:
    """Latest thesis review per holding up to the end of the period (and not after the as-of day).

    A change or invalidation recorded before the period stands until a later
    review says otherwise. Two different statuses on the same latest date are
    a conflict, not decided by file order.
    """
    reviews = [t for t in (pf["thesis_reviews"] or []) if t["date"] <= min(last, today)]
    held = {h["symbol"] for h in pf["holdings"]}
    out = []
    for h in pf["holdings"]:
        events = [t for t in reviews if t["symbol"] == h["symbol"]]
        row = {"symbol": h["symbol"], "rationale": h["rationale"], "invalidation": h["invalidation"],
               "status": "no_review_recorded", "reviewed_on": None, "in_period": False,
               "evidence_ref": None, "note": None}
        if events:
            day = max(t["date"] for t in events)
            latest = [t for t in events if t["date"] == day]
            statuses = {t["status"] for t in latest}
            if len(statuses) > 1:
                row.update(status="conflicting", reviewed_on=day, in_period=first <= day,
                           conflicting_statuses=sorted(statuses))
            else:
                t = latest[0]
                row.update(status=t["status"], reviewed_on=day, in_period=first <= day,
                           evidence_ref=t["evidence_ref"], note=t["note"])
        out.append(row)
    # Only reviews made in this period for symbols not held are worth asking about.
    unheld = sorted({t["symbol"] for t in reviews if t["symbol"] not in held and t["date"] >= first})
    return out, unheld


def _values_current(observed: str, last: str, today: str) -> tuple[bool, str | None]:
    """Values must be observed at the period end: not before min(last, today), not after a later trading day.

    Nor after the as-of day: flows are counted only up to the as-of day, so
    later values would carry later deposits into the change as a gain.
    """
    needed = min(last, today)
    if observed > today:
        return False, f"values: observed {observed}, after the as-of day {today}"
    if observed < needed:
        return False, f"values: observed {observed}, before {needed}"
    day = date.fromisoformat(last)
    while day.isoformat() < observed:
        day += timedelta(days=1)
        if day.weekday() < 5:  # a weekday after the period: later flows and prices may be in the values
            return False, f"values: observed {observed}, after the period end {last}"
    return True, None


def _slug(text: str) -> str:
    """A readable id part; when that loses characters (BF/B, non-ASCII), a short
    hash of the original keeps different symbols apart regardless of order."""
    slug = re.sub(r"[^a-z0-9.]+", "-", text.lower()).strip("-")
    if slug != text.lower():
        slug = f"{slug or 'x'}-{hashlib.sha256(text.encode('utf-8')).hexdigest()[:6]}"
    return slug


def investment_view(portfolio: dict | None, meta: dict | None, first: str, last: str, when: datetime) -> dict:
    if portfolio is None:
        return {"status": "no_input", "note": "no --portfolio file; the investment view has no data",
                "follow_up_questions": [{"id": "portfolio-file", "question": "Which holdings, targets and cash "
                                         "should the investment review use (`--portfolio`)?", "evidence_ids": []}]}
    today = when.astimezone(_NY).date().isoformat()
    observed = datetime.fromisoformat(portfolio["as_of"]).astimezone(_NY).date().isoformat()
    values_current, values_gap = _values_current(observed, last, today)
    late_flows = [tx for tx in (portfolio["transactions"] or []) if last < tx["date"] <= observed
                  and tx["type"] in ("deposit", "contribution", "withdrawal")]
    if values_current and late_flows:
        # Weekend values may follow the period, but flows stop at the period end:
        # a weekend deposit inside the values would read as a gain.
        values_current = False
        values_gap = (f"values: observed {observed}, after cash flows dated after the period end "
                      f"({', '.join(sorted({tx['date'] for tx in late_flows}))})")
    weights = _weights(portfolio)
    contributions = _contributions(portfolio, first, last, today)
    flows = _flows(portfolio, first, last, today)
    dividends = _dividends(portfolio, first, last, today)
    theses, unheld = _theses(portfolio, first, last, today)
    change = _change(portfolio, weights, flows, values_current)

    checks = []  # items worth a look, each backed by data
    for row in weights["rows"]:
        if row.get("check") == "outside_tolerance":
            checks.append({"kind": "allocation", "symbol": row["symbol"],
                           "detail": f"{row['actual_pct']}% vs target {row['target_pct']}% "
                                     f"({row['beyond_tolerance_pp']} pp beyond tolerance)"})
    for row in contributions["rows"]:
        if row["status"] in ("missed", "partial"):
            detail = (f"{row['amount']} scheduled {row['scheduled_on']} not found" if row["status"] == "missed" else
                      f"{row['amount']} scheduled {row['scheduled_on']}, {row['matched_amount']} made")
            checks.append({"kind": "contribution", "symbol": row["symbol"], "detail": detail,
                           "on": row["scheduled_on"]})
    gaps = []
    for t in theses:
        if t["status"] in ("changed", "invalidated"):
            if t["evidence_ref"]:
                since = "this period" if t["in_period"] else f"{t['reviewed_on']}, still standing"
                checks.append({"kind": "thesis", "symbol": t["symbol"],
                               "detail": f"thesis {t['status']} ({since}; {t['evidence_ref']})"})
            else:
                gaps.append(f"thesis {t['symbol']}: marked {t['status']} without an evidence_ref")
        elif t["status"] == "conflicting":
            checks.append({"kind": "thesis", "symbol": t["symbol"],
                           "detail": f"different thesis statuses recorded on {t['reviewed_on']} "
                                     f"({', '.join(t['conflicting_statuses'])})"})
    if unheld:
        gaps.append(f"thesis reviews for symbols not in holdings: {', '.join(unheld)}")
    if values_gap:
        gaps.append(values_gap)
    if weights["status"] != "computed":
        gaps.append(f"weights: {weights['reason']}")
    elif not any(r["check"] in ("within_tolerance", "outside_tolerance") for r in weights["rows"]):
        gaps.append("allocation: no holding has both a target and a tolerance, so nothing was checked")
    if any(r["status"] == "unknown" for r in contributions["rows"]):
        gaps.append("contributions: transaction history does not cover a scheduled date")
    if flows["status"] != "complete":
        gaps.append("cash flows: transaction history does not cover the whole period")
    if portfolio["start_value"] is None:
        gaps.append("change in value: no start_value")
    if dividends["status"] == "unknown":
        gaps.append("dividends: history does not cover the period")
    if checks:
        status = "changes_to_check"
    elif gaps:
        status = "insufficient_data"
    else:
        status = "no_material_change"

    questions = []
    seen_ids: set[str] = set()

    def stable_id(*parts: str) -> str:
        """Built from what the question is about, never its position, so a carried
        question (review followup) is matched only by the same question next week."""
        base = "-".join(_slug(p) for p in parts if p)
        qid, n = base, 2
        while qid in seen_ids:
            qid, n = f"{base}-{n}", n + 1
        seen_ids.add(qid)
        return qid

    for c in checks:
        questions.append({"id": stable_id(c["kind"], c["symbol"] or "portfolio", c.get("on")),
                          "question": f"{c['symbol'] or 'Portfolio'}: {c['detail']}. Does your plan say to act, "
                                      "or to wait for the next scheduled review?",
                          "evidence_ids": [c["symbol"]] if c["symbol"] else []})
    for g in gaps:
        questions.append({"id": stable_id("data", re.sub(r"[^a-z0-9]+", "-", g.split(":")[0].lower()).strip("-")), "question": f"Missing for a full review: {g}. "
                          "Can you add it to the portfolio file?", "evidence_ids": []})
    return {
        "status": status,
        "status_note": {"no_material_change": "Nothing in the data calls for a change; no action is suggested.",
                        "insufficient_data": "Not enough data to say whether anything changed.",
                        "changes_to_check": "Some items moved outside your plan; review them against your rules."}[status],
        "source": meta,
        "allocation": weights,
        "contributions": contributions,
        "cash_flows": flows,
        "change_excluding_flows": change,
        "dividends": dividends,
        "holding_theses": theses,
        "values_observed_on": observed,
        "checks": checks,
        "data_gaps": gaps,
        "not_measured": "Trading frequency and win rate are not used to judge long-term holdings.",
        "follow_up_questions": questions,
    }


def weekly_review_report(state_dir: Path, mode: str, start: str, end: str, **kw) -> dict:
    """The weekly report plus the open follow-up questions it carries (issue #33; read only)."""
    data = _weekly_review_report(state_dir, mode, start, end, **kw)
    scope = data["scope"]
    goals_by_type = ({"trade": scope["trade"].get("goal_ids") or [],
                      "investment": scope["investment"].get("goal_ids") or []} if mode == "both"
                     else {mode: scope.get("goal_ids") or []})
    carried = followups.carried_for_report(state_dir, data["period"]["to"], goals_by_type)
    data["carried_followups"] = carried["items"]
    data["carried_followups_warning"] = carried["warning"]
    return data


def _weekly_review_report(state_dir: Path, mode: str, start: str, end: str, *, as_of: datetime | str | None = None,
                         portfolio_file: Path | None = None, evidence_file: Path | None = None,
                         record_ids: list[str] | None = None, goal_ids: list[str] | None = None) -> dict:
    """The `review weekly` report for --mode trade, investment or both.

    ``goal_ids`` (issue #30) limits the trade view to records linked to those
    goals, and requires the portfolio file to name one of them in ``goal_id``:
    a whole-account file is never used as one goal's allocation.
    """
    if mode not in ("trade", "investment", "both"):
        raise ReviewError(f"mode must be trade, investment or both, got {mode!r}")
    first, last = weekly_review._period(start, end)
    when = weekly_review._as_of(as_of)
    if mode == "trade":
        return weekly_review.weekly_trade_review(state_dir, first, last, as_of=when, evidence_file=evidence_file,
                                                 record_ids=record_ids, goal_ids=goal_ids)
    portfolio, meta = load_portfolio(portfolio_file) if portfolio_file else (None, None)
    inv_scope = _investment_scope(state_dir, goal_ids, portfolio)
    investment = investment_view(portfolio, meta, first, last, when)
    if mode == "investment":
        return {
            "format": weekly_review.WEEKLY_FORMAT, "mode": "investment", "output_type": "portfolio_review",
            "period": {"from": first, "to": last, "timezone": NEW_YORK, "inclusive": True},
            "as_of": when.isoformat(),
            "scope": inv_scope,
            "provenance": {"portfolio": meta},
            "freshness": {"portfolio_values_as_of": meta["values_as_of"] if meta else None},
            "investment": investment,
            "follow_up_questions": investment["follow_up_questions"],
            "human_decision_gate": _GATE,
        }
    trade = weekly_review.weekly_trade_review(state_dir, first, last, as_of=when, evidence_file=evidence_file,
                                              record_ids=record_ids, goal_ids=goal_ids)
    held = {h["symbol"] for h in (portfolio or {}).get("holdings", [])}
    traded = {ticker.strip().upper() for ticker in trade["decisions"]["tickers"].values()}
    return {
        "format": weekly_review.WEEKLY_FORMAT, "mode": "both", "output_type": "journal_and_portfolio_review",
        "period": trade["period"], "as_of": trade["as_of"],
        "scope": {"trade": trade["scope"], "investment": inv_scope,
                  "unclassified_records": trade["scope"]["unclassified_records"],
                  "shared_symbols": sorted(held & traded),
                  "note": ("Trades come from decision records, long-term holdings from the portfolio file. A symbol "
                           "in both stays in both sections, each judged by its own goal; nothing is moved between "
                           "them by ticker. Cash and portfolio value appear only in the investment section.")},
        "summary": {"trade": {"decisions": trade["decisions"]["counts"], "executions": trade["activity"]["executions"],
                              "closed_in_period": len(trade["outcomes"]["closed_in_period"])},
                    "investment": {"status": investment["status"]}},
        "trade": trade,
        "investment": investment,
        "follow_up_questions": {"trade": trade["follow_up_questions"],
                                "investment": investment["follow_up_questions"]},
        "human_decision_gate": _GATE,
    }


def _investment_scope(state_dir: Path, goal_ids: list[str] | None, portfolio: dict | None) -> dict:
    goal_defs, selected = goals.resolve(state_dir, goal_ids) if goal_ids else (None, [])
    file_goal = (portfolio or {}).get("goal_id")
    if selected and portfolio is not None and file_goal not in selected:
        raise ReviewError(f"--goal {', '.join(selected)}: the portfolio file names goal_id {file_goal!r}; give a "
                          "portfolio file kept for that goal (the whole-account allocation is not used as a goal's)")
    if file_goal is not None and goal_defs is None:
        goal_defs = goals.load_goals(state_dir)
    if file_goal is not None and goal_defs is not None and file_goal not in goal_defs:
        raise ReviewError(f"the portfolio file names goal_id {file_goal!r}, which is not in {goals.goals_path(state_dir)}")
    return {"kind": "portfolio_file", "goal_ids": [file_goal] if file_goal else [],
            "goals": goals.goal_summary(goal_defs, [file_goal] if file_goal else []), "unclassified_records": 0,
            "allocation_basis": "holdings plus cash in this portfolio file",
            "note": ("The investment view covers the holdings in the portfolio file only"
                     + (f", kept for goal {file_goal}." if file_goal else "; it names no goal."))}


_GATE = ("This review reports what the data shows against your own plan. You decide whether anything changes; "
         "it places no orders and suggests no trade.")


# --- Markdown --------------------------------------------------------------------


def render_investment_markdown(view: dict) -> list[str]:
    lines = []
    if view["status"] == "no_input":
        return [f"- {view['note']}"]
    src = view["source"]
    lines += [f"- Portfolio file: {src['file']} (values as of {src['values_as_of']}"
              + (f", source {src['source']}" if src.get("source") else "") + f"; sha256 {src['sha256'][:12]})",
              f"- Result: {view['status']}. {view['status_note']}", "", "### Allocation"]
    alloc = view["allocation"]
    if alloc["status"] != "computed":
        lines.append(f"- Weights not computed: {alloc['reason']}")
    else:
        lines.append(f"- Denominator: {alloc['denominator']} = {alloc['portfolio_value']}; cash {alloc['cash_pct']}%")
        for r in alloc["rows"]:
            if r["check"] in ("within_tolerance", "outside_tolerance"):
                lines.append(f"- {r['symbol']}: {r['actual_pct']}% vs target {r['target_pct']}% "
                             f"(drift {r['drift_pp']} pp, tolerance ±{r['tolerance_pp']} pp, {r['check']}"
                             + (f", {r['beyond_tolerance_pp']} pp beyond" if r["check"] == "outside_tolerance" else "")
                             + ")")
            else:
                lines.append(f"- {r['symbol']}: {r['actual_pct']}% ({r['check']})")
    lines += ["", "### Contributions and cash flows"]
    contrib = view["contributions"]
    if contrib["rows"]:
        lines += [f"- {r['scheduled_on']} {r['amount']}{' ' + r['symbol'] if r['symbol'] else ''}: {r['status']}"
                  + (" (" + ", ".join(f"{m['amount']} on {m['date']}" for m in r["matched"]) + ")"
                     if r.get("matched") else "")
                  for r in contrib["rows"]]
    else:
        lines.append(f"- Contributions: {contrib['status']}")
    if contrib.get("unscheduled_contributions"):
        lines.append(f"- Contributions with no schedule: {len(contrib['unscheduled_contributions'])}")
    for c in contrib.get("applied_to_other_periods") or []:
        lines.append(f"- {c['amount']} on {c['date']} counted for the contribution scheduled {c['applied_to']}"
                     + (f" ({c['applied_to_symbol']})" if c.get("applied_to_symbol") else ""))
    if contrib.get("matching") == "approximate" and (contrib["rows"] or contrib.get("applied_to_other_periods")):
        lines.append(f"- Note: {contrib['note']}")
    flows = view["cash_flows"]
    if flows["status"] == "unknown":
        lines.append(f"- Cash flows: unknown ({flows['note']})")
    else:
        lines.append(f"- Net flows {flows['net_flows']} (in {flows['deposits_and_contributions']}, out "
                     f"{flows['withdrawals']}; history {flows['status']}). {flows['note']}")
    change = view["change_excluding_flows"]
    lines.append(f"- Change excluding flows: {change['change_excluding_flows']}" if change["status"] == "computed"
                 else f"- Change excluding flows: unavailable ({change['note']})")
    lines += ["", "### Dividends"]
    div = view["dividends"]
    if div["status"] == "unknown":
        lines.append(f"- Unknown: {div['note']}")
    else:
        lines.append(f"- Received in the period: {div['received_total']}")
        if div["announced_or_projected_not_counted"]:
            lines.append(f"- Announced or projected, not counted: {len(div['announced_or_projected_not_counted'])}")
        if div["received_dated_after_as_of"]:
            lines.append(f"- Marked received but dated after the as-of time, not counted: "
                         f"{len(div['received_dated_after_as_of'])}")
    lines += ["", "### Holding theses"]
    for t in view["holding_theses"]:
        lines.append(f"- {t['symbol']}: {t['status']}"
                     + (f" on {t['reviewed_on']}" if t["reviewed_on"] else "")
                     + (f" ({t['evidence_ref']})" if t["evidence_ref"] else "")
                     + f"; rationale: {t['rationale'] or '-'}; invalidation: {t['invalidation'] or '-'}")
    if view["data_gaps"]:
        lines += ["", "### Missing for a full review"] + [f"- {g}" for g in view["data_gaps"]]
    lines += ["", f"- {view['not_measured']}"]
    return lines


def render_markdown(data: dict) -> str:
    body = _render_markdown(data)
    carried = data.get("carried_followups")
    if carried is None:
        return body
    lines = ["## Carried follow-up questions (`review followup`)"]
    if data.get("carried_followups_warning"):
        lines.append(f"- Not shown: {data['carried_followups_warning']}")
    lines += [f"- {c['followup_id']} [{c['review_type']}{' / ' + ','.join(c['goal_ids']) if c['goal_ids'] else ''}] "
              f"{c['question']} (due {c['due']}{', due by the end of this period' if c['due_by_period_end'] else ''}; "
              f"from {c['review_id']})"
              for c in carried] or ["- None open"]
    section = "\n".join(lines) + "\n\n"
    if "## Human decision gate" not in body:
        return body + "\n" + section
    return body.replace("## Human decision gate", section + "## Human decision gate", 1)


def _render_markdown(data: dict) -> str:
    if data["mode"] == "trade":
        return weekly_review.render_markdown(data)
    p = data["period"]
    if data["mode"] == "investment":
        lines = [f"# Weekly Investment Review: {p['from']} to {p['to']} ({p['timezone']}, both days included)", "",
                 f"As of {data['as_of']}. Format {data['format']}.", ""]
        lines += render_investment_markdown(data["investment"])
        lines += ["", "## Questions for next week"]
        lines += [f"- {q['question']}" for q in data["follow_up_questions"]] or ["- None"]
        lines += ["", "## Human decision gate", data["human_decision_gate"], ""]
        return "\n".join(lines)
    s = data["summary"]
    lines = [f"# Weekly Review: {p['from']} to {p['to']} ({p['timezone']}, both days included)", "",
             f"As of {data['as_of']}. Format {data['format']}.", "", "## Summary",
             f"- Trading: enter {s['trade']['decisions']['enter']}, wait {s['trade']['decisions']['wait']}, pass "
             f"{s['trade']['decisions']['pass']}; executions {s['trade']['executions']}; closed in the period "
             f"{s['trade']['closed_in_period']}",
             f"- Long-term: {s['investment']['status']}",
             f"- Unclassified trade records: {data['scope']['unclassified_records']}"
             + (f"; symbols in both views: {', '.join(data['scope']['shared_symbols'])}"
                if data["scope"]["shared_symbols"] else ""),
             "", "## Trading", ""]
    trade_md = weekly_review.render_markdown(data["trade"]).split("\n")
    # The trade body without its title, questions and gate: those are shared below.
    body = trade_md[2:trade_md.index("## Questions for next week")]
    lines += [("#" + line if line.startswith("## ") else line) for line in body]
    lines += ["## Long-term investing", ""]
    lines += render_investment_markdown(data["investment"])
    lines += ["", "## Next questions", "### Trading"]
    lines += [f"- {q['question']}" for q in data["follow_up_questions"]["trade"]] or ["- None"]
    lines += ["### Long-term investing"]
    lines += [f"- {q['question']}" for q in data["follow_up_questions"]["investment"]] or ["- None"]
    lines += ["", "## Human decision gate", data["human_decision_gate"], ""]
    return "\n".join(lines)
