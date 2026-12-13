"""`hermes-trading example week` (issue #35): offline first week, isolated, repeatable, compared with expected output."""
from __future__ import annotations

import hashlib
import json
import os
import socket
from pathlib import Path

import pytest

from hermes_trading_runtime import example_week
from hermes_trading_runtime.cli import main

EXPECTED = json.loads((Path(__file__).parent / "fixtures" / "example_week_expected.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("example week tried to use the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


def _hashes(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("prepopulated", [False, True])
def test_matches_expected_and_leaves_home_and_state_untouched(tmp_path, monkeypatch, prepopulated):
    home, state = tmp_path / "home", tmp_path / "normal-state"
    home.mkdir()
    state.mkdir()
    if prepopulated:
        (home / ".bashrc").write_text("export X=1\n")
        (state / "reviews").mkdir()
        (state / "reviews" / "rules.jsonl").write_text('{"event": "propose"}\n')
        (state / "runtime.yaml").write_text("broker: {}\n")
    for key, value in {"HOME": str(home), "HERMES_TRADING_STATE_DIR": str(state),
                       "HERMES_TRADING_CONFIG": str(state / "runtime.yaml"), "ALPACA_API_KEY_ID": "should-not-be-used"
                       }.items():
        monkeypatch.setenv(key, value)
    before = _hashes(tmp_path)
    environ_before = dict(os.environ)
    result = example_week.run_in_temp()
    assert result["ok"] is True
    assert example_week.summary(result) == EXPECTED
    assert _hashes(tmp_path) == before
    assert dict(os.environ) == environ_before


def test_covers_the_week(tmp_path):
    steps = {s["title"]: s for s in example_week.run_week(tmp_path)["steps"]}
    assert steps["Journal swing-pass: SYN-C pass"]["exit"] == 0
    assert steps["Fri after close: concentration check (cap 30% of equity)"]["result"]["flagged"] == ["SYN-A"]
    assert steps["Weekly review, investment mode (core goal)"]["result"]["status"] == "no_material_change"
    assert "trade_decisions" in steps["Weekly review, both modes in one report"]["result"]
    assert steps["Next Friday: questions due"]["result"]


def test_rerun_in_the_same_workdir_adds_nothing(tmp_path):
    example_week.run_week(tmp_path)
    records = sorted((tmp_path / "state" / "reviews" / "records").iterdir())
    links = (tmp_path / "state" / "goals" / "links.jsonl").read_text()
    followups = (tmp_path / "state" / "reviews" / "followups.jsonl").read_text()
    again = example_week.run_week(tmp_path)
    assert again["ok"] is True
    assert sorted((tmp_path / "state" / "reviews" / "records").iterdir()) == records
    assert (tmp_path / "state" / "goals" / "links.jsonl").read_text() == links
    carry = next(s for s in again["steps"] if s["title"].startswith("Carry"))
    assert carry["result"] == {"opened": 0, "already_open": 3}
    new_lines = (tmp_path / "state" / "reviews" / "followups.jsonl").read_text()[len(followups):]
    assert all(json.loads(line)["event"] == "seen" for line in new_lines.splitlines())


def test_cli(tmp_path, capsys):
    assert main(["example", "week"]) == 0
    out = capsys.readouterr().out
    assert "SYNTHETIC EXAMPLE WEEK" in out and "(temporary, removed)" in out and "<record:swing-pass>" in out
    assert main(["example", "week", "--workdir", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert main(["example", "week", "--save"]) == 2


def test_workdir_with_other_files_or_the_state_dir_is_refused(tmp_path, monkeypatch, capsys):
    other = tmp_path / "mine"
    other.mkdir()
    (other / "runtime.yaml").write_text("USER CONFIG\n")
    assert main(["example", "week", "--workdir", str(other)]) == 2
    assert (other / "runtime.yaml").read_text() == "USER CONFIG\n" and "not empty" in capsys.readouterr().err
    state = tmp_path / "trading-research" / "state"
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(state))
    for target in (tmp_path / "trading-research", state, state / "demo"):
        with pytest.raises(example_week.ExampleError, match="overlaps the normal state directory"):
            example_week.run_week(target)
    assert not state.exists()


def test_damaged_manifest_is_a_usage_error(tmp_path, capsys):
    (tmp_path / example_week.MANIFEST).write_text("{bad")
    assert main(["example", "week", "--workdir", str(tmp_path)]) == 2
    assert "damaged" in capsys.readouterr().err


def test_records_listed_but_missing_are_journaled_again(tmp_path):
    first = example_week.run_week(tmp_path)
    manifest = json.loads((tmp_path / example_week.MANIFEST).read_text())
    missing = manifest["records"]["swing-pass"]
    (tmp_path / "state" / "reviews" / "records" / f"{missing}.json").unlink()
    again = example_week.run_week(tmp_path)
    assert first["ok"] and again["ok"]
    assert len(list((tmp_path / "state" / "reviews" / "records").iterdir())) == 3
    assert json.loads((tmp_path / example_week.MANIFEST).read_text())["records"]["swing-pass"] != missing


def test_any_non_zero_step_is_not_ok(tmp_path, monkeypatch):
    real = example_week._run

    def failing(argv):
        return (1, "", "boom") if argv[:2] == ["portfolio", "check"] else real(argv)

    monkeypatch.setattr(example_week, "_run", failing)
    result = example_week.run_week(tmp_path)
    assert result["ok"] is False
    step = next(s for s in result["steps"] if s["title"].startswith("Fri after close"))
    assert step["result"] is None and step["error"] == ["boom"]
