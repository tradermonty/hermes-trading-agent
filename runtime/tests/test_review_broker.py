"""HERMES-06b: decision records joined to captured broker fills.

Covers: linking a record to an order, fill or ticket; counting each fill
once; keeping passes, waits, unassessable and expired records in the
denominators; never rewriting what was known at decision time; hand-off
files for the CTS coach, decision replay and rule experiment; and the
local share export that leaves out account ids, credentials, personal
paths and account-size amounts.

All broker data is synthetic (store_fakes); nothing touches a network.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml
from store_fakes import ACCOUNT_ID, ORDER_A, ORDER_B, fill, make_capture, order, ticket

from hermes_trading_runtime import review
from hermes_trading_runtime import review_broker as rb
from hermes_trading_runtime.cli import main
from hermes_trading_runtime.ingest import ingest_capture
from hermes_trading_runtime.store import Store, StoreError

FIXTURES = Path(__file__).parent / "fixtures" / "manual_review"
SCOPE = f"alpaca/paper/{ACCOUNT_ID}"
SECRET_VALUE = "test-only-secret-value-0123456789abcdef"
CAPTURE_DAY = datetime(2026, 12, 1, 21, 0, tzinfo=timezone.utc)  # 16:00 New York on the decision date


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


@pytest.fixture
def cli_env(monkeypatch, home: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(("HERMES_", "ALPACA_", "APCA_", "CLAUDE_TRADING")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    state_dir = home / "st"
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(state_dir))
    return state_dir


def _record(state: Path, **overrides) -> str:
    base = yaml.safe_load((FIXTURES / "pass_record.yaml").read_text())
    base.update(overrides)
    return review.save_record(state, review.validate_record(base)).record_id


def _enter(state: Path, **overrides) -> str:
    values = dict(ticker="FICTA", setup="breakout", decision="enter", skip_reason=None,
                  decision_date="2026-12-01", outcome={"status": "open"})
    values.update(overrides)
    return _record(state, **values)


def _sell_order(oid: str = ORDER_B, filled: str = "10", status: str = "filled") -> dict:
    return {**order(oid, filled=filled, status=status, qty="10"), "side": "sell"}


def _sell_fill(fid: str, qty: str = "10", price: str = "15.0", when: str = "2026-12-03T15:00:01Z") -> dict:
    return {**fill(fid, order_id=ORDER_B, qty=qty, cum=qty, leaves="0", price=price, kind="fill", when=when),
            "side": "sell"}


ENTRY = [fill("f-1", qty="4", cum="4", leaves="6", price="12.0"),
         fill("f-2", qty="6", cum="10", leaves="0", price="13.0", kind="fill", when="2026-12-01T15:05:00Z")]


def _ingest(state: Path, tmp_path: Path, capture_id: str, *, orders: list, activities: list,
            received_at: str = "2026-12-06T16:00:01Z") -> None:
    root = tmp_path / "caps"
    root.mkdir(exist_ok=True)
    with Store(state) as s:
        ingest_capture(s, make_capture(root, capture_id, orders=orders, activities=activities,
                                       received_at=received_at))


def _round_trip(state: Path, tmp_path: Path) -> None:
    """Buy 10 FICTA in two fills (order A), sell 10 (order B)."""
    _ingest(state, tmp_path, "cap-1",
            orders=[order(ORDER_A, filled="10", status="filled"), _sell_order()],
            activities=[*ENTRY, _sell_fill("f-3")])


def _link(state: Path, record_id: str, kind: str, ident: str) -> dict:
    return rb.link_record(state, record_id, kind, ident, linked_by="Pat")


# --- linking -------------------------------------------------------------------


def test_a_record_links_to_orders_fills_and_tickets_in_the_store(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    rid = _enter(state)
    made = _link(state, rid, "order", ORDER_A)
    assert made["created"] is True
    assert _link(state, rid, "order", ORDER_A)["created"] is False  # the same link twice is one link
    with Store(state) as s:
        kinds = {link["kind"] for link in s.links_of("record", rid)}
    assert kinds == {"order"}


def test_linking_needs_an_existing_record_and_a_person(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    with pytest.raises((review.ReviewError, StoreError)):
        rb.link_record(state, "rec-20261201T000000000000Z-deadbeef", "order", ORDER_A, linked_by="Pat")
    rid = _enter(state)
    with pytest.raises((review.ReviewError, StoreError), match="linked_by"):
        rb.link_record(state, rid, "order", ORDER_A, linked_by=" ")
    with pytest.raises((review.ReviewError, StoreError)):
        rb.link_record(state, rid, "strategy", "s1", linked_by="Pat")
    with pytest.raises(StoreError, match="no order"):
        rb.link_record(state, rid, "order", "not-an-order", linked_by="Pat")


def test_a_superseded_record_cannot_take_new_links(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    old = _enter(state)
    _enter(state, supersedes=old)
    with pytest.raises(review.ReviewError, match="superseded"):
        _link(state, old, "order", ORDER_A)


# --- no double counting ------------------------------------------------------


def test_a_fill_reached_by_several_paths_counts_once(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    with Store(state) as s:
        s.add_ticket(ticket("APPROVED"))
        s.link(("ticket", "TKT-20261206-abc123"), ("order", ORDER_A), created_by="Pat")
    rid = _enter(state)
    _link(state, rid, "order", ORDER_A)
    _link(state, rid, "fill", "f-1")
    _link(state, rid, "ticket", "TKT-20261206-abc123")
    _link(state, rid, "order", ORDER_B)

    summary = rb.broker_summary(state)
    entry = summary["records"][0]
    keys = [f["fill"] for f in entry["broker"]["fills"]]
    assert sorted(keys) == sorted(f"{SCOPE}/{fid}" for fid in ("f-1", "f-2", "f-3"))
    assert summary["counts"]["fills_counted"] == 3
    assert entry["broker"]["buy_qty"] == "10" and entry["broker"]["sell_qty"] == "10"
    assert entry["broker"]["position"] == "flat"
    assert sorted(entry["linked_via"][f"{SCOPE}/f-1"]) == sorted(["fill", "order", "ticket"])


def test_a_fill_two_records_claim_is_contested_and_counted_for_neither(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    first = _enter(state)
    second = _enter(state, setup="pullback")
    _link(state, first, "order", ORDER_A)
    _link(state, second, "fill", "f-2")

    summary = rb.broker_summary(state)
    by_id = {r["record_id"]: r for r in summary["records"]}
    assert summary["contested"] == {f"{SCOPE}/f-2": sorted([first, second])}
    assert summary["counts"]["contested_fills"] == 1
    assert summary["counts"]["fills_counted"] == 1  # f-1; contested f-2 counts for neither
    assert summary["counts"]["entered_with_fills"] == 1
    assert [f["fill"] for f in by_id[first]["broker"]["fills"]] == [f"{SCOPE}/f-1"]
    assert by_id[second]["broker"]["fills"] == []
    assert by_id[first]["broker_check"] != "consistent"
    assert "contested_fills" in by_id[second]["flags"]


def test_a_correction_inherits_the_links_without_counting_twice(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    old = _enter(state)
    _link(state, old, "order", ORDER_A)
    new = _enter(state, supersedes=old, rationale="corrected rationale")

    summary = rb.broker_summary(state)
    assert [r["record_id"] for r in summary["records"]] == [new]
    assert summary["counts"]["fills_counted"] == 2
    assert summary["contested"] == {}
    entry = summary["records"][0]
    # What was written at decision time stays the original's; the correction is flagged.
    assert entry["at_decision"]["record_id"] == old
    assert entry["at_decision"]["rationale"] != "corrected rationale"
    assert entry["corrections"] == [new]
    assert "decision_fields_corrected" in entry["flags"]


def test_counts_are_recomputed_on_every_call(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    rid = _enter(state)
    before = rb.broker_summary(state)
    assert before["counts"]["entered_without_fills"] == 1
    _link(state, rid, "order", ORDER_A)
    after = rb.broker_summary(state)
    assert after["counts"]["entered_without_fills"] == 0
    assert after["counts"]["entered_with_fills"] == 1
    again = rb.broker_summary(state)
    assert again["counts"] == after["counts"]


# --- denominators ------------------------------------------------------------------


def test_passes_waits_unassessable_and_expired_stay_in_the_denominator(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    entered = _enter(state, decision_date="2026-12-01")
    _record(state, decision_date="2026-12-01")  # pass, assessable
    _record(state, decision_date="2026-12-01", decision="wait", outcome={"status": "not_taken"})
    _record(state, decision_date="2026-12-01", evaluability="not_assessable")
    _record(state, decision_date="2026-12-01", evaluability="data_issue")
    _record(state, decision_date="2026-12-01", evaluability="expired", decision="wait",
            outcome={"status": "unknown"})
    _link(state, entered, "order", ORDER_A)

    counts = rb.broker_summary(state)["counts"]
    assert counts["candidates"] == 6
    assert counts["entered"] == 1 and counts["waited"] == 2 and counts["passed"] == 3
    assert counts["assessable"] == 3
    assert counts["not_assessable"] == 1 and counts["data_issue"] == 1 and counts["expired"] == 1
    assert counts["records_with_fills"] == 1
    # The broker view adds to the manual denominators; it never shrinks them.
    assert counts["candidates"] == review.summarize(state)["counts"]["candidates"]


def test_broker_trades_without_a_record_are_reported_outside_the_denominator(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    summary = rb.broker_summary(state, start="2026-12-01", end="2026-12-05")
    assert summary["counts"]["candidates"] == 0
    assert summary["counts"]["unlinked_fills_in_window"] == 3
    assert {f["fill"] for f in summary["unlinked_fills"]} == {f"{SCOPE}/f-{n}" for n in (1, 2, 3)}
    outside = rb.broker_summary(state, start="2026-12-04", end="2026-12-05")
    assert outside["counts"]["unlinked_fills_in_window"] == 0


def test_decision_and_broker_disagreements_are_flagged(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    passed = _record(state, decision_date="2026-12-01")
    entered_closed = _enter(state, decision_date="2026-12-01", outcome={"status": "closed", "result_r": 1.0})
    _link(state, passed, "order", ORDER_B)
    _link(state, entered_closed, "order", ORDER_A)  # only the buy side: still open at the broker

    summary = rb.broker_summary(state)
    by_id = {r["record_id"]: r for r in summary["records"]}
    assert "fills_without_entry_decision" in by_id[passed]["flags"]
    assert "outcome_closed_but_position_open" in by_id[entered_closed]["flags"]
    assert summary["counts"]["not_entered_with_fills"] == 1
    assert all(r["broker_check"] != "consistent" for r in by_id.values())


def test_a_fill_gap_is_never_reported_as_consistent(state: Path, tmp_path: Path):
    # The order says 10 filled; the store holds only 4 of them.
    _ingest(state, tmp_path, "cap-1", orders=[order(ORDER_A, filled="10", status="filled")],
            activities=[ENTRY[0]])
    rid = _enter(state)
    _link(state, rid, "order", ORDER_A)
    entry = rb.broker_summary(state)["records"][0]
    assert entry["broker"]["complete"] is False
    assert "fills_incomplete" in entry["flags"]
    assert entry["broker_check"] == "incomplete"


def test_fills_of_another_symbol_are_flagged_and_never_consistent(state: Path, tmp_path: Path):
    _ingest(state, tmp_path, "cap-1",
            orders=[order(ORDER_A, filled="10", status="filled", symbol="OTHR"), _sell_order()],
            activities=[fill("f-1", qty="10", cum="10", leaves="0", kind="fill", symbol="OTHR"), _sell_fill("f-3")])
    rid = _enter(state, outcome={"status": "closed", "result_r": 1.0})
    _link(state, rid, "order", ORDER_A)
    _link(state, rid, "order", ORDER_B)
    entry = rb.broker_summary(state)["records"][0]
    assert "symbol_mismatch" in entry["flags"]
    assert entry["broker_check"] == "inconsistent"
    coach = json.loads((Path(rb.export_handoffs(state, tmp_path / "out")["folder"]) / "coach" / f"{rid}.json")
                       .read_text())
    assert "actual" not in coach


def test_a_linked_order_with_no_fills_in_the_store_is_incomplete(state: Path, tmp_path: Path):
    _ingest(state, tmp_path, "cap-1", orders=[order(ORDER_A, filled="10", status="filled")], activities=[])
    rid = _enter(state)
    _link(state, rid, "order", ORDER_A)
    entry = rb.broker_summary(state)["records"][0]
    assert entry["broker"]["complete"] is False
    assert entry["broker_check"] == "incomplete"


def test_a_complete_round_trip_is_consistent(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    rid = _enter(state, outcome={"status": "closed", "result_r": 2.0})
    _link(state, rid, "order", ORDER_A)
    _link(state, rid, "order", ORDER_B)
    entry = rb.broker_summary(state)["records"][0]
    assert entry["flags"] == []
    assert entry["broker_check"] == "consistent"
    assert entry["broker"]["buy_vwap"] == "12.6" and entry["broker"]["sell_vwap"] == "15"


# --- decision-time evidence ---------------------------------------------------------


def test_later_broker_data_never_rewrites_the_decision_record(state: Path, tmp_path: Path):
    _ingest(state, tmp_path, "cap-1", orders=[order(ORDER_A, filled="4", status="partially_filled")],
            activities=[ENTRY[0]])
    rid = _enter(state, decision_date="2026-12-02", evidence_as_of="2026-12-02T09:40:00-05:00")
    path = state / "reviews" / "records" / f"{rid}.json"
    before = path.read_bytes()
    _link(state, rid, "order", ORDER_A)
    first = rb.broker_summary(state)["records"][0]
    # A later capture sees the order fill completely.
    _ingest(state, tmp_path, "cap-2", orders=[order(ORDER_A, filled="10", status="filled")],
            activities=ENTRY, received_at="2026-12-07T16:00:01Z")
    later = rb.broker_summary(state)["records"][0]

    assert path.read_bytes() == before
    assert later["at_decision"] == first["at_decision"]
    assert later["at_decision"]["evidence_as_of"] == "2026-12-02T09:40:00-05:00"
    assert later["at_decision"]["record_sha256"] == review.sha256_file(path)
    assert later["broker"]["buy_qty"] == "10" and first["broker"]["buy_qty"] == "4"
    # The fills predate the recorded decision date: shown, not corrected.
    assert "fill_before_decision_date" in later["flags"]


def test_summary_and_exports_never_change_records_rules_or_the_store(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    rid = _enter(state, outcome={"status": "closed", "result_r": 1.5}, next_hypothesis="test-only next step")
    _link(state, rid, "order", ORDER_A)
    review.propose_rule(state, text="test-only rule", proposed_by="llm", source_review=None)
    watched = [state / "reviews" / "rules.jsonl", state / "runs" / "store.sqlite3",
               *sorted((state / "reviews" / "records").glob("*.json"))]
    before = {p: p.read_bytes() for p in watched}
    rb.broker_summary(state)
    rb.export_handoffs(state, tmp_path / "handoffs")
    rb.export_share_candidates(state, tmp_path / "share.json", env={})
    assert {p: p.read_bytes() for p in watched} == before
    assert [r.status for r in review.load_rules(state).values()] == ["proposed"]


# --- hand-offs to CTS -----------------------------------------------------------------


def _reviewed_round_trip(state: Path, tmp_path: Path) -> str:
    _round_trip(state, tmp_path)
    rid = _enter(state, setup="vcp breakout", outcome={"status": "closed", "result_r": 2.0},
                 next_hypothesis="test-only: wait for the pivot volume")
    _link(state, rid, "order", ORDER_A)
    _link(state, rid, "order", ORDER_B)
    review.run_review(state, rid, root_cause="execution", lesson="test-only lesson",
                      applicable_when="test-only condition", start="2026-12-07", proposed_by="llm")
    return rid


def test_handoffs_build_coach_input_from_record_review_and_fills(state: Path, tmp_path: Path):
    rid = _reviewed_round_trip(state, tmp_path)
    manifest = rb.export_handoffs(state, tmp_path / "out")
    folder = Path(manifest["folder"])
    coach = json.loads((folder / "coach" / f"{rid}.json").read_text())
    assert coach["review_type"] == "single_trade"
    assert coach["ticker"] == "FICTA" and coach["outcome"] == "win"
    assert coach["actual"] == {"entry": 12.6, "exit": 15.0}
    assert coach["postmortem"]["root_cause"] == "execution"
    assert coach["planned"]["thesis"]
    assert manifest["delivery"] == "handoff_only"
    assert all(item["delivery"] == "handoff_only" for item in manifest["handoffs"])
    assert "account" not in json.dumps(coach).lower()


def test_handoffs_draft_replay_decisions_and_experiment_observations(state: Path, tmp_path: Path):
    rid = _reviewed_round_trip(state, tmp_path)
    _record(state, ticker="FICTB", setup="VCP base", decision_date="2026-12-01")
    rule_id = next(iter(review.load_rules(state)))
    review.set_rule_status(state, rule_id, "trial", decided_by="Pat", note=None)
    _record(state, ticker="FICTC", decision_date="2026-12-08")  # inside the trial window

    manifest = rb.export_handoffs(state, tmp_path / "out", now=CAPTURE_DAY)
    folder = Path(manifest["folder"])
    decisions = json.loads((folder / "replay" / "decisions-2026-12-01.json").read_text())
    assert {d["symbol"]: d["decision"] for d in decisions} == {"FICTA": "enter", "FICTB": "pass"}
    assert all("\n" not in d["reason"] and len(d["reason"]) <= 200 for d in decisions)
    draft = json.loads((folder / "experiments" / f"{rule_id}.observations.draft.json").read_text())
    assert [row["date"] for row in draft["observations"]] == ["2026-12-08"]
    # Hermes never decides whether the rule was followed.
    assert all(row["assessment"] is None for row in draft["observations"])
    assert rid not in json.dumps(draft)  # decided before the window


def test_replay_decisions_are_written_only_while_capture_accepts_them(state: Path, tmp_path: Path):
    _reviewed_round_trip(state, tmp_path)  # decided 2026-12-01, a Tuesday
    late = rb.export_handoffs(state, tmp_path / "out", now=datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc))
    assert not any(f["kind"] == "replay_decisions" for f in late["files"])
    assert any(item.get("decision_date") == "2026-12-01" for item in late["skipped"])
    on_time = rb.export_handoffs(state, tmp_path / "out", now=CAPTURE_DAY)
    assert any(f["kind"] == "replay_decisions" for f in on_time["files"])


def test_a_trial_rule_without_a_review_is_listed_as_skipped(state: Path, tmp_path: Path):
    _reviewed_round_trip(state, tmp_path)
    rule_id = review.propose_rule(state, text="test-only rule from the coach", proposed_by="human",
                                  source_review=None)
    review.set_rule_status(state, rule_id, "trial", decided_by="Pat", note=None)
    manifest = rb.export_handoffs(state, tmp_path / "out")
    assert any(item.get("rule_id") == rule_id for item in manifest["skipped"])


def test_a_review_of_the_corrected_record_reaches_the_coach(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    old = _enter(state, next_hypothesis="test-only next step")
    review.run_review(state, old, root_cause="thesis", lesson="test-only lesson", applicable_when="test-only",
                      start="2026-12-07", proposed_by="human")
    new = _enter(state, supersedes=old, outcome={"status": "closed", "result_r": -1.0})
    manifest = rb.export_handoffs(state, tmp_path / "out")
    coach = json.loads((Path(manifest["folder"]) / "coach" / f"{new}.json").read_text())
    assert coach["postmortem"]["root_cause"] == "thesis_quality"
    assert coach["outcome"] == "loss"


def test_a_short_trade_reaches_the_coach_entered_at_the_sell(state: Path, tmp_path: Path):
    entry = {**order(ORDER_A, filled="10", status="filled"), "side": "sell"}
    cover = {**order(ORDER_B, filled="10", status="filled"), "side": "buy"}
    _ingest(state, tmp_path, "cap-1", orders=[entry, cover], activities=[
        {**fill("s-1", qty="10", cum="10", leaves="0", price="20.0", kind="fill"), "side": "sell"},
        fill("b-1", order_id=ORDER_B, qty="10", cum="10", leaves="0", price="18.0", kind="fill",
             when="2026-12-02T15:00:00Z"),
    ])
    rid = _enter(state, outcome={"status": "closed", "result_r": 1.0})
    _link(state, rid, "order", ORDER_A)
    _link(state, rid, "order", ORDER_B)
    manifest = rb.export_handoffs(state, tmp_path / "out")
    coach = json.loads((Path(manifest["folder"]) / "coach" / f"{rid}.json").read_text())
    assert coach["actual"] == {"entry": 20.0, "exit": 18.0}


def test_handoff_folders_are_never_overwritten(state: Path, tmp_path: Path):
    _reviewed_round_trip(state, tmp_path)
    first = rb.export_handoffs(state, tmp_path / "out")
    second = rb.export_handoffs(state, tmp_path / "out")
    assert first["folder"] != second["folder"]


def _cts_coach() -> Path:
    raw = os.environ.get("CLAUDE_TRADING_SKILLS_REPO", "")
    script = Path(raw) / "skills" / "trade-performance-coach" / "scripts" / "review_trade_performance.py"
    if not raw or not script.is_file():
        if os.environ.get("HERMES_REQUIRE_UPSTREAM") == "1":
            pytest.fail("HERMES_REQUIRE_UPSTREAM=1 but trade-performance-coach is not available")
        pytest.skip("CLAUDE_TRADING_SKILLS_REPO with trade-performance-coach needed")
    return script


def test_the_pinned_cts_coach_accepts_the_handoff(state: Path, tmp_path: Path):
    script = _cts_coach()
    rid = _reviewed_round_trip(state, tmp_path)
    folder = Path(rb.export_handoffs(state, tmp_path / "out")["folder"])
    out = tmp_path / "coach-out"
    result = subprocess.run(
        [sys.executable, "-I", str(script), "--input", str(folder / "coach" / f"{rid}.json"),
         "--output-dir", str(out), "--stdout"],
        capture_output=True, text=True, timeout=60, check=False, cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)})
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    # The coach read the outcome and the root cause the review classified.
    assert "'outcome': 'win'" in repr(report) and "'primary_root_cause': 'execution'" in repr(report)


# --- share candidates ------------------------------------------------------------------


def _leaky(state: Path, tmp_path: Path) -> str:
    _round_trip(state, tmp_path)
    rid = _enter(
        state,
        rationale=(f"Account {ACCOUNT_ID} (PA3TEST00001) had $25,000.00 free; key PKTESTKEY1234567890ABCD; "
                   f"secret {SECRET_VALUE}; notes in /Users/pat/trading/notes.md and ~/journal/x.md; "
                   "mail pat@example.com; pivot at $12.50."),
        evidence_ref="/Users/pat/trading/evidence.png",
        outcome={"status": "closed", "result_r": 1.0, "notes": "account value USD 103,250 after the exit"},
        next_hypothesis="test-only next step from C:\\Users\\pat\\plan.txt",
    )
    _link(state, rid, "order", ORDER_A)
    _link(state, rid, "order", ORDER_B)
    return rid


def test_share_candidates_leave_out_ids_credentials_paths_and_amounts(state: Path, tmp_path: Path):
    rid = _leaky(state, tmp_path)
    out = tmp_path / "share.json"
    result = rb.export_share_candidates(state, out, env={"ALPACA_SECRET_KEY": SECRET_VALUE})
    text = out.read_text()
    for value in (ACCOUNT_ID, "PA3TEST00001", "PKTESTKEY1234567890ABCD", SECRET_VALUE, "/Users/pat",
                  "~/journal", "C:\\Users", "pat@example.com", "25,000", "103,250", rid, "alpaca-paper-main",
                  str(state)):
        assert value not in text, value
    data = json.loads(text)
    case = data["cases"][0]
    assert set(case) == set(rb.SHARE_CASE_FIELDS)
    assert "qty" not in text and "notional" not in text
    assert "$12.50" in case["rationale"]  # a price level is not an account amount
    assert case["outcome"]["result_r"] == 1.0
    assert result["cases"] == 1


def test_share_candidates_say_they_are_not_a_formal_case_schema(state: Path, tmp_path: Path):
    _leaky(state, tmp_path)
    out = tmp_path / "share.json"
    rb.export_share_candidates(state, out, env={})
    data = json.loads(out.read_text())
    assert data["format"] == rb.SHARE_FORMAT
    assert data["formal_case_schema"] is None
    assert "CTS #713" in data["compatibility_note"]
    assert data["posted"] is False
    assert data["review_before_sharing"] is True
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        rb.export_share_candidates(state, out, env={})


@pytest.mark.parametrize("text", [
    "had $25k free", "about $1.5M in the account", "$ 30,000 cash", "25,000 USD on hand", "1,500 dollars",
    "\u00a53,000,000 yen side", "AU$25,000 there", "account 123456789 at the broker",
    "alias Alpaca-Paper-Main", "number PA3TEST00001",
])
def test_share_candidates_redact_more_amount_and_id_forms(state: Path, tmp_path: Path, text: str):
    _round_trip(state, tmp_path)
    _enter(state, rationale=f"test-only: {text}.")
    out = tmp_path / "share.json"
    rb.export_share_candidates(state, out, env={})
    rationale = json.loads(out.read_text())["cases"][0]["rationale"]
    for piece in ("25k", "1.5M", "30,000", "25,000", "1,500", "3,000,000", "123456789", "Alpaca-Paper-Main",
                  "PA3TEST00001"):
        assert piece not in rationale, rationale


def test_share_export_refuses_when_a_known_value_survives(state: Path, tmp_path: Path, monkeypatch):
    _leaky(state, tmp_path)
    monkeypatch.setattr(rb, "redact_text", lambda text, known: text)
    out = tmp_path / "share.json"
    with pytest.raises(review.ReviewError, match="sensitive"):
        rb.export_share_candidates(state, out, env={})
    assert not out.exists()


# --- CLI --------------------------------------------------------------------------------


def test_cli_link_summary_handoffs_and_share(cli_env: Path, capsys, tmp_path: Path):
    _round_trip(cli_env, tmp_path)
    rid = _enter(cli_env, outcome={"status": "closed", "result_r": 2.0})
    assert main(["review", "link", rid, "--order", ORDER_A, "--by", "Pat", "--json"]) == 0
    link = json.loads(capsys.readouterr().out)
    assert main(["review", "link", rid, "--order", ORDER_B, "--by", "Pat"]) == 0
    capsys.readouterr()
    assert main(["review", "broker-summary", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["counts"]["fills_counted"] == 3
    assert main(["review", "broker-summary"]) == 0
    assert "Fills counted once: 3" in capsys.readouterr().out
    assert main(["review", "handoffs", "--json"]) == 0
    handoff = json.loads(capsys.readouterr().out)
    assert Path(handoff["folder"]).is_relative_to(cli_env)
    assert main(["review", "share-export", "--json"]) == 0
    share = json.loads(capsys.readouterr().out)
    assert Path(share["path"]).is_relative_to(cli_env)
    assert main(["review", "unlink", link["link_id"], "--by", "Pat"]) == 0
    capsys.readouterr()
    assert main(["review", "broker-summary", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["fills_counted"] == 1


def test_the_generic_store_link_refuses_records(cli_env: Path, capsys, tmp_path: Path):
    _round_trip(cli_env, tmp_path)
    rid = _enter(cli_env)
    assert main(["store", "link", f"record:{rid}", f"order:{ORDER_A}", "--by", "Pat"]) == 2
    assert "review link" in capsys.readouterr().err


def test_cli_link_needs_exactly_one_target(cli_env: Path, capsys):
    assert main(["review", "link", "rec-20261201T000000000000Z-deadbeef", "--by", "Pat"]) == 2
    assert main(["review", "link", "rec-20261201T000000000000Z-deadbeef", "--order", "a", "--fill", "b",
                 "--by", "Pat"]) == 2


def test_long_known_values_are_redacted_inside_other_words(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    _enter(state, rationale=f"test-only: key{SECRET_VALUE}x and acct{ACCOUNT_ID.upper()}z.")
    out = tmp_path / "share.json"
    rb.export_share_candidates(state, out, env={"ALPACA_SECRET_KEY": SECRET_VALUE})
    text = out.read_text().lower()
    assert SECRET_VALUE.lower() not in text and ACCOUNT_ID.lower() not in text


def test_linking_only_part_of_an_order_is_never_consistent(state: Path, tmp_path: Path):
    _ingest(state, tmp_path, "cap-1", orders=[order(ORDER_A, filled="10", status="filled")], activities=ENTRY)
    rid = _enter(state)
    _link(state, rid, "fill", "f-1")
    entry = rb.broker_summary(state)["records"][0]
    assert "fills_partially_linked" in entry["flags"]
    assert entry["broker"]["order_fills_not_linked"] == [f"{SCOPE}/f-2"]
    assert entry["broker_check"] != "consistent"


def test_account_numbers_from_stored_manifests_are_redacted_from_any_cwd(state: Path, tmp_path: Path,
                                                                         monkeypatch):
    _round_trip(state, tmp_path)
    _enter(state, rationale="test-only: number pa3test00001 noted")  # lower case: the generic pattern misses it
    monkeypatch.chdir(tmp_path)
    assert "PA3TEST00001" in rb._known_sensitive(state, {})
    out = tmp_path / "share.json"
    rb.export_share_candidates(state, out, env={})
    assert "pa3test00001" not in out.read_text().lower()


def test_a_correction_whose_original_is_invalid_is_not_shown_as_decision_time(state: Path, tmp_path: Path):
    _round_trip(state, tmp_path)
    old = _enter(state)
    new = _enter(state, supersedes=old)
    path = state / "reviews" / "records" / f"{old}.json"
    path.write_text(path.read_text().replace("FICTA", "FICTZ"))
    entry = rb.broker_summary(state)["records"][0]
    assert entry["record_id"] == new
    assert entry["at_decision"]["verified"] is False
    assert "decision_root_unavailable" in entry["flags"]


def test_an_ordinary_word_alias_does_not_erase_text(state: Path, tmp_path: Path):
    root = tmp_path / "caps"
    root.mkdir()
    folder = make_capture(root, "cap-1", orders=[order(ORDER_A, filled="10", status="filled")], activities=ENTRY)
    manifest = json.loads((folder / "manifest.json").read_text())
    manifest["account"]["alias"] = "paper"
    (folder / "manifest.json").write_text(json.dumps(manifest))
    with Store(state) as s:
        ingest_capture(s, folder)
    _enter(state, rationale="test-only: Paper trading first, then a $2 500 share check.")
    out = tmp_path / "share.json"
    rb.export_share_candidates(state, out, env={})
    rationale = json.loads(out.read_text())["cases"][0]["rationale"]
    assert "Paper trading" in rationale and "$2 500" in rationale
