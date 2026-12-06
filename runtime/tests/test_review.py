"""Manual review path (HERMES-06a): one record -> review -> next small experiment.

Everything here runs without API keys, a broker, market data or VCP. The
records are fictional (SYN-*) test data.
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
import yaml

from hermes_trading_runtime import review
from hermes_trading_runtime.cli import main

FIXTURES = Path(__file__).parent / "fixtures" / "manual_review"


def _record(**overrides) -> dict:
    base = yaml.safe_load((FIXTURES / "pass_record.yaml").read_text())
    base.update(overrides)
    return base


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


@pytest.fixture
def cli_env(monkeypatch, home: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(("HERMES_", "ALPACA_", "CLAUDE_TRADING")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    state_dir = home / "st"
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(state_dir))
    return state_dir


# --- records -----------------------------------------------------------------


def test_record_saves_decision_rationale_skip_reason_outcome_and_hypothesis(state: Path):
    saved = review.save_record(state, review.validate_record(_record(), source="manual"))
    data = json.loads(saved.path.read_text())
    for key in ("decision", "rationale", "skip_reason", "outcome", "next_hypothesis"):
        assert data[key], key
    assert data["source"] == "manual"
    assert data["record_id"] == saved.record_id
    assert saved.path.parent == state / "reviews" / "records"
    assert stat.S_IMODE(saved.path.stat().st_mode) == 0o600


def test_records_are_never_overwritten(state: Path):
    rec = review.validate_record(_record(), source="manual")
    first = review.save_record(state, rec)
    before = first.path.read_bytes()
    second = review.save_record(state, rec)
    assert second.record_id != first.record_id
    assert first.path.read_bytes() == before


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"decision": "buy"}, "decision"),
        ({"evaluability": "maybe"}, "evaluability"),
        ({"rationale": "  "}, "rationale"),
        ({"skip_reason": None}, "skip_reason"),
        ({"decision_date": "12/04/2026"}, "decision_date"),
        ({"evidence_as_of": "2026-12-04T09:45:00"}, "evidence_as_of"),
        ({"account_id": "PA123"}, "account_id"),
        ({"outcome": {"status": "won"}}, "outcome.status"),
        ({"outcome": {"status": "closed", "result_r": "big"}}, "outcome.result_r"),
        ({"alerted": "yes"}, "alerted"),
    ],
)
def test_invalid_records_are_refused(change: dict, message: str):
    with pytest.raises(review.ReviewError, match=message.replace(".", r"\.")):
        review.validate_record(_record(**change), source="manual")


def test_enter_needs_no_skip_reason():
    rec = review.validate_record(
        _record(decision="enter", skip_reason=None, outcome={"status": "closed", "result_r": -1.0}),
        source="manual",
    )
    assert rec["skip_reason"] is None


# --- review ------------------------------------------------------------------


def test_one_record_to_review_to_next_experiment_without_keys(state: Path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("ALPACA_", "FMP_", "FINVIZ_")):
            monkeypatch.delenv(key, raising=False)
    saved = review.save_record(state, review.validate_record(_record(), source="manual"))

    result = review.run_review(
        state,
        saved.record_id,
        root_cause="thesis",
        lesson="The breakout had no volume confirmation; passing was consistent with the plan.",
        applicable_when="A candidate reaches entry review above the written range.",
        start="2026-12-07",
        proposed_by="human",
    )

    assert result.path.parent == state / "reviews" / "reviews"
    data = json.loads(result.path.read_text())
    assert data["record_id"] == saved.record_id
    assert data["record_sha256"] == review.sha256_file(saved.path)
    assert data["root_cause"] == "thesis"
    experiment = data["next_experiment"]
    assert experiment["hypothesis"] == _record()["next_hypothesis"]
    assert experiment["window"] == {"start": "2026-12-07", "end": "2026-12-20", "timezone": "America/New_York"}
    assert data["rule_candidate"]["status"] == "proposed"
    assert all(h["delivery"] == "handoff_only" for h in data["handoffs"])
    assert data["inputs"] == {"broker": "none", "market_data": "none", "vcp": "none"}
    assert result.markdown_path.is_file()
    md = result.markdown_path.read_text()
    for heading in ("Data freshness", "Next small experiment", "Human decision gate"):
        assert heading in md
    # The review registered the candidate as proposed and nothing else.
    rules = review.load_rules(state)
    assert [r.status for r in rules.values()] == ["proposed"]


def test_review_needs_a_hypothesis(state: Path):
    saved = review.save_record(state, review.validate_record(_record(next_hypothesis=None), source="manual"))
    with pytest.raises(review.ReviewError, match="next_hypothesis"):
        review.run_review(state, saved.record_id, root_cause="thesis", lesson="x",
                          applicable_when="y", start="2026-12-07", proposed_by="human")


def test_review_refuses_an_edited_record(state: Path):
    saved = review.save_record(state, review.validate_record(_record(), source="manual"))
    data = json.loads(saved.path.read_text())
    data["outcome"]["notes"] = "rewritten later"
    os.chmod(saved.path, 0o600)
    saved.path.write_text(json.dumps(data))
    with pytest.raises(review.ReviewError, match="record_sha256|changed"):
        review.run_review(state, saved.record_id, root_cause="thesis", lesson="x",
                          applicable_when="y", start="2026-12-07", proposed_by="human")


@pytest.mark.parametrize("bad_id", ["../x", "a/b", "", "rec-"])
def test_record_ids_cannot_escape_the_records_dir(state: Path, bad_id: str):
    with pytest.raises(review.ReviewError):
        review.load_record(state, bad_id)


# --- rules -------------------------------------------------------------------


def _proposed(state: Path, proposed_by: str = "llm") -> str:
    return review.propose_rule(state, text="Pass when price is above the written range.",
                               proposed_by=proposed_by, source_review=None)


def test_rule_states_are_distinct_and_transitions_are_explicit(state: Path):
    a, b, c, d = (_proposed(state) for _ in range(4))
    review.set_rule_status(state, b, "trial", decided_by="Pat", note="two weeks")
    review.set_rule_status(state, c, "adopted", decided_by="Pat", note="kept")
    review.set_rule_status(state, d, "rejected", decided_by="Pat", note="no evidence")
    rules = review.load_rules(state)
    assert {rid: r.status for rid, r in rules.items()} == {
        a: "proposed", b: "trial", c: "adopted", d: "rejected"}
    assert rules[c].history[-1]["decided_by"] == "Pat"


@pytest.mark.parametrize("who", ["", " ", "llm", "LLM", "model", "assistant", "hermes", "auto", "cron"])
def test_a_model_or_automation_cannot_change_a_rule_state(state: Path, who: str):
    rid = _proposed(state)
    with pytest.raises(review.ReviewError, match="decided_by"):
        review.set_rule_status(state, rid, "adopted", decided_by=who, note="")
    assert review.load_rules(state)[rid].status == "proposed"


@pytest.mark.parametrize(
    ("path", "target"),
    [(["adopted"], "trial"), (["rejected"], "adopted"), ([], "proposed"), (["trial"], "trial")],
)
def test_illegal_transitions_are_refused(state: Path, path: list[str], target: str):
    rid = _proposed(state)
    for step in path:
        review.set_rule_status(state, rid, step, decided_by="Pat", note="")
    with pytest.raises(review.ReviewError, match="cannot move"):
        review.set_rule_status(state, rid, target, decided_by="Pat", note="")


def test_proposing_never_starts_beyond_proposed(state: Path):
    rid = _proposed(state, proposed_by="llm")
    rule = review.load_rules(state)[rid]
    assert rule.status == "proposed" and rule.proposed_by == "llm"


def test_rules_log_is_append_only(state: Path):
    rid = _proposed(state)
    log = state / "reviews" / "rules.jsonl"
    first = log.read_bytes()
    review.set_rule_status(state, rid, "trial", decided_by="Pat", note="")
    assert log.read_bytes().startswith(first)


# --- denominators ------------------------------------------------------------


def test_denominators_are_recomputed_from_saved_records(state: Path):
    rows = [
        dict(decision="pass", evaluability="assessable"),
        dict(decision="pass", evaluability="data_issue"),
        dict(decision="wait", evaluability="not_assessable"),
        dict(decision="enter", evaluability="assessable", skip_reason=None, alerted=True,
             outcome={"status": "closed", "result_r": 1.5}),
        dict(decision="pass", evaluability="expired"),
    ]
    ids = [review.save_record(state, review.validate_record(_record(**r), source="manual")).record_id
           for r in rows]
    summary = review.summarize(state)
    counts = summary["counts"]
    assert counts == {
        "candidates": 5, "assessable": 2, "not_assessable": 1, "data_issue": 1, "expired": 1,
        "alerts": 1, "entered": 1, "waited": 1, "passed": 3,
    }
    assert sorted(summary["record_ids"]["passed"]) == sorted([ids[0], ids[1], ids[4]])

    # Recomputing from disk gives the same answer; nothing is cached.
    assert review.summarize(state)["counts"] == counts


def test_superseded_records_leave_the_denominator(state: Path):
    old = review.save_record(state, review.validate_record(_record(evaluability="data_issue"), source="manual"))
    new = review.save_record(
        state, review.validate_record(_record(evaluability="assessable", supersedes=old.record_id), source="manual"))
    summary = review.summarize(state)
    assert summary["counts"]["candidates"] == 1
    assert summary["record_ids"]["assessable"] == [new.record_id]
    assert summary["superseded"] == [old.record_id]


def test_supersedes_must_name_an_existing_record(state: Path):
    with pytest.raises(review.ReviewError, match="supersedes"):
        review.save_record(state, review.validate_record(_record(supersedes="rec-20261204T000000000000Z-deadbeef"),
                                                         source="manual"))


def test_summary_counts_rules_by_status(state: Path):
    a = _proposed(state)
    _proposed(state)
    review.set_rule_status(state, a, "trial", decided_by="Pat", note="")
    assert review.summarize(state)["rules"] == {"proposed": 1, "trial": 1, "adopted": 0, "rejected": 0}


def test_summary_date_window(state: Path):
    review.save_record(state, review.validate_record(_record(decision_date="2026-11-02"), source="manual"))
    review.save_record(state, review.validate_record(_record(decision_date="2026-12-04"), source="manual"))
    summary = review.summarize(state, start="2026-12-01", end="2026-12-31")
    assert summary["counts"]["candidates"] == 1


# --- existing records: trade tickets ----------------------------------------


def test_template_from_ticket_prefills_without_inventing_a_decision():
    ticket = Path(__file__).parents[2] / "tests" / "fixtures" / "trade_tickets" / "approved.yaml"
    draft = review.template_from_ticket(ticket)
    tick = yaml.safe_load(ticket.read_text())
    assert draft["ticker"] == tick["candidate"]["ticker"]
    assert draft["rationale"] == tick["candidate"]["thesis"]
    assert draft["decision"] == "enter"
    assert draft["outcome"]["status"] == "unknown"
    assert draft["next_hypothesis"] is None
    assert draft["source_ref"].endswith("approved.yaml")


def test_template_from_undecided_ticket_is_refused(tmp_path: Path):
    ticket = Path(__file__).parents[2] / "tests" / "fixtures" / "trade_tickets" / "approved.yaml"
    data = yaml.safe_load(ticket.read_text())
    data["status"] = "DRAFT"
    path = tmp_path / "draft.ticket.yaml"
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(review.ReviewError, match="DRAFT"):
        review.template_from_ticket(path)


# --- CLI end to end ----------------------------------------------------------


def test_cli_record_review_summary_end_to_end(cli_env: Path, capsys, tmp_path: Path, monkeypatch):
    record_file = tmp_path / "rec.yaml"
    record_file.write_text((FIXTURES / "pass_record.yaml").read_text())

    assert main(["review", "record", "--file", str(record_file), "--json"]) == 0
    rec = json.loads(capsys.readouterr().out)
    assert main(["review", "run", rec["record_id"], "--root-cause", "thesis", "--lesson", "kept the plan",
                 "--applicable-when", "price above the written range", "--start", "2026-12-07",
                 "--proposed-by", "human",
                 "--json"]) == 0
    rev = json.loads(capsys.readouterr().out)
    rule_id = rev["rule_candidate"]["rule_id"]
    _fake_terminal(monkeypatch, rule_id)
    assert main(["review", "rules", "set", rule_id, "trial", "--decided-by", "Pat"]) == 0
    capsys.readouterr()
    assert main(["review", "summary", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["counts"]["candidates"] == 1
    assert summary["rules"]["trial"] == 1
    written = [p for p in cli_env.parent.rglob("*") if p.is_file()]
    assert all(cli_env in p.parents for p in written), written


def test_cli_rules_set_refuses_llm(cli_env: Path, capsys):
    review.init_reviews(cli_env)
    rid = _proposed(cli_env)
    assert main(["review", "rules", "set", rid, "adopted", "--decided-by", "llm"]) == 2
    assert "decided_by" in capsys.readouterr().err


def test_cli_template_prints_a_blank_record(cli_env: Path, capsys):
    assert main(["review", "template"]) == 0
    draft = yaml.safe_load(capsys.readouterr().out)
    assert set(review.RECORD_FIELDS) <= set(draft)


# --- review fixes: integrity, supersedes, orphans, rule log, human gate ------


class _FakeStdin:
    def __init__(self, text: str, tty: bool):
        self._text, self._tty = text, tty

    def isatty(self) -> bool:
        return self._tty

    def readline(self) -> str:
        return self._text

    def read(self) -> str:
        return self._text


def _fake_terminal(monkeypatch, typed: str, tty: bool = True) -> None:
    import sys

    monkeypatch.setattr(sys, "stdin", _FakeStdin(typed + "\n", tty))
    monkeypatch.setattr("builtins.input", lambda *a: typed)


def _review(state: Path, record_id: str):
    return review.run_review(state, record_id, root_cause="thesis", lesson="x",
                             applicable_when="y", start="2026-12-07", proposed_by="human")


def test_a_copied_or_swapped_record_file_is_invalid(state: Path):
    a = review.save_record(state, review.validate_record(_record(), source="manual"))
    b = review.save_record(state, review.validate_record(_record(decision="wait"), source="manual"))
    copy = a.path.with_name("rec-20991231T000000000000Z-00000000.json")
    copy.write_bytes(a.path.read_bytes())
    os.chmod(a.path, 0o600)
    a.path.write_bytes(b.path.read_bytes())  # A's file now holds B's content
    summary = review.summarize(state)
    assert summary["counts"]["candidates"] == 1
    assert summary["record_ids"]["candidates"] == [b.record_id]
    assert len(summary["invalid_records"]) == 2
    with pytest.raises(review.ReviewError, match="file name does not match"):
        review.load_record(state, a.record_id)


def test_a_record_can_be_superseded_only_once(state: Path):
    a = review.save_record(state, review.validate_record(_record(), source="manual"))
    b = review.save_record(state, review.validate_record(_record(supersedes=a.record_id), source="manual"))
    with pytest.raises(review.ReviewError, match="already superseded"):
        review.save_record(state, review.validate_record(_record(supersedes=a.record_id), source="manual"))
    review.save_record(state, review.validate_record(_record(supersedes=b.record_id), source="manual"))
    assert review.summarize(state)["counts"]["candidates"] == 1


def test_a_superseded_record_cannot_be_reviewed(state: Path):
    a = review.save_record(state, review.validate_record(_record(), source="manual"))
    review.save_record(state, review.validate_record(_record(supersedes=a.record_id), source="manual"))
    with pytest.raises(review.ReviewError, match="superseded"):
        _review(state, a.record_id)
    assert review.load_rules(state) == {}


def test_a_failed_review_leaves_no_rule_and_no_review(state: Path, monkeypatch):
    saved = review.save_record(state, review.validate_record(_record(), source="manual"))

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(review, "propose_rule", boom)
    with pytest.raises(OSError):
        _review(state, saved.record_id)
    assert list((state / "reviews" / "reviews").iterdir()) == []
    assert review.load_rules(state) == {}


@pytest.mark.parametrize(
    "line",
    [
        '{"event": "proposed", "rule_id": "rule-1"}',
        '{"event": "status", "rule_id": "R", "from": "proposed", "to": "active", "decided_by": "Pat"}',
        '{"event": "status", "rule_id": "R", "from": "proposed", "to": "adopted", "decided_by": " "}',
        '{"event": "proposed", "rule_id": "x", "text": "t", "proposed_by": "human"}',
        '{"event": "status", "rule_id": "R", "from": "trial", "to": "adopted", "decided_by": "Pat"}',
        "not json",
    ],
)
def test_a_hand_edited_rule_log_is_refused(state: Path, line: str):
    rid = _proposed(state)
    with (state / "reviews" / "rules.jsonl").open("a") as fh:
        fh.write(line.replace('"R"', f'"{rid}"') + "\n")
    with pytest.raises(review.ReviewError):
        review.load_rules(state)


def test_cli_summary_with_a_broken_rule_log_exits_2(cli_env: Path, capsys):
    review.init_reviews(cli_env)
    (cli_env / "reviews" / "rules.jsonl").write_text('{"event": "proposed", "rule_id": "x"}\n')
    assert main(["review", "summary"]) == 2
    assert "error:" in capsys.readouterr().err


def test_cli_summary_exits_1_on_an_invalid_record(cli_env: Path, capsys):
    saved = review.save_record(cli_env, review.validate_record(_record(), source="manual"))
    os.chmod(saved.path, 0o600)
    saved.path.write_text(saved.path.read_text().replace("SYN-A", "SYN-Z"))
    assert main(["review", "summary"]) == 1
    assert "integrity" in capsys.readouterr().out


@pytest.mark.parametrize("who", ["Claude", "claude-opus", "gpt-5", "GPT", "Gemini", "hermes-agent",
                                 "trading-research-assistant", "cron job", "AI agent"])
def test_model_and_agent_names_are_refused(state: Path, who: str):
    rid = _proposed(state)
    with pytest.raises(review.ReviewError, match="decided_by"):
        review.set_rule_status(state, rid, "adopted", decided_by=who, note="")


def test_cli_rules_set_needs_a_terminal(cli_env: Path, capsys, monkeypatch):
    review.init_reviews(cli_env)
    rid = _proposed(cli_env)
    _fake_terminal(monkeypatch, rid, tty=False)
    assert main(["review", "rules", "set", rid, "adopted", "--decided-by", "Pat"]) == 2
    assert "terminal" in capsys.readouterr().err
    assert review.load_rules(cli_env)[rid].status == "proposed"


def test_cli_rules_set_needs_the_rule_id_typed_back(cli_env: Path, capsys, monkeypatch):
    review.init_reviews(cli_env)
    rid = _proposed(cli_env)
    _fake_terminal(monkeypatch, "yes")
    assert main(["review", "rules", "set", rid, "adopted", "--decided-by", "Pat"]) == 2
    assert review.load_rules(cli_env)[rid].status == "proposed"
    _fake_terminal(monkeypatch, rid)
    assert main(["review", "rules", "set", rid, "adopted", "--decided-by", "Pat"]) == 0
    assert review.load_rules(cli_env)[rid].status == "adopted"


def test_cli_review_run_requires_proposed_by(cli_env: Path, capsys):
    saved = review.save_record(cli_env, review.validate_record(_record(), source="manual"))
    with pytest.raises(SystemExit):
        main(["review", "run", saved.record_id, "--root-cause", "thesis", "--lesson", "x",
              "--applicable-when", "y", "--start", "2026-12-07"])


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"decision": "enter", "skip_reason": None, "outcome": {"status": "not_taken"}}, "contradicts"),
        ({"decision": "pass", "outcome": {"status": "closed", "result_r": 2.0}}, "contradicts"),
        ({"decision": "wait", "outcome": {"status": "open"}}, "contradicts"),
        ({"decision": "enter", "skip_reason": None, "outcome": {"status": "open", "result_r": 1.0}}, "closed"),
        ({"decision": "enter", "skip_reason": None, "outcome": {"status": "closed", "result_r": float("nan")}},
         "finite"),
    ],
)
def test_decision_and_outcome_must_agree(change: dict, message: str):
    with pytest.raises(review.ReviewError, match=message):
        review.validate_record(_record(**change), source="manual")


def test_summary_refuses_a_reversed_window(state: Path):
    with pytest.raises(review.ReviewError, match="after"):
        review.summarize(state, start="2026-12-31", end="2026-12-01")


def test_template_from_ticket_does_not_guess_evidence_time_or_keep_the_path():
    ticket = Path(__file__).parents[2] / "tests" / "fixtures" / "trade_tickets" / "approved.yaml"
    draft = review.template_from_ticket(ticket)
    assert draft["evidence_as_of"] is None
    assert draft["source_ref"] == "approved.yaml"


@pytest.mark.parametrize(("status", "decision", "evaluability"),
                         [("REJECTED", "pass", None), ("EXPIRED", "wait", "expired")])
def test_template_from_rejected_and_expired_tickets(tmp_path: Path, status, decision, evaluability):
    ticket = Path(__file__).parents[2] / "tests" / "fixtures" / "trade_tickets" / "approved.yaml"
    data = yaml.safe_load(ticket.read_text())
    data["status"] = status
    data["approval"] = {"required": True, "approved": False, "reason": "risk too wide"}
    path = tmp_path / "t.ticket.yaml"
    path.write_text(yaml.safe_dump(data))
    draft = review.template_from_ticket(path)
    assert (draft["decision"], draft["evaluability"]) == (decision, evaluability)
    assert draft["skip_reason"] == "risk too wide"


def test_template_from_inconsistent_approved_ticket_is_refused():
    ticket = Path(__file__).parents[2] / "tests" / "fixtures" / "trade_tickets" / "bad_approved_with_approved_false.yaml"
    with pytest.raises(review.ReviewError, match="approval.approved"):
        review.template_from_ticket(ticket)


def test_cli_record_from_stdin(cli_env: Path, capsys, monkeypatch):
    _fake_terminal(monkeypatch, (FIXTURES / "pass_record.yaml").read_text(), tty=False)
    assert main(["review", "record", "--file", "-", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["record_id"].startswith("rec-")


def test_unfilled_template_is_refused_with_a_clear_message(cli_env: Path, capsys, tmp_path: Path):
    assert main(["review", "template"]) == 0
    path = tmp_path / "blank.yaml"
    path.write_text(capsys.readouterr().out)
    assert main(["review", "record", "--file", str(path)]) == 2
    assert "decision must be one of" in capsys.readouterr().err


def test_cli_rules_set_handles_end_of_input(cli_env: Path, capsys, monkeypatch):
    review.init_reviews(cli_env)
    rid = _proposed(cli_env)
    _fake_terminal(monkeypatch, rid)

    def eof(*args):
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    assert main(["review", "rules", "set", rid, "trial", "--decided-by", "Pat"]) == 2
    assert "no confirmation" in capsys.readouterr().err
    assert review.load_rules(cli_env)[rid].status == "proposed"


def test_a_partly_written_review_file_is_removed(state: Path, monkeypatch):
    saved = review.save_record(state, review.validate_record(_record(), source="manual"))
    real = review._write_new

    def half(path, text):
        if path.suffix == ".md":
            path.write_text(text[:10])
            raise OSError("disk full")
        real(path, text)

    monkeypatch.setattr(review, "_write_new", half)
    with pytest.raises(OSError):
        _review(state, saved.record_id)
    assert list((state / "reviews" / "reviews").iterdir()) == []
    assert review.load_rules(state) == {}


def test_replay_accepts_past_decisions_whatever_the_current_name_list(state: Path, monkeypatch):
    rid = _proposed(state)
    review.set_rule_status(state, rid, "trial", decided_by="Pat", note="")
    monkeypatch.setattr(review, "NON_HUMAN_DECIDERS", review.NON_HUMAN_DECIDERS | {"pat"})
    assert review.load_rules(state)[rid].status == "trial"
