"""Guided decision journaling (`hermes-trading review quick`, issue #28).

Input is scripted: each test lists the lines a person would type. The
records are fictional (SYN-*) test data.
"""
from __future__ import annotations

import io
import json
import os
from datetime import date
from pathlib import Path

import pytest
import yaml

from hermes_trading_runtime import review, review_quick
from hermes_trading_runtime.cli import main

TICKETS = Path(__file__).parents[2] / "tests" / "fixtures" / "trade_tickets"
TODAY = date(2026, 12, 11)


class Script:
    """Feeds typed lines; running out behaves like end of input (Ctrl-D)."""

    def __init__(self, lines: list[str]):
        self.lines = list(lines)
        self.prompts: list[str] = []
        self.said: list[str] = []

    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.lines:
            raise EOFError
        return self.lines.pop(0)

    def say(self, text: str) -> None:
        self.said.append(text)


def _answers(decision: str) -> list[str]:
    lines = [decision, "SYN-A", "breakout", "", "Volume below the 50-day average."]
    if decision != "enter":
        lines.append("Opened above the written entry range.")
    lines += [
        "assessable",
        "",            # alerted: keep n
        "",            # evidence_as_of: skip
        "",            # evidence_ref: skip
        "",            # outcome.status: keep unknown
        "",            # outcome.notes: skip
        "",            # next_hypothesis: skip
    ]
    return lines


def _run(lines: list[str], draft: dict | None = None) -> tuple[dict | None, Script]:
    script = Script(lines)
    result = review_quick.run_quick(draft or review_quick.new_draft(today=TODAY), script.ask, script.say)
    return result, script


@pytest.fixture
def cli_env(monkeypatch, home: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(("HERMES_", "ALPACA_", "CLAUDE_TRADING")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    state_dir = home / "st"
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(state_dir))
    return state_dir


def _cli(monkeypatch, lines: list[str], *argv: str) -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO("".join(f"{line}\n" for line in lines)))
    return main(["review", "quick", *argv])


def _saved(state_dir: Path) -> list[Path]:
    folder = state_dir / "reviews" / "records"
    return sorted(folder.glob("rec-*.json")) if folder.is_dir() else []


# --- the three decisions -----------------------------------------------------


@pytest.mark.parametrize("decision", ["enter", "wait", "pass"])
def test_each_decision_is_recorded_with_defaults(decision: str):
    record, _ = _run(_answers(decision) + ["s"])
    assert record["decision"] == decision
    assert record["decision_date"] == "2026-12-11"
    assert record["outcome"] == {"status": "unknown", "result_r": None, "notes": None}
    assert record["source"] == "manual"
    if decision == "enter":
        assert record["skip_reason"] is None
    else:
        assert record["skip_reason"] == "Opened above the written entry range."


def test_enter_does_not_ask_for_a_reason_to_skip():
    _, script = _run(_answers("enter") + ["s"])
    assert not any(p.startswith("Reason for not entering") for p in script.prompts)


@pytest.mark.parametrize("decision", ["enter", "wait", "pass"])
def test_cli_saves_exactly_one_record_visible_in_summary(cli_env: Path, monkeypatch, capsys, decision: str):
    assert _cli(monkeypatch, _answers(decision) + ["s"], "--json") == 0
    out = json.loads(capsys.readouterr().out)
    files = _saved(cli_env)
    assert [f.stem for f in files] == [out["record_id"]]
    summary = review.summarize(cli_env)
    bucket = {"enter": "entered", "wait": "waited", "pass": "passed"}[decision]
    assert summary["record_ids"][bucket] == [out["record_id"]]
    assert summary["counts"]["candidates"] == 1


# --- outcomes are never guessed ----------------------------------------------


def test_a_pass_cannot_be_given_a_trade_result():
    lines = _answers("pass")
    idx = len(lines) - 3                     # outcome.status
    lines[idx:idx + 1] = ["closed", ""]      # refused and asked again, then keep unknown
    record, script = _run(lines + ["s"])
    assert record["outcome"]["status"] == "unknown"
    assert record["outcome"]["result_r"] is None
    assert any("choose one of unknown, not_taken" in s for s in script.said)


def test_result_r_is_asked_only_for_a_closed_trade():
    _, script = _run(_answers("enter") + ["s"])
    assert not any(p.startswith("Result in R") for p in script.prompts)

    lines = _answers("enter")
    idx = len(lines) - 3                     # outcome.status
    lines[idx:idx + 1] = ["closed", "-1.0"]
    record, _ = _run(lines + ["s"])
    assert record["outcome"] == {"status": "closed", "result_r": -1.0, "notes": None}


def test_unknown_outcome_stays_unknown_in_the_saved_file(cli_env: Path, monkeypatch):
    assert _cli(monkeypatch, _answers("wait") + ["s"]) == 0
    data = json.loads(_saved(cli_env)[0].read_text())
    assert data["outcome"]["status"] == "unknown"


# --- corrections -------------------------------------------------------------


def test_invalid_and_blank_answers_are_asked_again():
    lines = _answers("pass")
    lines[3] = "2026-13-01"                  # bad date, then a good one
    lines.insert(4, "2026-12-10")
    lines.insert(1, "")                      # blank ticker: required, asked again
    record, script = _run(lines + ["s"])
    assert record["ticker"] == "SYN-A"
    assert record["decision_date"] == "2026-12-10"
    assert any("Ticker is required" in s for s in script.said)
    assert any("YYYY-MM-DD" in s for s in script.said)


def test_evidence_time_without_offset_is_refused():
    lines = _answers("pass")
    idx = 8                                  # evidence_as_of
    lines[idx:idx + 1] = ["2026-12-10T09:45:00", "2026-12-10T09:45:00-05:00"]
    record, script = _run(lines + ["s"])
    assert record["evidence_as_of"] == "2026-12-10T09:45:00-05:00"
    assert any("no UTC offset" in s for s in script.said)


def test_edit_a_field_from_the_preview_before_saving():
    record, script = _run(_answers("pass") + ["e 5", "Plan requires volume confirmation.", "s"])
    assert record["rationale"] == "Plan requires volume confirmation."
    assert sum("Decision record to save" in s for s in script.said) == 2


def test_changing_pass_to_enter_drops_the_skip_reason_and_rechecks_the_outcome():
    lines = _answers("pass")
    idx = len(lines) - 3
    lines[idx] = "not_taken"
    record, script = _run(lines + ["e decision", "enter", "", "s"])
    assert record["decision"] == "enter"
    assert record["skip_reason"] is None
    # not_taken no longer fits an entry, so the outcome was asked again and kept unknown.
    assert record["outcome"]["status"] == "unknown"


def test_optional_field_can_be_cleared_with_a_dash():
    lines = _answers("pass")
    lines[9] = "notes/syn-a.md"              # evidence_ref
    record, _ = _run(lines + ["e evidence_ref", "-", "s"])
    assert record["evidence_ref"] is None


# --- cancelling writes nothing -----------------------------------------------


def test_cancel_returns_none():
    record, _ = _run(_answers("pass") + ["c"])
    assert record is None


def test_end_of_input_midway_raises_cancelled():
    with pytest.raises(review_quick.Cancelled):
        _run(["pass", "SYN-A"])


@pytest.mark.parametrize("lines", [_answers("pass") + ["c"], ["pass", "SYN-A"], []])
def test_cli_cancel_or_eof_saves_nothing(cli_env: Path, monkeypatch, capsys, lines):
    assert _cli(monkeypatch, lines) == 1
    assert _saved(cli_env) == []
    assert not (cli_env / "reviews").exists()
    assert "nothing saved" in capsys.readouterr().err


def test_ctrl_c_saves_nothing(cli_env: Path, monkeypatch):
    class Interrupt(io.StringIO):
        def readline(self, *args):
            raise KeyboardInterrupt

    monkeypatch.setattr("sys.stdin", Interrupt())
    assert main(["review", "quick"]) == 1
    assert _saved(cli_env) == []


# --- trade tickets -----------------------------------------------------------


def test_ticket_awaiting_a_decision_is_refused_before_any_question(cli_env: Path, monkeypatch, capsys, tmp_path):
    data = yaml.safe_load((TICKETS / "approved.yaml").read_text())
    data["status"] = "DRAFT"
    ticket = tmp_path / "draft.ticket.yaml"
    ticket.write_text(yaml.safe_dump(data))
    assert _cli(monkeypatch, _answers("enter") + ["s"], "--from-ticket", str(ticket)) == 2
    err = capsys.readouterr().err
    assert "DRAFT" in err and "Decision" not in err
    assert _saved(cli_env) == []


def test_rejected_ticket_prefills_and_still_asks_for_what_it_does_not_state(cli_env: Path, monkeypatch, capsys):
    ticket = TICKETS / "rejected.yaml"
    tick = yaml.safe_load(ticket.read_text())
    # Enter accepts each pre-filled value: decision, ticker, setup, date, rationale,
    # skip reason. The ticket says nothing about evaluability, so it is typed.
    lines = ["", "", "", "", "", "", "assessable", "", "", "", "", "", "", "s"]
    assert _cli(monkeypatch, lines, "--from-ticket", str(ticket), "--json") == 0
    out = json.loads(capsys.readouterr().out)
    data = json.loads(_saved(cli_env)[0].read_text())
    assert out["decision"] == "pass"
    assert data["ticker"] == tick["candidate"]["ticker"]
    assert data["source"] == "ticket" and data["source_ref"] == "rejected.yaml"
    assert data["evaluability"] == "assessable"
    assert data["outcome"]["status"] == "unknown"


def test_preview_lists_unknown_outcome_note_and_source():
    record, script = _run(_answers("wait") + ["s"])
    preview = next(s for s in script.said if "Decision record to save" in s)
    assert "Source: manual" in preview
    assert "Outcome stays unknown" in preview
    assert "Reason for not entering" in preview


# --- review fixes ------------------------------------------------------------


@pytest.mark.parametrize("answer", ["-", ""])
def test_alert_cannot_be_cleared_and_blank_keeps_no(answer: str):
    lines = _answers("pass")
    lines[7] = answer                        # alerted
    if answer == "-":
        lines.insert(8, "n")                 # "-" is not y/n: asked again
    record, _ = _run(lines + ["s"])
    assert record["alerted"] is False


def test_ticket_decision_cannot_be_changed():
    draft = review_quick.new_draft(today=TODAY, ticket_draft=review.template_from_ticket(TICKETS / "rejected.yaml"))
    lines = ["enter", "", "", "", "", "", "", "assessable", "", "", "", "", "", "", "s"]
    record, script = _run(lines, draft)
    assert record["decision"] == "pass" and record["source"] == "ticket"
    assert any("the ticket records pass" in s for s in script.said)


def test_ticket_without_a_readable_decision_time_does_not_default_to_today(tmp_path: Path):
    data = yaml.safe_load((TICKETS / "rejected.yaml").read_text())
    data["approval"]["decided_at"] = "2026-05-24T14:10:00"   # no offset
    data["created_at"] = "2026-05-24T13:30:00"
    ticket = tmp_path / "naive.ticket.yaml"
    ticket.write_text(yaml.safe_dump(data))
    draft = review_quick.new_draft(today=TODAY, ticket_draft=review.template_from_ticket(ticket))
    lines = ["", "", "", "", "2026-05-24", "", "", "assessable", "", "", "", "", "", "", "s"]
    record, script = _run(lines, draft)
    assert record["decision_date"] == "2026-05-24"
    assert any("is required" in s for s in script.said)


@pytest.mark.parametrize(("name", "decision", "evaluability"),
                         [("approved.yaml", "enter", None), ("expired.yaml", "wait", "expired")])
def test_approved_and_expired_tickets_save(name, decision, evaluability):
    draft = review_quick.new_draft(today=TODAY, ticket_draft=review.template_from_ticket(TICKETS / name))
    lines = [""] * 5 + ([] if decision == "enter" else [""])
    lines += ["" if evaluability else "assessable", "", "", "", "", "", "", "s"]
    record, _ = _run(lines, draft)
    assert record["decision"] == decision
    assert record["evaluability"] == (evaluability or "assessable")
    assert record["outcome"]["status"] == "unknown"


def test_approved_ticket_without_approval_is_refused(cli_env: Path, monkeypatch):
    ticket = TICKETS / "bad_approved_with_approved_false.yaml"
    assert _cli(monkeypatch, [], "--from-ticket", str(ticket)) == 2
    assert _saved(cli_env) == []


def test_changing_a_closed_trade_to_a_pass_drops_the_r_value_and_says_so():
    lines = _answers("enter")
    idx = len(lines) - 3
    lines[idx:idx + 1] = ["closed", "-1.5"]
    # After the edit the outcome no longer fits (asked again: keep unknown),
    # then the pass needs a reason for not entering.
    record, script = _run(lines + ["e decision", "pass", "", "Opened above range.", "s"])
    assert record["decision"] == "pass"
    assert record["outcome"] == {"status": "unknown", "result_r": None, "notes": None}
    assert any("Dropped result -1.5R" in s for s in script.said)


@pytest.mark.parametrize("typed", ["1_0", "1e3", "１", "nan", "inf"])
def test_result_r_accepts_only_plain_decimals(typed: str):
    lines = _answers("enter")
    idx = len(lines) - 3
    lines[idx:idx + 1] = ["closed", typed, "2"]
    record, script = _run(lines + ["s"])
    assert record["outcome"]["result_r"] == 2.0
    assert any("is not a number" in s for s in script.said)


@pytest.mark.parametrize("typed", ["e ²", "enter", "e 99", "e alerted_x"])
def test_unusable_edit_answers_do_not_crash_or_edit(typed: str):
    record, _ = _run(_answers("pass") + [typed, "s"])
    assert record["decision"] == "pass"


@pytest.mark.parametrize("word", ["q", "quit", "exit"])
def test_cancel_aliases(word: str):
    record, _ = _run(_answers("pass") + [word])
    assert record is None


def test_eof_after_an_edit_saves_nothing(cli_env: Path, monkeypatch):
    assert _cli(monkeypatch, _answers("pass") + ["e 5"]) == 1
    assert _saved(cli_env) == []
