"""Follow-up questions carried between weekly reviews (issue #33).

Three fixed weeks (New York): 2026-11-30..12-04, 12-07..12-11, 12-14..12-18. Synthetic records only.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from hermes_trading_runtime import followups, review
from hermes_trading_runtime import weekly_investment as wi
from hermes_trading_runtime.cli import main
from hermes_trading_runtime.review import ReviewError

WEEKS = [("2026-11-30", "2026-12-04"), ("2026-12-07", "2026-12-11"), ("2026-12-14", "2026-12-18")]
BY = "Alex Operator"


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


def _save(state: Path, day: str, decision: str = "pass") -> str:
    data = {"ticker": "SYN-A", "setup": "breakout", "decision_date": day, "decision": decision,
            "evaluability": "assessable", "rationale": "Synthetic rationale."}
    if decision == "enter":
        data["outcome"] = {"status": "open"}
    else:
        data["skip_reason"] = "Synthetic skip."
    return review.save_record(state, review.validate_record(data)).record_id


def _report(state: Path, tmp_path: Path, week: int, name: str | None = None) -> Path:
    first, last = WEEKS[week]
    data = wi.weekly_review_report(state, "trade", first, last, as_of=f"{last}T18:00:00-05:00")
    path = tmp_path / (name or f"week{week}.json")
    path.write_text(json.dumps(data))
    return path


def _ledger(state: Path) -> str:
    path = state / "reviews" / "rules.jsonl"
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "none"


def test_three_weeks_replay(state: Path, tmp_path: Path):
    review.propose_rule(state, text="Synthetic rule candidate.", proposed_by="human", source_review=None)
    rules_before = _ledger(state)

    # Week 1: a pass-only week asks pass-only-week, adherence and broker-coverage.
    _save(state, "2026-12-01")
    first = followups.import_report(state, _report(state, tmp_path, 0), by=BY)
    assert len(first["opened"]) == 3 and first["due"] == "2026-12-11"
    # Regenerating and re-importing the same week adds nothing.
    again = followups.import_report(state, _report(state, tmp_path, 0, "week0-again.json"), by=BY)
    assert again["opened"] == [] and len(again["already_open"]) == 3

    # Week 2: the same questions come back; they stay listed once.
    _save(state, "2026-12-08")
    second = followups.import_report(state, _report(state, tmp_path, 1), by=BY)
    assert second["opened"] == [] and len(second["already_open"]) == 3
    listing = followups.listing(state, "2026-12-11")
    assert listing["counts"] == {"open": 3, "due": 3, "not_yet_due": 0, "closed": 0}
    items = {i["question_id"]: i["followup_id"] for i in listing["due"]}
    followups.act(state, items["pass-only-week"], "defer", by=BY, due="2026-12-18", note="Need week 3 data.")
    followups.act(state, items["broker-coverage"], "withdraw", by=BY, note="No broker connected on purpose.")

    # Week 3: the deferred and the unresolved questions are carried once; the withdrawn one is not.
    _save(state, "2026-12-15", decision="enter")
    third_report = _report(state, tmp_path, 2)
    carried = json.loads(third_report.read_text())["carried_followups"]
    assert [c["followup_id"] for c in carried] == [items["pass-only-week"], items["adherence"]]
    assert all(c["due_now"] for c in carried) and carried[0]["deferrals"] == 1
    third = followups.import_report(state, third_report, by=BY)
    # adherence is still open (listed once); broker-coverage was withdrawn, so it opens again as a new question.
    assert len(third["opened"]) == 1 and [a["question_id"] for a in third["already_open"]] == ["adherence"]
    followups.act(state, items["pass-only-week"], "complete", by=BY, note="Skip reasons recorded.")

    final = followups.listing(state, "2026-12-18", include_closed=True)
    assert final["counts"]["open"] == 2 and final["counts"]["closed"] == 2
    done = {i["followup_id"]: i for i in final["closed"]}
    history = done[items["pass-only-week"]]["history"]
    assert [h["event"] for h in history] == ["defer", "complete"] and done[items["pass-only-week"]]["deferrals"] == 1
    assert done[items["broker-coverage"]]["state"] == "withdrawn"
    assert _ledger(state) == rules_before
    assert review.load_rules(state)  # the rule candidate is still there, unchanged


def test_trade_and_investment_questions_for_the_same_symbol_stay_apart(state: Path, tmp_path: Path):
    report = {"format": "hermes-weekly-review/v1", "mode": "both",
              "period": {"from": WEEKS[1][0], "to": WEEKS[1][1]},
              "scope": {"trade": {"goal_ids": ["swing"]}, "investment": {"goal_ids": ["core"]}},
              "follow_up_questions": {
                  "trade": [{"id": "passes", "question": "SYN-A pass: did it meet your rules?", "evidence_ids": []}],
                  "investment": [{"id": "passes", "question": "SYN-A: hold or trim?", "evidence_ids": ["SYN-A"]}]}}
    path = tmp_path / "both.json"
    path.write_text(json.dumps(report))
    out = followups.import_report(state, path, by=BY)
    assert len(out["opened"]) == 2
    rows = followups.listing(state, "2026-12-20")["due"]
    assert {(r["review_type"], r["goal_id"]) for r in rows} == {("trade", "swing"), ("investment", "core")}
    assert len(followups.listing(state, "2026-12-20", review_type="investment")["due"]) == 1
    assert len(followups.listing(state, "2026-12-20", goal_id="swing")["due"]) == 1


def test_explicit_actions_only(state: Path, tmp_path: Path):
    _save(state, "2026-12-08")
    fid = followups.import_report(state, _report(state, tmp_path, 1), by=BY)["opened"][0]
    with pytest.raises(ReviewError, match="needs --due"):
        followups.act(state, fid, "defer", by=BY)
    with pytest.raises(ReviewError, match="later than"):
        followups.act(state, fid, "defer", by=BY, due="2026-12-18")
    with pytest.raises(ReviewError, match="only for defer"):
        followups.act(state, fid, "complete", by=BY, due="2026-12-30")
    with pytest.raises(ReviewError, match="person"):
        followups.act(state, fid, "complete", by="hermes-agent")
    followups.act(state, fid, "complete", by=BY)
    with pytest.raises(ReviewError, match="already completed"):
        followups.act(state, fid, "withdraw", by=BY)
    with pytest.raises(ReviewError, match="no follow-up"):
        followups.act(state, "fu-nope", "complete", by=BY)


def test_bad_reports_are_refused(state: Path, tmp_path: Path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"format": "other/v1"}))
    with pytest.raises(ReviewError, match="not a saved"):
        followups.import_report(state, bad, by=BY)
    _save(state, "2026-12-08")
    with pytest.raises(ReviewError, match="before the end"):
        followups.import_report(state, _report(state, tmp_path, 1), by=BY, due="2026-12-01")


def test_cli(state: Path, tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(state))
    _save(state, "2026-12-08")
    report = _report(state, tmp_path, 1)
    assert main(["review", "followup", "import", str(report), "--by", BY]) == 0
    assert "opened 3" in capsys.readouterr().out
    assert main(["review", "followup", "list", "--on", "2026-12-18", "--json"]) == 0
    fid = json.loads(capsys.readouterr().out)["due"][0]["followup_id"]
    assert main(["review", "followup", "defer", fid, "--by", BY, "--due", "2026-12-25"]) == 0
    assert "open, due 2026-12-25" in capsys.readouterr().out
    assert main(["review", "followup", "complete", "--by", BY]) == 2
    md_args = ["review", "weekly", "--from", WEEKS[2][0], "--to", WEEKS[2][1], "--as-of", "2026-12-18T18:00:00-05:00"]
    assert main(md_args) == 0
    assert "## Carried follow-up questions" in capsys.readouterr().out
