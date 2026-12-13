"""Position concentration from a dated portfolio snapshot: `portfolio check` (Practice 05, issue #29).

Reads one saved single-account snapshot, either a synthetic JSON file
(``--snapshot``) or a finished Alpaca capture directory (``--capture``), and
compares each position's market value divided by account equity with a
user-defined cap. Long-only USD portfolios only. Nothing is fetched or written.

Rules:

* The weight is market value / account equity, compared with the cap before
  any rounding. A weight equal to the cap is within it.
* A check that cannot be trusted is withheld with a reason instead of being
  computed: nonpositive equity, a currency other than the account's or not
  USD, a duplicated symbol, a short or negative position, a missing value,
  stale data, or a position timestamp that does not match the account's.
* Cash is reported separately from securities and is never a position.
* Weights do not measure ETF overlap (two funds holding the same stocks) or
  leverage-adjusted exposure (a leveraged ETF counts at market value).
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .review import ReviewError

FORMAT = "hermes-portfolio-check/v1"
SNAPSHOT_FIELDS = ("as_of", "source", "account", "positions")
ACCOUNT_FIELDS = ("id", "currency", "equity", "cash", "as_of")
POSITION_FIELDS = ("symbol", "qty", "market_value", "currency", "side", "as_of")
DEFAULT_MAX_AGE_HOURS = 24
TIMESTAMP_TOLERANCE = timedelta(minutes=5)
LIMITS = ("Weights are market value divided by account equity. They do not measure ETF overlap (two funds "
          "holding the same stocks) or leverage-adjusted exposure (a leveraged fund counts at its market value). "
          "Only US equities and ETFs are checked; other asset classes are withheld.")
MAX_AMOUNT = Decimal("1e15")
_SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9./:-]{0,39}")
GATE = ("This check reports weights against your own cap. You decide whether anything changes; it places no "
        "orders and suggests no trade.")


class PortfolioError(ReviewError):
    """The snapshot cannot be read at all (exit 2)."""


# --- reading ------------------------------------------------------------------------


def _number(value: Any) -> Decimal | None:
    """Decimal, or None when missing or not a finite number (the check is then withheld)."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    if isinstance(value, str) and (len(value) > 40 or "_" in value):
        return None
    try:
        number = Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None
    if not number.is_finite() or abs(number) > MAX_AMOUNT:
        return None
    return number


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _mask(raw: Any) -> str | None:
    text = str(raw) if raw not in (None, "") else ""
    return None if not text else ("…" + text[-4:] if len(text) > 4 else "…")


def _strict(item: Any, allowed: tuple[str, ...], where: str) -> dict:
    if not isinstance(item, dict):
        raise PortfolioError(f"{where} must be a JSON object")
    unknown = sorted(set(item) - set(allowed))
    if unknown:
        raise PortfolioError(f"{where}: unknown field(s): {', '.join(unknown)}; allowed: {', '.join(allowed)}")
    return item


def load_snapshot(path: Path) -> dict:
    """A synthetic or exported single-account snapshot (JSON)."""
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError) as exc:  # ValueError covers JSON and decode errors
        raise PortfolioError(f"{path}: unreadable snapshot ({exc.__class__.__name__})") from exc
    data = _strict(data, SNAPSHOT_FIELDS, path.name)
    account = _strict(data.get("account"), ACCOUNT_FIELDS, "account")
    positions = data.get("positions")
    if not isinstance(positions, list):
        raise PortfolioError("positions must be a list (use [] for a cash-only account)")
    snapshot_time = data.get("as_of")
    rows = []
    for n, item in enumerate(positions, start=1):
        item = _strict(item, POSITION_FIELDS, f"positions[{n}]")
        rows.append({"symbol": item.get("symbol"), "qty": item.get("qty"), "market_value": item.get("market_value"),
                     "currency": item.get("currency", account.get("currency")), "side": item.get("side", "long"),
                     "as_of": item.get("as_of", snapshot_time), "asset_class": None})
    return {
        "source": {"kind": "snapshot_file", "file": path.name, "sha256": hashlib.sha256(raw).hexdigest(),
                   "label": data.get("source")},
        "account": {"id": _mask(account.get("id")), "currency": account.get("currency"),
                    "equity": account.get("equity"), "cash": account.get("cash"),
                    "as_of": account.get("as_of", snapshot_time)},
        "positions": rows,
    }


def load_capture(capture_dir: Path) -> dict:
    """A finished Alpaca capture: account from account-001.json, positions from the one positions file."""
    try:
        manifest = json.loads((capture_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise PortfolioError(f"{capture_dir}: no readable manifest.json; not a finished capture") from exc
    if not isinstance(manifest, dict):
        raise PortfolioError(f"{capture_dir}: manifest.json is not an object")
    if manifest.get("status") == "account_mismatch":
        raise PortfolioError("capture status is account_mismatch; positions are not attributable to one account")
    op = (manifest.get("operations") or {}).get("positions") or {}
    if op.get("status") != "complete" or op.get("complete") is not True:
        raise PortfolioError(f"positions were not read completely (status {op.get('status', 'not requested')})")
    # The same attribution rules as the CTS bridge: the alias is bound to the observed account and the
    # account was re-read unchanged after the positions.
    meta = manifest.get("account") if isinstance(manifest.get("account"), dict) else {}
    if meta.get("binding") not in ("new", "verified"):
        raise PortfolioError(f"account binding is {meta.get('binding')!r}; positions are not attributable to the account")
    recheck = meta.get("recheck") if isinstance(meta.get("recheck"), dict) else {}
    if not meta.get("account_id") or recheck.get("account_id") != meta.get("account_id"):
        raise PortfolioError("the account was not re-read unchanged after the capture; attribution is unconfirmed")
    files = {f.get("path"): f for f in manifest.get("files") or [] if isinstance(f, dict)}

    def page(name: str) -> tuple[Any, str | None]:
        entry = files.get(name)
        if entry is None:
            raise PortfolioError(f"{name} is not listed in the capture manifest")
        try:
            body = (capture_dir / name).read_bytes()
        except OSError as exc:
            raise PortfolioError(f"{name} is listed in the manifest but cannot be read") from exc
        if hashlib.sha256(body).hexdigest() != entry.get("sha256"):
            raise PortfolioError(f"{name} does not match the hash in the manifest; it was changed after capture")
        try:
            return json.loads(body.decode("utf-8")), entry.get("received_at")
        except (ValueError, RecursionError) as exc:
            raise PortfolioError(f"{name} is not readable JSON") from exc

    position_files = [f for f in files.values() if f.get("operation") == "positions"]
    if len(position_files) != 1:
        raise PortfolioError(f"expected one positions file in the manifest, found {len(position_files)}")
    account, account_time = page("account-001.json")
    positions, positions_time = page(position_files[0]["path"])
    if not isinstance(account, dict) or not isinstance(positions, list):
        raise PortfolioError("capture account or positions page has an unexpected shape")
    if account.get("id") != meta.get("account_id"):
        raise PortfolioError("account-001.json is not the account named in the manifest")
    rows = []
    for item in positions:
        item = item if isinstance(item, dict) else {}
        qty = _number(item.get("qty"))
        side = item.get("side") or ("short" if qty is not None and qty < 0 else "long")
        rows.append({"symbol": item.get("symbol"), "qty": item.get("qty"), "market_value": item.get("market_value"),
                     # Alpaca positions carry no currency; they are in the account currency.
                     "currency": account.get("currency"), "side": side, "as_of": positions_time,
                     "asset_class": item.get("asset_class")})
    return {
        "source": {"kind": "alpaca_capture", "capture_id": manifest.get("capture_id"),
                   "environment": manifest.get("environment"), "files": ["account-001.json",
                                                                         position_files[0]["path"]]},
        "account": {"id": _mask(account.get("id") or account.get("account_number")),
                    "currency": account.get("currency"), "equity": account.get("equity"),
                    "cash": account.get("cash"), "as_of": account_time},
        "positions": rows,
    }


# --- the check ------------------------------------------------------------------------


def _pct(value: Decimal) -> str:
    text = format(value.quantize(Decimal("0.01"), ROUND_HALF_UP).normalize(), "f")
    return "0" if text == "-0" else text


def _money(value: Decimal) -> str:
    text = format(value.quantize(Decimal("0.01"), ROUND_HALF_UP), "f")
    return "0.00" if text == "-0.00" else text


def check(snapshot: dict, *, cap_pct: Any = None, as_of: datetime | None = None,
          max_age_hours: float = DEFAULT_MAX_AGE_HOURS) -> dict:
    now = (as_of or datetime.now(timezone.utc))
    if now.tzinfo is None:
        raise PortfolioError("--as-of needs a UTC offset")
    cap = None
    if cap_pct is not None:
        cap = _number(cap_pct)
        if cap is None or cap < Decimal("0.01") or cap > 100:
            raise PortfolioError(f"--cap-pct must be a number from 0.01 to 100, got {cap_pct!r}")
    account = snapshot["account"]
    equity, cash = _number(account["equity"]), _number(account["cash"])
    currency = account["currency"]
    account_time = _time(account["as_of"])

    account_issues = []  # withhold every check
    if equity is None:
        account_issues.append("account equity is missing or not a number")
    elif equity <= 0:
        account_issues.append(f"account equity is {_money(equity)}; weights need positive equity")
    if currency != "USD":
        account_issues.append(f"account currency is {currency!r}; only USD accounts are supported")
    if account_time is None:
        account_issues.append("account has no as-of time with a UTC offset")
    else:
        age = now - account_time
        if age > timedelta(hours=max_age_hours):
            account_issues.append(f"data is stale: observed {account_time.isoformat()}, "
                                  f"{age.total_seconds() / 3600:.1f} h before {now.isoformat()} "
                                  f"(limit {max_age_hours:g} h)")
        elif age < -TIMESTAMP_TOLERANCE:
            account_issues.append(f"account as-of {account_time.isoformat()} is after the check time {now.isoformat()}")

    symbols = [p["symbol"].strip().upper() if isinstance(p["symbol"], str)
               and _SYMBOL.fullmatch(p["symbol"].strip().upper()) else None for p in snapshot["positions"]]
    duplicated = {s for s in symbols if s and symbols.count(s) > 1}
    rows = []
    securities = Decimal(0)
    securities_complete = True
    for p, symbol in zip(snapshot["positions"], symbols):
        value = _number(p["market_value"])
        qty = _number(p["qty"])
        reasons = []
        side = p["side"].strip().lower() if isinstance(p["side"], str) else None
        included = True   # counted in the securities total
        if not symbol:
            reasons.append("no symbol, or not a plain ticker")
        if symbol in duplicated:
            reasons.append("symbol appears more than once in the snapshot")
        if value is None:
            reasons.append("market value is missing or not a number")
            securities_complete = False
        if qty is None:
            reasons.append("quantity is missing or not a number")
        if side == "short" or (value is not None and value < 0) or (qty is not None and qty < 0):
            reasons.append("short or negative position; only long-only portfolios are supported")
            included = False
        elif side != "long":
            reasons.append(f"side {p['side']!r} is not long or short")
            included = False
        if p["currency"] != currency:
            reasons.append(f"position currency {p['currency']!r} differs from the account currency {currency!r}")
            included = False
        if p.get("asset_class") not in (None, "us_equity"):
            reasons.append(f"asset class {p['asset_class']!r} is not a US equity or ETF")
        position_time = _time(p["as_of"])
        if position_time is None:
            reasons.append("no as-of time with a UTC offset")
        elif account_time is not None and abs(position_time - account_time) > TIMESTAMP_TOLERANCE:
            reasons.append(f"observed {position_time.isoformat()}, not within "
                           f"{int(TIMESTAMP_TOLERANCE.total_seconds() // 60)} min of the account "
                           f"({account_time.isoformat()})")
        if value is not None and included:
            securities += value
        elif value is not None:
            securities_complete = False
        row: dict[str, Any] = {"symbol": symbol, "market_value": _money(value) if value is not None else None}
        weight = value / equity if (value is not None and equity is not None and equity > 0) else None
        if account_issues or reasons:
            row.update(check="withheld", reasons=account_issues + reasons)
        elif cap is None:
            row.update(weight_pct=_pct(weight * 100), check="no_cap")
        else:
            exact = weight * 100
            above = value * 100 > cap * equity   # exact: no division before the comparison
            shown = _pct(exact - cap) if above else "0"
            row.update(weight_pct=_pct(exact), cap_pct=format(cap.normalize(), "f"),
                       check="above_cap" if above else "within_cap",
                       excess_pp=("<0.01" if above and shown == "0" else shown))
        rows.append(row)

    cash_block: dict[str, Any] = {"value": _money(cash) if cash is not None else None,
                                  "note": "Cash is reported separately and is never a position."}
    if cash is not None and equity is not None and equity > 0 and not account_issues:
        cash_block["pct_of_equity"] = _pct(cash / equity * 100)
    residual = None
    if cash is not None and equity is not None and securities_complete:
        residual = equity - cash - securities
    above = [r["symbol"] for r in rows if r["check"] == "above_cap"]
    withheld = [r for r in rows if r["check"] == "withheld"]
    if account_issues:
        status = "withheld"
    elif above:
        status = "above_cap"
    elif withheld:
        status = "partly_withheld"
    elif cap is None:
        status = "weights_only"
    else:
        status = "within_cap"
    return {
        "format": FORMAT,
        "output_type": "risk_posture",
        "status": status,
        "as_of": now.isoformat(),
        "provenance": snapshot["source"],
        "freshness": {"account_as_of": account["as_of"], "max_age_hours": max_age_hours,
                      "positions_as_of": sorted({str(p["as_of"]) for p in snapshot["positions"]})},
        "account": {"id": account["id"], "currency": currency,
                    "equity": _money(equity) if equity is not None else None},
        "cap_pct": format(cap.normalize(), "f") if cap is not None else None,
        "account_issues": account_issues,
        "cash": cash_block,
        "securities": {"market_value": _money(securities) if securities_complete else None,
                       "count": len(rows)},
        "equity_minus_cash_and_securities": _money(residual) if residual is not None else None,
        "positions": rows,
        "above_cap": above,
        "withheld_count": len(withheld),
        "limits": LIMITS,
        "human_decision_gate": GATE,
    }


def render_markdown(data: dict) -> str:
    src = data["provenance"]
    where = (f"snapshot file {src['file']} (sha256 {src['sha256'][:12]})" if src["kind"] == "snapshot_file"
             else f"Alpaca capture {src['capture_id']} ({src['environment']})")
    acct = data["account"]
    lines = [f"# Portfolio concentration check: {data['status']}", "",
             f"Risk posture review as of {data['as_of']}. Format {data['format']}.",
             f"- Source: {where}", f"- Account {acct['id'] or '-'}: equity {acct['equity'] or '-'} {acct['currency']};"
             f" observed {data['freshness']['account_as_of']} (stale after {data['freshness']['max_age_hours']:g} h)",
             f"- Cap: {data['cap_pct'] + '% of equity per position' if data['cap_pct'] else 'none set; weights only'}"]
    if data["account_issues"]:
        lines += ["", "## Checks withheld for the whole account"] + [f"- {r}" for r in data["account_issues"]]
    lines += ["", "## Positions"]
    for r in data["positions"]:
        name = r["symbol"] or "(no symbol)"
        if r["check"] == "withheld":
            lines.append(f"- {name}: withheld ({'; '.join(r['reasons'])})")
        elif r["check"] == "no_cap":
            lines.append(f"- {name}: {r['weight_pct']}% of equity (value {r['market_value']})")
        else:
            lines.append(f"- {name}: {r['weight_pct']}% vs cap {r['cap_pct']}% ({r['check']}"
                         + (f", {r['excess_pp']} pp above" if r["check"] == "above_cap" else "")
                         + f"; value {r['market_value']})")
    if not data["positions"]:
        lines.append("- None (cash only)")
    cash = data["cash"]
    lines += ["", "## Cash and securities",
              f"- Cash: {cash['value'] or 'unknown'}"
              + (f" ({cash['pct_of_equity']}% of equity)" if cash.get("pct_of_equity") else "") + f". {cash['note']}",
              f"- Securities market value: {data['securities']['market_value'] or 'incomplete'}"]
    if data["withheld_count"]:
        lines.insert(lines.index("## Positions") + 1, f"- {data['withheld_count']} position(s) withheld; see reasons.")
    if data["equity_minus_cash_and_securities"] not in (None, "0.00"):
        lines.append(f"- Equity minus cash and securities: {data['equity_minus_cash_and_securities']}")
    lines += ["", "## Limits", data["limits"], "", "## Human decision gate", data["human_decision_gate"], ""]
    return "\n".join(lines)
