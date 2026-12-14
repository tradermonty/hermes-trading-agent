"""Weekly Investment Review (`review weekly --mode investment | both`, issue #32).

Period: Mon 2026-12-07 to Fri 2026-12-11 (New York). All data is synthetic
(SYN-* symbols); nothing touches a network.
"""
from __future__ import annotations

import copy
from datetime import date, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path

import pytest
import yaml

from hermes_trading_runtime import review
from hermes_trading_runtime import weekly_investment as wi
from hermes_trading_runtime.cli import main

FIRST, LAST = "2026-12-07", "2026-12-11"
AS_OF = "2026-12-12T10:00:00-05:00"

BASE = {
    "as_of": "2026-12-11T16:00:00-05:00",
    "source": "synthetic test portfolio",
    "cash": 10000,
    "start_value": 100000,
    "tolerance_pct": 3,
    "holdings": [
        {"symbol": "SYN-ETF", "market_value": 35000, "target_weight_pct": 30,
         "rationale": "Broad index core.", "invalidation": "Expense ratio above 0.5%."},
        {"symbol": "SYN-DIV", "market_value": 55000, "target_weight_pct": 55,
         "rationale": "Dividend growth.", "invalidation": "Dividend cut."},
    ],
    "contributions": [],
    "transactions": [],
    "transactions_cover": {"from": "2026-12-01", "to": "2026-12-11"},
    "dividends": [],
    "dividends_cover": {"from": "2026-12-01", "to": "2026-12-11"},
    "thesis_reviews": [],
}


def _pf(tmp_path: Path, name: str = "pf.yaml", **changes) -> Path:
    data = copy.deepcopy(BASE)
    for key, value in changes.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    path = tmp_path / name
    path.write_text(yaml.safe_dump(data))
    return path


def _inv(state: Path, path: Path | None, **kw) -> dict:
    return wi.weekly_review_report(state, "investment", FIRST, LAST, as_of=AS_OF, portfolio_file=path,
                                   **kw)["investment"]


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


# --- allocation ---------------------------------------------------------------


def test_drift_and_tolerance_example(state: Path, tmp_path: Path):
    view = _inv(state, _pf(tmp_path))
    rows = {r["symbol"]: r for r in view["allocation"]["rows"]}
    # 35,000 / (35,000 + 55,000 + 10,000) = 35%; target 30% ±3 pp.
    assert rows["SYN-ETF"]["actual_pct"] == "35"
    assert rows["SYN-ETF"]["drift_pp"] == "5"
    assert rows["SYN-ETF"]["beyond_tolerance_pp"] == "2"
    assert rows["SYN-ETF"]["check"] == "outside_tolerance"
    assert rows["SYN-DIV"]["check"] == "within_tolerance"
    assert view["status"] == "changes_to_check"


def test_drift_exactly_at_tolerance_is_not_flagged(state: Path, tmp_path: Path):
    holdings = copy.deepcopy(BASE["holdings"])
    holdings[0]["target_weight_pct"] = 32
    view = _inv(state, _pf(tmp_path, holdings=holdings))
    row = next(r for r in view["allocation"]["rows"] if r["symbol"] == "SYN-ETF")
    assert row["check"] == "within_tolerance"


def test_weights_withheld_without_full_portfolio_values(state: Path, tmp_path: Path):
    holdings = copy.deepcopy(BASE["holdings"])
    holdings[1].pop("market_value")
    view = _inv(state, _pf(tmp_path, holdings=holdings))
    assert view["allocation"]["status"] == "unavailable"
    assert "account total" in view["allocation"]["reason"]
    assert view["status"] == "insufficient_data"
    view = _inv(state, _pf(tmp_path, "nocash.yaml", cash=None))
    assert view["allocation"]["status"] == "unavailable"


# --- contributions, flows, dividends -------------------------------------------


def test_contribution_states(state: Path, tmp_path: Path):
    contributions = [{"scheduled_on": "2026-12-08", "amount": 500, "symbol": "SYN-ETF"},
                     {"scheduled_on": "2026-12-09", "amount": 300, "symbol": "SYN-DIV"},
                     {"scheduled_on": "2026-12-11", "amount": 200}]
    transactions = [{"date": "2026-12-08", "type": "contribution", "symbol": "SYN-ETF", "amount": 500}]
    pf = _pf(tmp_path, contributions=contributions, transactions=transactions)
    view = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of="2026-12-10T12:00:00-05:00",
                                   portfolio_file=pf)["investment"]
    states = [r["status"] for r in view["contributions"]["rows"]]
    # 12-09 is one day late: inside the posting window, so not a miss yet.
    assert states == ["completed", "awaiting_posting", "not_yet_due"]
    assert not any(c["kind"] == "contribution" for c in view["checks"])


def test_contribution_unknown_without_history_and_unscheduled(state: Path, tmp_path: Path):
    pf = _pf(tmp_path, contributions=[{"scheduled_on": "2026-12-08", "amount": 500}], transactions=None)
    assert _inv(state, pf)["contributions"]["rows"][0]["status"] == "unknown"
    pf = _pf(tmp_path, "unsched.yaml", contributions=None)
    assert _inv(state, pf)["contributions"]["status"] == "unscheduled"


def test_deposits_are_flows_not_gains(state: Path, tmp_path: Path):
    transactions = [{"date": "2026-12-08", "type": "deposit", "amount": 1000},
                    {"date": "2026-12-09", "type": "contribution", "symbol": "SYN-ETF", "amount": 500}]
    pf = _pf(tmp_path, transactions=transactions, start_value=97000)
    view = _inv(state, pf)
    assert view["cash_flows"]["net_flows"] == "1500"
    # 100,000 end - 97,000 start - 1,500 flows = 1,500 change from the investments.
    assert view["change_excluding_flows"]["change_excluding_flows"] == "1500"


def test_deposit_only_week_shows_no_gain(state: Path, tmp_path: Path):
    pf = _pf(tmp_path, transactions=[{"date": "2026-12-08", "type": "deposit", "amount": 3000}], start_value=97000)
    assert _inv(state, pf)["change_excluding_flows"]["change_excluding_flows"] == "0"


def test_dividends_received_vs_projected_and_missing_history(state: Path, tmp_path: Path):
    divs = [{"symbol": "SYN-DIV", "pay_date": "2026-12-09", "amount": 120, "status": "received"},
            {"symbol": "SYN-DIV", "pay_date": "2026-12-10", "amount": 80, "status": "announced"},
            {"symbol": "SYN-ETF", "pay_date": "2026-12-11", "amount": 50, "status": "projected"}]
    view = _inv(state, _pf(tmp_path, dividends=divs))
    assert view["dividends"]["received_total"] == "120"
    assert len(view["dividends"]["announced_or_projected_not_counted"]) == 2
    missing = _inv(state, _pf(tmp_path, "nodiv.yaml", dividends=None))
    assert missing["dividends"]["status"] == "unknown" and missing["dividends"]["received_total"] is None
    partial = _inv(state, _pf(tmp_path, "part.yaml", dividends_cover={"from": "2026-12-09", "to": "2026-12-11"}))
    assert partial["dividends"]["status"] == "unknown"


# --- quiet weeks and theses ---------------------------------------------------


def _balanced(tmp_path: Path, name: str = "quiet.yaml", **changes) -> Path:
    holdings = copy.deepcopy(BASE["holdings"])
    holdings[0]["target_weight_pct"] = 35
    return _pf(tmp_path, name, holdings=holdings, **changes)


def test_quiet_week_with_full_data_is_no_material_change(state: Path, tmp_path: Path):
    view = _inv(state, _balanced(tmp_path))
    assert view["status"] == "no_material_change"
    assert view["follow_up_questions"] == []
    assert "no action" in view["status_note"]


def test_quiet_week_without_data_is_insufficient_not_no_change(state: Path, tmp_path: Path):
    view = _inv(state, _balanced(tmp_path, dividends=None))
    assert view["status"] == "insufficient_data"


def test_thesis_change_needs_a_recorded_review(state: Path, tmp_path: Path):
    reviews = [{"symbol": "SYN-DIV", "date": "2026-12-09", "status": "changed", "evidence_ref": "notes/syn-div.md"}]
    view = _inv(state, _balanced(tmp_path, thesis_reviews=reviews))
    theses = {t["symbol"]: t for t in view["holding_theses"]}
    assert theses["SYN-DIV"]["status"] == "changed"
    assert theses["SYN-ETF"]["status"] == "no_review_recorded"
    assert view["status"] == "changes_to_check"


def test_no_trading_metrics_in_investment_view(state: Path, tmp_path: Path):
    text = json.dumps(_inv(state, _pf(tmp_path)))
    assert "win_rate" not in text and "r_stats" not in text


def test_holiday_week_works(state: Path, tmp_path: Path):
    data = wi.weekly_review_report(state, "investment", "2026-12-21", "2026-12-25", as_of="2026-12-26T10:00:00-05:00",
                                   portfolio_file=_pf(tmp_path, transactions_cover={"from": "2026-12-01",
                                                                                     "to": "2026-12-25"},
                                                      dividends_cover={"from": "2026-12-01", "to": "2026-12-25"}))
    assert data["period"]["to"] == "2026-12-25"
    assert data["investment"]["status"] in ("changes_to_check", "no_material_change")


# --- input checks -------------------------------------------------------------


@pytest.mark.parametrize(("changes", "message"), [
    ({"as_of": None}, "as_of"),
    ({"currency": "EUR"}, "only USD"),
    ({"account_number": "123"}, "unknown field"),
    ({"holdings": [{"symbol": "SYN-A", "market_value": -1}]}, "non-negative"),
    ({"holdings": [{"symbol": "SYN-A", "market_value": 1}, {"symbol": "syn-a", "market_value": 2}]}, "twice"),
    ({"holdings": [{"symbol": "SYN-A", "market_value": 1, "target_weight_pct": 70},
                   {"symbol": "SYN-B", "market_value": 1, "target_weight_pct": 40}]}, "more than 100"),
    ({"dividends": [{"symbol": "SYN-A", "pay_date": "2026-12-09", "amount": 1, "status": "maybe"}]}, "status"),
])
def test_bad_portfolio_files_are_refused(state: Path, tmp_path: Path, changes, message):
    with pytest.raises(review.ReviewError, match=message):
        _inv(state, _pf(tmp_path, **changes))


def test_no_portfolio_file_is_no_input(state: Path):
    view = _inv(state, None)
    assert view["status"] == "no_input"


# --- both mode -------------------------------------------------------------------


def _record(state: Path, ticker: str, decision: str = "pass") -> str:
    base = {"ticker": ticker, "setup": "breakout", "decision_date": "2026-12-08", "decision": decision,
            "evaluability": "assessable", "rationale": "Synthetic.",
            "outcome": {"status": "not_taken" if decision != "enter" else "open"}}
    if decision != "enter":
        base["skip_reason"] = "Synthetic skip."
    return review.save_record(state, review.validate_record(base)).record_id


def test_both_keeps_same_symbol_in_each_goal_and_counts_unclassified_once(state: Path, tmp_path: Path):
    _record(state, "SYN-ETF", "enter")
    _record(state, "SYN-X")
    data = wi.weekly_review_report(state, "both", FIRST, LAST, as_of=AS_OF, portfolio_file=_pf(tmp_path))
    assert data["scope"]["shared_symbols"] == ["SYN-ETF"]
    assert data["scope"]["unclassified_records"] == 2
    assert data["summary"]["trade"]["decisions"] == {"enter": 1, "wait": 0, "pass": 1}
    assert data["summary"]["investment"]["status"] == "changes_to_check"
    assert set(data["follow_up_questions"]) == {"trade", "investment"}
    md = wi.render_markdown(data)
    assert md.count("## Questions for next week") == 0
    assert md.count("## Human decision gate") == 1
    assert "## Trading" in md and "## Long-term investing" in md
    # Cash appears only in the investment section.
    assert "cash" not in json.dumps(data["trade"]).lower().replace("cash flows", "")


def test_both_keeps_trade_view_without_portfolio_and_investment_view_without_records(state: Path, tmp_path: Path):
    _record(state, "SYN-X")
    no_pf = wi.weekly_review_report(state, "both", FIRST, LAST, as_of=AS_OF)
    assert no_pf["investment"]["status"] == "no_input"
    assert no_pf["trade"]["decisions"]["counts"]["pass"] == 1
    empty = tmp_path / "empty"
    empty.mkdir()
    no_records = wi.weekly_review_report(empty, "both", FIRST, LAST, as_of=AS_OF, portfolio_file=_pf(tmp_path))
    assert no_records["trade"]["activity"]["journal"] == "no_journal_records"
    assert no_records["investment"]["status"] == "changes_to_check"


def test_markdown_and_json_numbers_agree_and_repeat(state: Path, tmp_path: Path):
    pf = _pf(tmp_path)
    a = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of=AS_OF, portfolio_file=pf)
    b = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of=AS_OF, portfolio_file=pf)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    md = wi.render_markdown(a)
    row = next(r for r in a["investment"]["allocation"]["rows"] if r["symbol"] == "SYN-ETF")
    assert f"{row['actual_pct']}% vs target {row['target_pct']}%" in md
    assert f"{row['beyond_tolerance_pp']} pp beyond" in md


def test_trade_mode_is_unchanged(state: Path):
    data = wi.weekly_review_report(state, "trade", FIRST, LAST, as_of=AS_OF)
    assert data["mode"] == "trade" and "r_stats" in data["outcomes"]


# --- CLI ----------------------------------------------------------------------------


@pytest.fixture
def cli_env(monkeypatch, home: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(("HERMES_", "ALPACA_", "APCA_", "CLAUDE_TRADING")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    state_dir = home / "st"
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(state_dir))
    return state_dir


@pytest.mark.parametrize("mode", ["investment", "both"])
def test_cli_modes(cli_env: Path, capsys, tmp_path: Path, mode: str):
    argv = ["review", "weekly", "--mode", mode, "--from", FIRST, "--to", LAST, "--as-of", AS_OF,
            "--portfolio", str(_pf(tmp_path))]
    assert main(argv) == 0
    assert "SYN-ETF: 35% vs target 30%" in capsys.readouterr().out
    assert main([*argv, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == mode
    assert not cli_env.exists()   # nothing written


def test_cli_portfolio_with_trade_mode_is_a_usage_error(cli_env: Path, tmp_path: Path):
    assert main(["review", "weekly", "--mode", "trade", "--from", FIRST, "--to", LAST,
                 "--portfolio", str(_pf(tmp_path))]) == 2


# --- review fixes ----------------------------------------------------------------


def test_one_transaction_satisfies_one_schedule_and_short_amounts_are_partial(state: Path, tmp_path: Path):
    contributions = [{"scheduled_on": "2026-12-08", "amount": 500, "symbol": "SYN-ETF"},
                     {"scheduled_on": "2026-12-09", "amount": 500, "symbol": "SYN-ETF"},
                     {"scheduled_on": "2026-12-09", "amount": 200}]
    transactions = [{"date": "2026-12-08", "type": "contribution", "symbol": "SYN-ETF", "amount": 5}]
    view = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of="2026-12-20T12:00:00-05:00",
                                   portfolio_file=_balanced(tmp_path, contributions=contributions, transactions=transactions,
                                                            transactions_cover={"from": "2026-12-01", "to": "2026-12-20"}))["investment"]
    assert [r["status"] for r in view["contributions"]["rows"]] == ["partial", "missed", "missed"]
    assert view["status"] == "changes_to_check"
    ids = [q["id"] for q in view["follow_up_questions"]]
    assert len(ids) == len(set(ids))


def test_contribution_due_today_is_not_a_miss(state: Path, tmp_path: Path):
    pf = _balanced(tmp_path, contributions=[{"scheduled_on": "2026-12-11", "amount": 500}])
    view = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of="2026-12-11T18:00:00-05:00",
                                   portfolio_file=pf)["investment"]
    assert view["contributions"]["rows"][0]["status"] == "awaiting_posting"
    assert view["status"] == "no_material_change"


def test_empty_schedule_is_unscheduled_and_unmatched_contributions_are_listed(state: Path, tmp_path: Path):
    tx = [{"date": "2026-12-08", "type": "contribution", "symbol": "SYN-ETF", "amount": 500}]
    view = _inv(state, _balanced(tmp_path, contributions=[], transactions=tx))
    assert view["contributions"]["status"] == "unscheduled"
    assert len(view["contributions"]["unscheduled_contributions"]) == 1


def test_missing_flows_or_start_value_is_not_no_change(state: Path, tmp_path: Path):
    no_tx = _inv(state, _balanced(tmp_path, "notx.yaml", transactions=None, transactions_cover=None))
    assert no_tx["status"] == "insufficient_data"
    assert any(g.startswith("cash flows") for g in no_tx["data_gaps"])
    no_start = _inv(state, _balanced(tmp_path, "nostart.yaml", start_value=None))
    assert no_start["status"] == "insufficient_data"


def test_stale_values_are_a_gap(state: Path, tmp_path: Path):
    view = _inv(state, _balanced(tmp_path, as_of="2025-01-01T16:00:00-05:00"))
    assert view["status"] == "insufficient_data"
    assert any(g.startswith("values: observed 2025-01-01") for g in view["data_gaps"])
    assert view["change_excluding_flows"]["status"] == "unavailable"


def test_earlier_invalidation_still_stands(state: Path, tmp_path: Path):
    reviews = [{"symbol": "SYN-DIV", "date": "2026-12-02", "status": "invalidated", "evidence_ref": "notes/cut.md"}]
    view = _inv(state, _balanced(tmp_path, thesis_reviews=reviews))
    t = next(t for t in view["holding_theses"] if t["symbol"] == "SYN-DIV")
    assert (t["status"], t["reviewed_on"], t["in_period"]) == ("invalidated", "2026-12-02", False)
    assert view["status"] == "changes_to_check"


def test_same_day_conflicting_thesis_reviews_and_unreferenced_changes_are_gaps(state: Path, tmp_path: Path):
    reviews = [{"symbol": "SYN-DIV", "date": "2026-12-09", "status": "invalidated", "evidence_ref": "a"},
               {"symbol": "SYN-DIV", "date": "2026-12-09", "status": "intact", "evidence_ref": "b"},
               {"symbol": "SYN-ETF", "date": "2026-12-09", "status": "changed"},
               {"symbol": "SYN-OLD", "date": "2026-12-09", "status": "intact"}]
    view = _inv(state, _balanced(tmp_path, thesis_reviews=reviews))
    assert view["status"] == "changes_to_check"
    assert any("different thesis statuses" in c["detail"] for c in view["checks"])
    gaps = " | ".join(view["data_gaps"])
    assert "without an evidence_ref" in gaps and "SYN-OLD" in gaps


def test_received_dividend_dated_after_as_of_is_not_counted(state: Path, tmp_path: Path):
    divs = [{"symbol": "SYN-DIV", "pay_date": "2026-12-11", "amount": 9, "status": "received"}]
    view = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of="2026-12-08T12:00:00-05:00",
                                   portfolio_file=_pf(tmp_path, dividends=divs))["investment"]
    assert view["dividends"]["received_total"] == "0"
    assert len(view["dividends"]["received_dated_after_as_of"]) == 1


def test_flag_and_printed_excess_agree_at_the_margin(state: Path, tmp_path: Path):
    holdings = copy.deepcopy(BASE["holdings"])
    holdings[0]["market_value"] = 33004   # 33.004% -> 33.00%: drift 3.00, not beyond ±3
    view = _inv(state, _pf(tmp_path, holdings=holdings, cash=11996))
    row = next(r for r in view["allocation"]["rows"] if r["symbol"] == "SYN-ETF")
    assert row["check"] == "within_tolerance" and row["beyond_tolerance_pp"] == "0"


def test_holdings_without_target_are_not_checked_and_not_a_gap(state: Path, tmp_path: Path):
    holdings = copy.deepcopy(BASE["holdings"])
    holdings[0]["target_weight_pct"] = None
    view = _inv(state, _pf(tmp_path, holdings=holdings))
    row = next(r for r in view["allocation"]["rows"] if r["symbol"] == "SYN-ETF")
    assert row["check"] == "not_checked_no_target"
    assert view["status"] == "no_material_change"


def test_both_markdown_keeps_trade_warnings(state: Path, tmp_path: Path):
    rid = _record(state, "SYN-X")
    path = state / "reviews" / "records" / f"{rid}.json"
    path.write_text(path.read_text().replace("SYN-X", "SYN-Y"))
    _record(state, "SYN-Z")
    data = wi.weekly_review_report(state, "both", FIRST, LAST, as_of=AS_OF, portfolio_file=_pf(tmp_path))
    assert "WARNING: 1 record(s) failed the integrity check" in wi.render_markdown(data)


def test_cli_investment_refuses_trade_only_options(cli_env: Path, tmp_path: Path):
    assert main(["review", "weekly", "--mode", "investment", "--from", FIRST, "--to", LAST,
                 "--portfolio", str(_pf(tmp_path)), "--record", "rec-20261201T000000000000Z-deadbeef"]) == 2


def test_cli_investment_works_with_a_bad_state_dir(monkeypatch, cli_env: Path, tmp_path: Path, capsys):
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", "relative/not/allowed")
    assert main(["review", "weekly", "--mode", "investment", "--from", FIRST, "--to", LAST, "--as-of", AS_OF,
                 "--portfolio", str(_pf(tmp_path))]) == 0


# --- second review round ----------------------------------------------------------


def _late(state: Path, tmp_path: Path, contributions, transactions, as_of="2026-12-20T12:00:00-05:00"):
    pf = _balanced(tmp_path, contributions=contributions, transactions=transactions,
                   transactions_cover={"from": "2026-12-01", "to": "2026-12-20"})
    return wi.weekly_review_report(state, "investment", FIRST, LAST, as_of=as_of, portfolio_file=pf)["investment"]


def test_exact_date_match_wins_regardless_of_file_order(state: Path, tmp_path: Path):
    sched = [{"scheduled_on": "2026-12-07", "amount": 100}, {"scheduled_on": "2026-12-10", "amount": 100}]
    for tx in ([{"date": "2026-12-10", "type": "contribution", "amount": 100}],
               [{"date": "2026-12-10", "type": "contribution", "amount": 100},
                {"date": "2026-12-07", "type": "contribution", "amount": 100}]):
        rows = _late(state, tmp_path, sched, tx)["contributions"]["rows"]
        assert rows[1]["status"] == "completed" and rows[1]["matched"][0]["date"] == "2026-12-10"
    assert rows[0]["matched"][0]["date"] == "2026-12-07"


def test_early_contribution_before_period_counts(state: Path, tmp_path: Path):
    rows = _late(state, tmp_path, [{"scheduled_on": "2026-12-07", "amount": 100}],
                 [{"date": "2026-12-05", "type": "contribution", "amount": 100}])["contributions"]["rows"]
    assert rows[0]["status"] == "completed"


def test_split_contribution_is_completed(state: Path, tmp_path: Path):
    view = _late(state, tmp_path, [{"scheduled_on": "2026-12-07", "amount": 100}],
                 [{"date": "2026-12-07", "type": "contribution", "amount": 60},
                  {"date": "2026-12-08", "type": "contribution", "amount": 40}])
    assert view["contributions"]["rows"][0]["status"] == "completed"
    assert view["contributions"]["unscheduled_contributions"] == []


def test_future_dated_items_do_not_count(state: Path, tmp_path: Path):
    reviews = [{"symbol": "SYN-DIV", "date": "2026-12-11", "status": "invalidated", "evidence_ref": "x"}]
    pf = _balanced(tmp_path, contributions=[{"scheduled_on": "2026-12-08", "amount": 100}],
                   transactions=[{"date": "2026-12-11", "type": "contribution", "amount": 100}],
                   thesis_reviews=reviews)
    view = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of="2026-12-09T12:00:00-05:00",
                                   portfolio_file=pf)["investment"]
    assert view["contributions"]["rows"][0]["status"] == "awaiting_posting"
    assert next(t for t in view["holding_theses"] if t["symbol"] == "SYN-DIV")["status"] == "no_review_recorded"


def test_weekend_schedule_is_not_missed_next_day(state: Path, tmp_path: Path):
    pf = _balanced(tmp_path, contributions=[{"scheduled_on": "2026-12-12", "amount": 100}],
                   transactions_cover={"from": "2026-12-01", "to": "2026-12-13"},
                   dividends_cover={"from": "2026-12-01", "to": "2026-12-13"}, as_of="2026-12-11T16:00:00-05:00")
    view = wi.weekly_review_report(state, "investment", FIRST, "2026-12-13", as_of="2026-12-13T12:00:00-05:00",
                                   portfolio_file=pf)["investment"]
    assert view["contributions"]["rows"][0]["status"] == "awaiting_posting"


def test_values_observed_after_the_period_are_a_gap(state: Path, tmp_path: Path):
    view = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of="2026-12-31T12:00:00-05:00",
                                   portfolio_file=_balanced(tmp_path, as_of="2026-12-30T16:00:00-05:00"))["investment"]
    assert any("after the period end" in g for g in view["data_gaps"])
    assert view["change_excluding_flows"]["status"] == "unavailable"
    weekend = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of="2026-12-13T12:00:00-05:00",
                                      portfolio_file=_balanced(tmp_path, "wk.yaml",
                                                               as_of="2026-12-12T10:00:00-05:00"))["investment"]
    assert weekend["status"] == "no_material_change"


def test_nothing_checkable_is_not_no_change(state: Path, tmp_path: Path):
    holdings = [{**h, "target_weight_pct": None} for h in BASE["holdings"]]
    view = _inv(state, _pf(tmp_path, holdings=holdings))
    assert view["status"] == "insufficient_data"


def test_mid_period_run_can_be_complete(state: Path, tmp_path: Path):
    pf = _balanced(tmp_path, as_of="2026-12-10T16:00:00-05:00",
                   transactions_cover={"from": "2026-12-01", "to": "2026-12-10"},
                   dividends_cover={"from": "2026-12-01", "to": "2026-12-10"})
    view = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of="2026-12-10T18:00:00-05:00",
                                   portfolio_file=pf)["investment"]
    assert view["status"] == "no_material_change"


def test_cli_investment_needs_portfolio(cli_env: Path):
    assert main(["review", "weekly", "--mode", "investment", "--from", FIRST, "--to", LAST]) == 2


def test_values_after_the_as_of_day_are_not_used_for_the_change(state: Path, tmp_path: Path):
    # Monday 1,000; review as of Wednesday; Friday deposit of 200 and Friday value 1,200: no gain.
    holdings = [{"symbol": "SYN-ETF", "market_value": 1000, "target_weight_pct": 80,
                 "rationale": "Core.", "invalidation": "Fees rise."}]
    pf = _pf(tmp_path, as_of="2026-12-11T16:00:00-05:00", cash=200, start_value=1000, holdings=holdings,
             transactions=[{"date": "2026-12-11", "type": "deposit", "amount": 200}])
    view = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of="2026-12-09T12:00:00-05:00",
                                   portfolio_file=pf)["investment"]
    assert view["change_excluding_flows"]["status"] == "unavailable"
    assert any("after the as-of day" in g for g in view["data_gaps"])
    # The same file reviewed after the period: the deposit is a flow, not a gain.
    view = _inv(state, pf)
    assert view["change_excluding_flows"]["change_excluding_flows"] == "0"


def test_one_payment_is_not_credited_to_two_weeks(state: Path, tmp_path: Path):
    # Schedules on Friday 12-11 and the next Monday 12-14; one payment on Monday.
    contributions = [{"scheduled_on": "2026-12-11", "amount": 500, "symbol": "SYN-ETF"},
                     {"scheduled_on": "2026-12-14", "amount": 500, "symbol": "SYN-ETF"}]
    transactions = [{"date": "2026-12-14", "type": "contribution", "symbol": "SYN-ETF", "amount": 500}]
    pf = _pf(tmp_path, contributions=contributions, transactions=transactions,
             transactions_cover={"from": "2026-12-01", "to": "2026-12-25"})
    week1 = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of="2026-12-26T10:00:00-05:00",
                                    portfolio_file=pf)["investment"]["contributions"]["rows"]
    week2 = wi.weekly_review_report(state, "investment", "2026-12-14", "2026-12-18",
                                    as_of="2026-12-26T10:00:00-05:00", portfolio_file=pf
                                    )["investment"]["contributions"]["rows"]
    assert [r["status"] for r in week1] == ["missed"]
    assert [r["status"] for r in week2] == ["completed"]


def test_weekend_deposit_inside_weekend_values_is_not_a_gain(state: Path, tmp_path: Path):
    pf = _pf(tmp_path, as_of="2026-12-12T12:00:00-05:00", start_value=99800,
             transactions=[{"date": "2026-12-12", "type": "deposit", "amount": 200}])
    view = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of="2026-12-12T18:00:00-05:00",
                                   portfolio_file=pf)["investment"]
    assert view["change_excluding_flows"]["status"] == "unavailable"
    assert any("after the period end" in g for g in view["data_gaps"])


def _rows(state: Path, pf: Path, first: str, last: str) -> list[str]:
    view = wi.weekly_review_report(state, "investment", first, last, as_of="2026-12-26T10:00:00-05:00",
                                   portfolio_file=pf)["investment"]
    return [r["status"] for r in view["contributions"]["rows"]]


def test_payment_goes_to_the_nearest_schedule(state: Path, tmp_path: Path):
    # Monday schedules 12-07 and 12-14, one payment on Friday 12-11: 3 days early for 12-14, 4 late for 12-07.
    pf = _pf(tmp_path, contributions=[{"scheduled_on": "2026-12-07", "amount": 500},
                                      {"scheduled_on": "2026-12-14", "amount": 500}],
             transactions=[{"date": "2026-12-11", "type": "contribution", "symbol": "SYN-ETF", "amount": 500}],
             transactions_cover={"from": "2026-12-01", "to": "2026-12-25"})
    assert _rows(state, pf, FIRST, LAST) == ["missed"]
    assert _rows(state, pf, "2026-12-14", "2026-12-18") == ["completed"]


def test_a_schedule_is_not_credited_beyond_its_amount(state: Path, tmp_path: Path):
    # Friday 500 paid 300 Friday + 200 Monday; Monday 500 paid 500 Monday. Both complete.
    pf = _pf(tmp_path, contributions=[{"scheduled_on": "2026-12-11", "amount": 500},
                                      {"scheduled_on": "2026-12-14", "amount": 500}],
             transactions=[{"date": "2026-12-11", "type": "contribution", "symbol": "SYN-ETF", "amount": 300},
                           {"date": "2026-12-14", "type": "contribution", "symbol": "SYN-ETF", "amount": 200},
                           {"date": "2026-12-14", "type": "contribution", "symbol": "SYN-ETF", "amount": 500}],
             transactions_cover={"from": "2026-12-01", "to": "2026-12-25"})
    assert _rows(state, pf, FIRST, LAST) == ["completed"]
    assert _rows(state, pf, "2026-12-14", "2026-12-18") == ["completed"]


def test_payments_fill_what_is_owed_before_overpaying(state: Path, tmp_path: Path):
    # Thu 12-10 500 and Mon 12-14 500; payments 300 Thu, 200 Fri, 500 Fri: both schedules are paid in full.
    pf = _pf(tmp_path, contributions=[{"scheduled_on": "2026-12-10", "amount": 500},
                                      {"scheduled_on": "2026-12-14", "amount": 500}],
             transactions=[{"date": "2026-12-10", "type": "contribution", "symbol": "SYN-ETF", "amount": 300},
                           {"date": "2026-12-11", "type": "contribution", "symbol": "SYN-ETF", "amount": 200},
                           {"date": "2026-12-11", "type": "contribution", "symbol": "SYN-ETF", "amount": 500}],
             transactions_cover={"from": "2026-12-01", "to": "2026-12-25"})
    view = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of="2026-12-26T10:00:00-05:00",
                                   portfolio_file=pf)["investment"]
    row = view["contributions"]["rows"][0]
    assert row["status"] == "completed" and row["matched_amount"] == "500"
    assert _rows(state, pf, "2026-12-14", "2026-12-18") == ["completed"]


def test_assignment_is_chosen_as_a_whole(state: Path, tmp_path: Path):
    # Fri 12-11 300 and Tue 12-15 500; payments 500 Mon 12-14 and 300 Tue 12-15.
    # Nearest-first would give the 300 to 12-15 and leave 12-11 unpaid; both can be paid in full.
    pf = _pf(tmp_path, contributions=[{"scheduled_on": "2026-12-11", "amount": 300},
                                      {"scheduled_on": "2026-12-15", "amount": 500}],
             transactions=[{"date": "2026-12-14", "type": "contribution", "symbol": "SYN-ETF", "amount": 500},
                           {"date": "2026-12-15", "type": "contribution", "symbol": "SYN-ETF", "amount": 300}],
             transactions_cover={"from": "2026-12-01", "to": "2026-12-25"})
    assert _rows(state, pf, FIRST, LAST) == ["completed"]
    assert _rows(state, pf, "2026-12-14", "2026-12-18") == ["completed"]


def test_adjacent_weeks_never_credit_more_than_was_paid(state: Path, tmp_path: Path):
    contributions = [{"scheduled_on": "2026-12-10", "amount": 100}, {"scheduled_on": "2026-12-10", "amount": 500},
                     {"scheduled_on": "2026-12-17", "amount": 500}]
    transactions = [{"date": d, "type": "contribution", "symbol": "SYN-ETF", "amount": a}
                    for d, a in (("2026-12-14", 300), ("2026-12-19", 200), ("2026-12-13", 300))]
    pf = _pf(tmp_path, contributions=contributions, transactions=transactions,
             transactions_cover={"from": "2026-12-01", "to": "2026-12-25"})
    matched = Decimal(0)
    for first, last in ((FIRST, LAST), ("2026-12-14", "2026-12-18")):
        view = wi.weekly_review_report(state, "investment", first, last, as_of="2026-12-26T10:00:00-05:00",
                                       portfolio_file=pf)["investment"]
        matched += sum((Decimal(r.get("matched_amount", "0")) for r in view["contributions"]["rows"]), Decimal(0))
    assert matched <= 800


def _contrib(state: Path, pf: Path, first: str, last: str, as_of: str) -> dict:
    return wi.weekly_review_report(state, "investment", first, last, as_of=as_of,
                                   portfolio_file=pf)["investment"]["contributions"]


def test_a_due_schedule_is_paid_before_one_not_yet_due(state: Path, tmp_path: Path):
    # Thu 12-10 500 (due) and Mon 12-14 300 (not yet due on 12-11); one 300 payment on Fri 12-11.
    pf = _pf(tmp_path, contributions=[{"scheduled_on": "2026-12-10", "amount": 500},
                                      {"scheduled_on": "2026-12-14", "amount": 300}],
             transactions=[{"date": "2026-12-11", "type": "contribution", "symbol": "SYN-ETF", "amount": 300}])
    rows = _contrib(state, pf, FIRST, LAST, "2026-12-11T18:00:00-05:00")["rows"]
    assert rows[0]["matched_amount"] == "300"


def test_a_payment_for_another_week_is_listed_in_its_own_week(state: Path, tmp_path: Path):
    # Friday 12-04 schedule paid on Monday 12-07: the payment shows in the week of 12-07.
    pf = _pf(tmp_path, contributions=[{"scheduled_on": "2026-12-04", "amount": 500}],
             transactions=[{"date": "2026-12-07", "type": "contribution", "symbol": "SYN-ETF", "amount": 500}])
    out = _contrib(state, pf, FIRST, LAST, AS_OF)
    assert out["rows"] == [] and out["unscheduled_contributions"] == []
    assert [(c["date"], c["applied_to"]) for c in out["applied_to_other_periods"]] == [("2026-12-07", "2026-12-04")]
    assert out["matching"] == "exact"


def test_approximate_matching_is_flagged(state: Path, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(wi, "MAX_MATCH_STATES", 1)
    pf = _pf(tmp_path, contributions=[{"scheduled_on": "2026-12-10", "amount": 500},
                                      {"scheduled_on": "2026-12-11", "amount": 500}],
             transactions=[{"date": "2026-12-10", "type": "contribution", "symbol": "SYN-ETF", "amount": 500},
                           {"date": "2026-12-11", "type": "contribution", "symbol": "SYN-ETF", "amount": 500}])
    out = _contrib(state, pf, FIRST, LAST, AS_OF)
    assert out["matching"] == "approximate" and "nearest-first" in out["note"]


def test_long_history_from_a_deep_stack(state: Path, tmp_path: Path):
    start = date(2010, 1, 4)
    contributions = [{"scheduled_on": (start + timedelta(weeks=k)).isoformat(), "amount": 500} for k in range(1200)]
    transactions = [{"date": (start + timedelta(weeks=k, days=1)).isoformat(), "type": "contribution",
                     "symbol": "SYN-ETF", "amount": 500} for k in range(1200)]
    pf = _pf(tmp_path, contributions=contributions, transactions=transactions,
             transactions_cover={"from": "2009-01-01", "to": "2033-12-31"})

    def nest(n: int):
        return _contrib(state, pf, "2026-12-07", "2026-12-11", "2033-01-01T10:00:00-05:00") if n == 0 else nest(n - 1)

    out = nest(700)
    assert out["matching"] == "exact" and [r["status"] for r in out["rows"]] == ["completed"]


def test_long_daily_history_stays_exact(state: Path, tmp_path: Path):
    start = date(2025, 1, 1)
    contributions = [{"scheduled_on": (start + timedelta(days=k)).isoformat(), "amount": 100} for k in range(400)]
    transactions = [{"date": c["scheduled_on"], "type": "contribution", "symbol": "SYN-ETF", "amount": 100}
                    for c in contributions]
    pf = _pf(tmp_path, contributions=contributions, transactions=transactions,
             transactions_cover={"from": "2024-12-01", "to": "2026-12-31"})
    out = _contrib(state, pf, "2025-06-02", "2025-06-06", AS_OF)
    assert out["matching"] == "exact" and {r["status"] for r in out["rows"]} == {"completed"}


def test_payment_for_another_week_names_the_schedule_symbol(state: Path, tmp_path: Path):
    pf = _pf(tmp_path, contributions=[{"scheduled_on": "2026-12-04", "amount": 500, "symbol": "SYN-ETF"}],
             transactions=[{"date": "2026-12-07", "type": "contribution", "symbol": "SYN-ETF", "amount": 500}])
    data = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of=AS_OF, portfolio_file=pf)
    assert data["investment"]["contributions"]["applied_to_other_periods"][0]["applied_to_symbol"] == "SYN-ETF"
    assert "counted for the contribution scheduled 2026-12-04 (SYN-ETF)" in wi.render_markdown(data)
