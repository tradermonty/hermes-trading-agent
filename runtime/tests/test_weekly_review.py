"""Weekly Trade Review (`hermes-trading review weekly --mode trade`, issue #31).

Period under review: Mon 2026-12-07 to Fri 2026-12-11 (New York). All data is
synthetic (FICT*/SYN-* tickers, store_fakes captures); nothing touches a network.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml
from store_fakes import ORDER_A, ORDER_B, fill, make_capture, order, ticket

from hermes_trading_runtime import review
from hermes_trading_runtime import review_broker as rb
from hermes_trading_runtime import weekly_review as wr
from hermes_trading_runtime.cli import main
from hermes_trading_runtime.ingest import ingest_capture
from hermes_trading_runtime.store import Store

FIRST, LAST = "2026-12-07", "2026-12-11"
AS_OF = "2026-12-12T10:00:00-05:00"


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


def _save(state: Path, **values) -> str:
    base = {"ticker": "SYN-A", "setup": "breakout", "decision_date": "2026-12-08", "decision": "enter",
            "evaluability": "assessable", "rationale": "Synthetic test rationale.",
            "outcome": {"status": "open"}}
    base.update(values)
    if base["decision"] != "enter":
        base.setdefault("skip_reason", "Synthetic skip reason.")
    return review.save_record(state, review.validate_record(base)).record_id


def _closed(state: Path, r: float, **values) -> str:
    return _save(state, outcome={"status": "closed", "result_r": r}, **values)


def _evidence(tmp_path: Path, rows: list[dict], name: str = "evidence.yaml") -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump({"records": rows}))
    return path


def _ingest(state: Path, tmp_path: Path, capture_id: str, *, orders: list, activities: list,
            received_at: str = "2026-12-12T14:00:00Z") -> None:
    root = tmp_path / "caps"
    root.mkdir(exist_ok=True)
    with Store(state) as s:
        ingest_capture(s, make_capture(root, capture_id, orders=orders, activities=activities,
                                       received_at=received_at))


def _round_trip(state: Path, tmp_path: Path) -> None:
    """FICTA: two partial buys on Thu 12-03 (prior week), one sell on Tue 12-08."""
    sell = {**order(ORDER_B, filled="10", status="filled", qty="10"), "side": "sell"}
    _ingest(state, tmp_path, "cap-1",
            orders=[order(ORDER_A, filled="10", status="filled"), sell],
            activities=[
                fill("f-1", qty="4", cum="4", leaves="6", price="12.0", when="2026-12-03T15:00:01Z"),
                fill("f-2", qty="6", cum="10", leaves="0", price="13.0", kind="fill", when="2026-12-03T15:05:00Z"),
                {**fill("f-3", order_id=ORDER_B, qty="10", cum="10", leaves="0", price="15.0", kind="fill",
                        when="2026-12-08T15:00:01Z"), "side": "sell"},
            ])


def _scenario(state: Path, tmp_path: Path) -> dict[str, str]:
    """+2R (entered the prior week, closed in the period), -1R, 0R, and a later close."""
    _round_trip(state, tmp_path)
    ids = {
        "prior_week": _closed(state, 2.0, ticker="FICTA", decision_date="2026-12-03"),
        "loss": _closed(state, -1.0, ticker="SYN-B", decision_date="2026-12-08"),
        "zero": _closed(state, 0.0, ticker="SYN-C", decision_date="2026-12-09"),
        "next_week": _closed(state, 3.0, ticker="SYN-D", decision_date="2026-12-10"),
        "open": _save(state, ticker="SYN-E", decision_date="2026-12-10"),
        "pass": _save(state, ticker="SYN-F", decision="pass", decision_date="2026-12-10",
                      outcome={"status": "not_taken"}),
    }
    rb.link_record(state, ids["prior_week"], "order", ORDER_A, linked_by="Pat")
    rb.link_record(state, ids["prior_week"], "order", ORDER_B, linked_by="Pat")
    rb.link_record(state, ids["prior_week"], "fill", "f-1", linked_by="Pat")  # reached twice: counted once
    ids["evidence"] = str(_evidence(tmp_path, [
        {"record_id": ids["loss"], "closed_on": "2026-12-09", "plan": "followed"},
        {"record_id": ids["zero"], "closed_on": "2026-12-10"},
        {"record_id": ids["next_week"], "closed_on": "2026-12-14"},
        {"record_id": ids["prior_week"], "plan": "exception", "planned_entry": 12.5},
    ]))
    return ids


def _review(state: Path, ids: dict | None = None, **kw) -> dict:
    evidence = Path(ids["evidence"]) if ids and "evidence" in ids else None
    return wr.weekly_trade_review(state, FIRST, LAST, as_of=AS_OF, evidence_file=evidence, **kw)


# --- outcomes ----------------------------------------------------------------


def test_win_rate_and_mean_r_from_trades_closed_in_the_period(state: Path, tmp_path: Path):
    ids = _scenario(state, tmp_path)
    data = _review(state, ids)
    closed = {c["record_id"]: c for c in data["outcomes"]["closed_in_period"]}
    assert set(closed) == {ids["prior_week"], ids["loss"], ids["zero"]}
    assert closed[ids["prior_week"]]["close_date"] == "2026-12-08"
    assert closed[ids["prior_week"]]["close_date_source"] == "broker_fills"
    stats = data["outcomes"]["r_stats"]
    assert stats["sample_size"] == 3
    assert stats["win_rate"]["fraction"] == "1/3"          # zero R stays in the denominator
    assert stats["mean_r"]["fraction"] == "1/3"
    assert stats["source"] == "decision record outcome.result_r"


def test_later_close_open_and_unknown_close_dates_are_kept_out(state: Path, tmp_path: Path):
    ids = _scenario(state, tmp_path)
    no_date = _closed(state, 1.0, ticker="SYN-G", decision_date="2026-12-09")
    data = _review(state, ids)
    assert ids["next_week"] not in {c["record_id"] for c in data["outcomes"]["closed_in_period"]}
    after = {c["record_id"]: c for c in data["outcomes"]["closed_after_period"]}
    assert after[ids["next_week"]]["close_date"] == "2026-12-14"
    assert [c["record_id"] for c in data["outcomes"]["close_date_unknown"]] == [no_date]
    assert ids["open"] in data["outcomes"]["open_or_unknown"]
    assert data["outcomes"]["r_stats"]["sample_size"] == 3


def test_closed_trade_without_r_is_counted_apart(state: Path, tmp_path: Path):
    rid = _save(state, decision_date="2026-12-08", outcome={"status": "closed"})
    data = _review(state, {"evidence": str(_evidence(tmp_path, [{"record_id": rid, "closed_on": "2026-12-09"}]))})
    assert len(data["outcomes"]["closed_in_period"]) == 1
    assert data["outcomes"]["r_stats"]["status"] == "unavailable"
    assert any(q["id"] == "missing-r" for q in data["follow_up_questions"])


def test_close_date_conflict_between_broker_and_evidence_is_not_resolved(state: Path, tmp_path: Path):
    ids = _scenario(state, tmp_path)
    evidence = _evidence(tmp_path, [{"record_id": ids["prior_week"], "closed_on": "2026-12-10"}], "conflict.yaml")
    data = wr.weekly_trade_review(state, FIRST, LAST, as_of=AS_OF, evidence_file=evidence)
    unknown = {c["record_id"]: c for c in data["outcomes"]["close_date_unknown"]}
    assert unknown[ids["prior_week"]]["flags"] == ["close_date_conflict"]


# --- decisions and executions ------------------------------------------------


def test_decisions_by_decision_date_exclude_superseded_and_prior_week(state: Path, tmp_path: Path):
    ids = _scenario(state, tmp_path)
    old = _save(state, ticker="SYN-H", decision="wait", decision_date="2026-12-11", outcome={"status": "unknown"})
    fixed = _save(state, ticker="SYN-H", decision="pass", decision_date="2026-12-11", supersedes=old,
                  outcome={"status": "not_taken"})
    data = _review(state, ids)
    d = data["decisions"]
    assert d["counts"] == {"enter": 4, "wait": 0, "pass": 2}
    assert fixed in d["record_ids"]["pass"] and old not in d["record_ids"]["wait"]
    assert d["superseded_excluded"] == [old]
    assert ids["prior_week"] not in d["record_ids"]["enter"]


def test_fills_counted_once_by_fill_date_and_not_as_decisions(state: Path, tmp_path: Path):
    ids = _scenario(state, tmp_path)
    data = _review(state, ids)
    x = data["executions"]
    # The two buys were on 12-03; only the sell falls in the period.
    assert x["fills_linked"] == 1
    assert x["fills_by_day"] == {"2026-12-08": 1}
    assert [f["fill"].rsplit("/", 1)[1] for f in x["fills"]] == ["f-3"]
    assert data["activity"]["executions"] == "fills_found"


def test_partial_fills_in_the_period_are_counted_once_each(state: Path, tmp_path: Path):
    _ingest(state, tmp_path, "cap-p", orders=[order(ORDER_A, filled="10", status="filled")], activities=[
        fill("p-1", qty="4", cum="4", leaves="6", price="12.0", when="2026-12-08T15:00:01Z"),
        fill("p-2", qty="6", cum="10", leaves="0", price="13.0", kind="fill", when="2026-12-08T15:05:00Z")])
    rid = _save(state, ticker="FICTA")
    rb.link_record(state, rid, "order", ORDER_A, linked_by="Pat")
    rb.link_record(state, rid, "fill", "p-2", linked_by="Pat")
    x = _review(state)["executions"]
    assert x["fills_linked"] == 2
    assert x["fills_by_day"] == {"2026-12-08": 2}


def test_unmatched_fills_are_listed_apart(state: Path, tmp_path: Path):
    _ingest(state, tmp_path, "cap-u", orders=[order(ORDER_A, filled="4")], activities=[
        fill("u-1", when="2026-12-09T15:00:01Z")])
    data = _review(state)
    assert data["executions"]["fills_linked"] == 0
    assert len(data["executions"]["unmatched_fills"]) == 1
    assert any(q["id"] == "unmatched-fills" for q in data["follow_up_questions"])


# --- adherence and prices ----------------------------------------------------


def test_adherence_only_from_evidence_and_not_from_results(state: Path, tmp_path: Path):
    ids = _scenario(state, tmp_path)
    data = _review(state, ids)
    rows = {r["record_id"]: r for r in data["adherence"]["rows"]}
    # A profitable exception and a losing trade that followed the plan keep their labels.
    assert (rows[ids["prior_week"]]["plan"], rows[ids["prior_week"]]["result"]) == ("exception", "gain")
    assert (rows[ids["loss"]]["plan"], rows[ids["loss"]]["result"]) == ("followed", "loss")
    assert rows[ids["zero"]]["plan"] == "unassessed"
    assert data["adherence"]["matrix"]["exception"] == {"gain": 1}
    assert data["adherence"]["matrix"]["followed"] == {"loss": 1}
    q = {q["id"]: q for q in data["follow_up_questions"]}
    assert set(q["process-vs-result"]["evidence_ids"]) == {ids["prior_week"], ids["loss"]}


def test_entry_price_compared_only_when_plan_and_fills_exist(state: Path, tmp_path: Path):
    ids = _scenario(state, tmp_path)
    data = _review(state, ids)
    rows = {r["record_id"]: r for r in data["execution_prices"]["rows"]}
    # prior-week entry is not in the decision period but closed in it: compared.
    assert rows[ids["prior_week"]]["planned_entry"] == "12.5"
    assert rows[ids["prior_week"]]["actual_entry_vwap"] == "12.6"     # (4*12 + 6*13) / 10
    assert rows[ids["prior_week"]]["difference"] == "0.1"
    assert rows[ids["prior_week"]]["difference_bps"] == "80"
    assert rows[ids["loss"]]["status"] == "not_compared"


def test_planned_entry_from_a_linked_ticket(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    rid = _closed(state, 1.0, ticker="FICTA", decision_date="2026-12-03")
    with Store(state) as s:
        s.add_ticket(ticket("APPROVED"))
    rb.link_record(state, rid, "order", ORDER_A, linked_by="Pat")
    rb.link_record(state, rid, "order", ORDER_B, linked_by="Pat")
    rb.link_record(state, rid, "ticket", "TKT-20261206-abc123", linked_by="Pat")
    rows = {r["record_id"]: r for r in _review(state)["execution_prices"]["rows"]}
    assert rows[rid]["planned_entry"] == "12.5" and rows[rid]["planned_source"] == "linked_ticket"


# --- activity states -----------------------------------------------------------


def test_no_journal_and_no_broker_are_distinct_from_zero_activity(state: Path, tmp_path: Path):
    empty = _review(state)
    assert empty["activity"] == {"journal": "no_journal_records", "executions": "broker_not_connected"}
    assert empty["outcomes"]["r_stats"]["status"] == "unavailable"

    _ingest(state, tmp_path, "cap-z", orders=[], activities=[])
    zero = _review(state)
    assert zero["activity"]["executions"] == "confirmed_zero_fills"

    stale = wr.weekly_trade_review(state, FIRST, LAST, as_of="2026-12-12T08:00:00-05:00")
    assert stale["activity"]["executions"] == "broker_not_connected"   # the only capture is after as-of


def test_stale_capture_does_not_claim_zero(state: Path, tmp_path: Path):
    _ingest(state, tmp_path, "cap-s", orders=[], activities=[], received_at="2026-12-09T21:00:00Z")
    data = _review(state)
    assert data["activity"]["executions"] == "no_fills_seen_but_data_stale"
    assert any(q["id"] == "broker-coverage" for q in data["follow_up_questions"])


def test_pass_only_week_still_explains_and_asks(state: Path):
    p = _save(state, decision="pass", outcome={"status": "not_taken"})
    w = _save(state, decision="wait", decision_date="2026-12-09", outcome={"status": "unknown"})
    data = _review(state)
    assert data["decisions"]["counts"] == {"enter": 0, "wait": 1, "pass": 1}
    q = {q["id"]: q for q in data["follow_up_questions"]}
    assert set(q["pass-only-week"]["evidence_ids"]) == {p, w}
    assert "Questions for next week" in wr.render_markdown(data)


# --- scope, contract, determinism ------------------------------------------------


def test_explicit_record_scope_and_unclassified_count(state: Path, tmp_path: Path):
    ids = _scenario(state, tmp_path)
    everything = _review(state, ids)
    assert everything["scope"]["kind"] == "all_records"
    assert everything["scope"]["unclassified_records"] == 6
    assert everything["scope"]["goal_ids"] == []
    only = _review(state, ids, record_ids=[ids["loss"]])
    assert only["scope"]["record_ids"] == [ids["loss"]]
    assert only["decisions"]["counts"] == {"enter": 1, "wait": 0, "pass": 0}
    assert only["executions"]["unmatched_fills"] == []
    with pytest.raises(review.ReviewError, match="not found"):
        _review(state, ids, record_ids=["rec-20261201T000000000000Z-deadbeef"])


def test_same_inputs_and_as_of_give_identical_output(state: Path, tmp_path: Path):
    ids = _scenario(state, tmp_path)
    a, b = _review(state, ids), _review(state, ids)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    assert wr.render_markdown(a) == wr.render_markdown(b)


def test_contract_fields(state: Path, tmp_path: Path):
    data = _review(state, _scenario(state, tmp_path))
    assert data["format"] == wr.WEEKLY_FORMAT and data["mode"] == "trade"
    assert data["period"] == {"from": FIRST, "to": LAST, "timezone": "America/New_York", "inclusive": True}
    assert data["as_of"] == "2026-12-12T10:00:00-05:00"
    for key in ("provenance", "freshness", "scope", "follow_up_questions", "human_decision_gate"):
        assert key in data
    assert data["provenance"]["evidence"]["entries"] == 4
    md = wr.render_markdown(data)
    assert "Win rate 1/3 and mean R 1/3" in md
    assert "Human decision gate" in md


@pytest.mark.parametrize(("rows", "message"), [
    ([{"record_id": "rec-20261201T000000000000Z-deadbeef", "plan": "kinda"}], "plan must be one of"),
    ([{"record_id": "not-an-id"}], "record_id must be"),
    ([{"record_id": "rec-20261201T000000000000Z-deadbeef", "account": "x"}], "unknown field"),
    ([{"record_id": "rec-20261201T000000000000Z-deadbeef", "planned_entry": -1}], "positive"),
    ([{"record_id": "rec-20261201T000000000000Z-deadbeef", "closed_on": "2026-02-30"}], "YYYY-MM-DD"),
])
def test_bad_evidence_is_refused(state: Path, tmp_path: Path, rows, message):
    with pytest.raises(review.ReviewError, match=message):
        wr.weekly_trade_review(state, FIRST, LAST, as_of=AS_OF, evidence_file=_evidence(tmp_path, rows))


def test_period_must_be_ordered(state: Path):
    with pytest.raises(review.ReviewError, match="after"):
        wr.weekly_trade_review(state, LAST, FIRST, as_of=AS_OF)


# --- CLI ---------------------------------------------------------------------------


@pytest.fixture
def cli_env(monkeypatch, home: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(("HERMES_", "ALPACA_", "APCA_", "CLAUDE_TRADING")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    state_dir = home / "st"
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(state_dir))
    return state_dir


def test_cli_markdown_and_json(cli_env: Path, capsys, tmp_path: Path):
    ids = _scenario(cli_env, tmp_path)
    argv = ["review", "weekly", "--mode", "trade", "--from", FIRST, "--to", LAST, "--as-of", AS_OF,
            "--evidence", ids["evidence"]]
    assert main(argv) == 0
    assert "# Weekly Trade Review: 2026-12-07 to 2026-12-11" in capsys.readouterr().out
    assert main([*argv, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["outcomes"]["r_stats"]["win_rate"]["fraction"] == "1/3"


def test_cli_writes_no_record(cli_env: Path, capsys, tmp_path: Path):
    _scenario(cli_env, tmp_path)
    before = sorted(p.name for p in (cli_env / "reviews" / "records").iterdir())
    assert main(["review", "weekly", "--from", FIRST, "--to", LAST, "--as-of", AS_OF]) == 0
    assert sorted(p.name for p in (cli_env / "reviews" / "records").iterdir()) == before


# --- review fixes --------------------------------------------------------------


def _tree(root: Path) -> dict[str, str]:
    import hashlib
    return {str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir")
            for p in sorted(root.rglob("*"))}


def test_review_writes_nothing_to_an_empty_state(state: Path):
    _review(state)
    assert _tree(state) == {}


def test_review_writes_nothing_to_an_existing_state(state: Path, tmp_path: Path):
    ids = _scenario(state, tmp_path)
    before = _tree(state)
    _review(state, ids)
    assert _tree(state) == before


def test_contested_fill_outside_the_period_is_not_counted(state: Path, tmp_path: Path):
    _ingest(state, tmp_path, "cap-c", orders=[order(ORDER_A, filled="4")], activities=[
        fill("c-1", when="2026-11-02T15:00:01Z")])
    a = _save(state, ticker="FICTA", decision_date="2026-11-02")
    b = _save(state, ticker="FICTA", decision_date="2026-11-02", setup="other")
    rb.link_record(state, a, "fill", "c-1", linked_by="Pat")
    rb.link_record(state, b, "fill", "c-1", linked_by="Pat")
    data = _review(state)
    assert data["executions"]["contested_fills"] == []
    assert data["activity"]["executions"] == "confirmed_zero_fills"


def test_contested_fill_in_the_period_is_listed(state: Path, tmp_path: Path):
    _ingest(state, tmp_path, "cap-c", orders=[order(ORDER_A, filled="4")], activities=[
        fill("c-1", when="2026-12-08T15:00:01Z")])
    a = _save(state, ticker="FICTA")
    b = _save(state, ticker="FICTA", setup="other")
    rb.link_record(state, a, "fill", "c-1", linked_by="Pat")
    rb.link_record(state, b, "fill", "c-1", linked_by="Pat")
    data = _review(state)
    assert len(data["executions"]["contested_fills"]) == 1
    assert data["executions"]["fills_linked"] == 0


def test_short_entry_is_compared_with_the_opening_sell(state: Path, tmp_path: Path):
    short = {**order(ORDER_A, filled="10", status="filled", qty="10"), "side": "sell_short"}
    cover = order(ORDER_B, filled="10", status="filled", qty="10")
    _ingest(state, tmp_path, "cap-s", orders=[short, cover], activities=[
        {**fill("s-1", qty="10", cum="10", leaves="0", price="20.0", kind="fill", when="2026-12-08T15:00:01Z"),
         "side": "sell_short"},
        fill("s-2", order_id=ORDER_B, qty="10", cum="10", leaves="0", price="18.0", kind="fill",
             when="2026-12-09T15:00:01Z")])
    rid = _closed(state, 1.0, ticker="FICTA")
    rb.link_record(state, rid, "order", ORDER_A, linked_by="Pat")
    rb.link_record(state, rid, "order", ORDER_B, linked_by="Pat")
    ev = _evidence(tmp_path, [{"record_id": rid, "planned_entry": 20}])
    data = wr.weekly_trade_review(state, FIRST, LAST, as_of=AS_OF, evidence_file=ev)
    row = data["execution_prices"]["rows"][0]
    assert (row["side"], row["actual_entry_vwap"], row["difference"]) == ("sell", "20", "0")


def test_partially_linked_order_is_not_compared(state: Path, tmp_path: Path):
    _ingest(state, tmp_path, "cap-p", orders=[order(ORDER_A, filled="10", status="filled")], activities=[
        fill("p-1", qty="4", cum="4", leaves="6", price="12.0", when="2026-12-08T15:00:01Z"),
        fill("p-2", qty="6", cum="10", leaves="0", price="14.0", kind="fill", when="2026-12-08T15:05:00Z")])
    rid = _save(state, ticker="FICTA")
    rb.link_record(state, rid, "fill", "p-1", linked_by="Pat")
    ev = _evidence(tmp_path, [{"record_id": rid, "planned_entry": 12}])
    data = wr.weekly_trade_review(state, FIRST, LAST, as_of=AS_OF, evidence_file=ev)
    row = data["execution_prices"]["rows"][0]
    assert row["status"] == "not_compared"
    assert "some fills of the linked orders are not linked" in row["missing"]


def test_inputs_after_as_of_are_listed_and_fills_still_counted(state: Path, tmp_path: Path):
    _ingest(state, tmp_path, "cap-u", orders=[order(ORDER_A, filled="4")], activities=[
        fill("u-1", when="2026-12-09T15:00:01Z")])
    early = "2026-12-12T08:00:00-05:00"
    data = wr.weekly_trade_review(state, FIRST, LAST, as_of=early)
    assert data["provenance"]["broker"]["status"] == "not_connected"
    assert data["activity"]["executions"] == "fills_found"       # not "broker_not_connected"
    assert data["freshness"]["inputs_after_as_of"]["captures"] == 1
    late = _save(state)
    data = wr.weekly_trade_review(state, FIRST, LAST, as_of="2020-01-01T00:00:00+00:00")
    assert late in data["freshness"]["inputs_after_as_of"]["records"]


def test_selected_records_never_claim_confirmed_zero(state: Path, tmp_path: Path):
    _ingest(state, tmp_path, "cap-u", orders=[order(ORDER_A, filled="4")], activities=[
        fill("u-1", when="2026-12-09T15:00:01Z")])
    rid = _save(state)
    data = _review(state, record_ids=[rid])
    assert data["activity"]["executions"] == "no_fills_for_selected_records"


def test_evidence_for_a_superseded_record_is_reported(state: Path, tmp_path: Path):
    old = _closed(state, 1.0)
    new = _closed(state, 1.5, supersedes=old)
    ev = _evidence(tmp_path, [{"record_id": old, "plan": "followed", "closed_on": "2026-12-09"}])
    data = wr.weekly_trade_review(state, FIRST, LAST, as_of=AS_OF, evidence_file=ev)
    assert data["evidence_superseded"] == [{"record_id": old, "current": new}]
    assert any(q["id"] == "evidence-superseded" for q in data["follow_up_questions"])


def test_only_invalid_records_is_not_called_an_empty_journal(state: Path):
    rid = _save(state)
    path = state / "reviews" / "records" / f"{rid}.json"
    path.write_text(path.read_text().replace("SYN-A", "SYN-Z"))
    data = _review(state)
    assert data["activity"]["journal"] == "journal_records_failed_integrity"
    assert not any(q["id"] == "start-journal" for q in data["follow_up_questions"])


def test_broker_flags_are_shown_as_data_issues(state: Path, tmp_path: Path):
    _ingest(state, tmp_path, "cap-o", orders=[order(ORDER_A, filled="4")], activities=[
        fill("o-1", when="2026-12-08T15:00:01Z")])
    rid = _closed(state, 1.0, ticker="FICTA")
    rb.link_record(state, rid, "fill", "o-1", linked_by="Pat")
    data = _review(state)
    issue = next(i for i in data["data_issues"] if i["record_id"] == rid)
    assert "outcome_closed_but_position_open" in issue["flags"] or "fills_incomplete" in issue["flags"]
    assert "## Data issues" in wr.render_markdown(data)
