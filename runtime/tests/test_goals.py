"""Local review goals (issue #30): same-ticker records split by goal, links kept apart from records.

Synthetic records only (SYN-* tickers); period Mon 2026-12-07 to Fri 2026-12-11 (New York).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from hermes_trading_runtime import goals, review
from hermes_trading_runtime import weekly_investment as wi
from hermes_trading_runtime import weekly_review as wr
from hermes_trading_runtime.cli import main
from hermes_trading_runtime.review import ReviewError

FIRST, LAST = "2026-12-07", "2026-12-11"
AS_OF = "2026-12-12T10:00:00-05:00"
GOALS = {"goals": [
    {"goal_id": "core", "name": "Long-term core", "kind": "long_term", "cadence": "monthly",
     "objective": "Hold quality compounders for 5+ years."},
    {"goal_id": "swing", "name": "Swing trades", "kind": "swing", "cadence": "weekly"},
    {"goal_id": "old-momo", "name": "Old momentum test", "kind": "swing", "status": "retired",
     "retired_on": "2026-11-30"},
]}


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


def _goals_file(state: Path, data: dict = GOALS) -> None:
    (state / "goals").mkdir(mode=0o700, exist_ok=True)
    (state / "goals" / "goals.yaml").write_text(yaml.safe_dump(data))


def _save(state: Path, **values) -> str:
    base = {"ticker": "SYN-A", "setup": "breakout", "decision_date": "2026-12-08", "decision": "enter",
            "evaluability": "assessable", "rationale": "Synthetic test rationale.", "outcome": {"status": "open"}}
    base.update(values)
    if base["decision"] != "enter":
        base.setdefault("skip_reason", "Synthetic skip reason.")
    return review.save_record(state, review.validate_record(base)).record_id


def _review(state: Path, **kw) -> dict:
    return wr.weekly_trade_review(state, FIRST, LAST, as_of=AS_OF, **kw)


def _scenario(state: Path) -> dict[str, str]:
    _goals_file(state)
    ids = {"core": _save(state, setup="long-term add"), "swing": _save(state, setup="pullback"),
           "plain": _save(state, ticker="SYN-B", decision="pass", outcome=None)}
    goals.link(state, ids["core"], "core", by="Alex Operator")
    goals.link(state, ids["swing"], "swing", by="Alex Operator")
    return ids


def test_without_a_goals_file_nothing_changes(state: Path):
    _save(state)
    data = _review(state)
    assert data["scope"]["kind"] == "all_records" and data["scope"]["goal_ids"] == []
    assert data["scope"]["unclassified_records"] == 1 and data["scope"]["goals"] == []
    assert "No goals file" in data["scope"]["note"]
    with pytest.raises(ReviewError, match="needs a goals file"):
        _review(state, goal_ids=["core"])


def test_same_ticker_records_are_split_by_goal(state: Path):
    ids = _scenario(state)
    swing = _review(state, goal_ids=["swing"])
    assert swing["decisions"]["record_ids"]["enter"] == [ids["swing"]]
    assert swing["scope"]["kind"] == "goal" and swing["scope"]["goal_ids"] == ["swing"]
    core = _review(state, goal_ids=["core"])
    assert core["decisions"]["record_ids"]["enter"] == [ids["core"]]
    assert core["decisions"]["tickers"] == {ids["core"]: "SYN-A"}


def test_totals_reconcile_and_unclassified_stays_visible_once(state: Path):
    ids = _scenario(state)
    data = _review(state)
    counts = data["scope"]["records_by_goal"]
    assert counts == {"total": 3, "by_goal": {"core": 1, "swing": 1}, "unclassified": 1}
    assert sum(counts["by_goal"].values()) + counts["unclassified"] == counts["total"]
    decided = data["decisions"]["by_goal"]
    assert decided["total"] == sum(data["decisions"]["counts"].values()) == 3
    assert decided["unclassified"] == 1
    md = wr.render_markdown(data)
    assert "Records by goal: Long-term core 1, Swing trades 1; unclassified 1; total 3" in md
    assert ids["plain"] not in json.dumps(_review(state, goal_ids=["core", "swing"])["decisions"])


def test_superseded_record_passes_its_goal_to_the_correction(state: Path):
    ids = _scenario(state)
    fixed = _save(state, setup="pullback (corrected)", supersedes=ids["swing"])
    data = _review(state, goal_ids=["swing"])
    assert data["decisions"]["record_ids"]["enter"] == [fixed]
    assert data["scope"]["records_by_goal"]["total"] == 1
    # A later event on the chain overrides the inherited link.
    goals.link(state, fixed, "core", by="Alex Operator")
    assert _review(state, goal_ids=["swing"])["decisions"]["counts"]["enter"] == 0
    assert goals.record_goals(state)[fixed] == "core"


def test_links_never_rewrite_records(state: Path):
    ids = _scenario(state)
    path = state / "reviews" / "records" / f"{ids['core']}.json"
    before = path.read_bytes()
    goals.link(state, ids["core"], "swing", by="Alex Operator")
    goals.link(state, ids["core"], None, by="Alex Operator")
    assert path.read_bytes() == before
    assert goals.record_goals(state)[ids["core"]] is None
    events = [json.loads(line) for line in (state / "goals" / "links.jsonl").read_text().splitlines()]
    assert [e["event"] for e in events] == ["link", "link", "link", "unlink"]


def test_retired_goal_refuses_new_links_but_stays_reviewable(state: Path):
    ids = _scenario(state)
    with pytest.raises(ReviewError, match="retired"):
        goals.link(state, ids["plain"], "old-momo", by="Alex Operator")
    data = _review(state, goal_ids=["old-momo"])
    assert data["scope"]["retired_goals_selected"] == ["old-momo"]
    assert sum(data["decisions"]["counts"].values()) == 0


@pytest.mark.parametrize(("args", "match"), [
    ({"goal_id": "nope"}, "unknown goal"), ({"goal_id": "core", "by": "claude"}, "person"),
    ({"goal_id": "core", "record_id": "rec-20261208T000000000000Z-deadbeef"}, "no record"),
])
def test_link_refusals(state: Path, args, match):
    ids = _scenario(state)
    kw = {"record_id": ids["plain"], "by": "Alex Operator", **args}
    with pytest.raises(ReviewError, match=match):
        goals.link(state, kw.pop("record_id"), kw.pop("goal_id"), by=kw.pop("by"))


def test_unknown_goal_in_review_and_bad_goals_file(state: Path):
    _scenario(state)
    with pytest.raises(ReviewError, match="unknown goal: nope"):
        _review(state, goal_ids=["nope"])
    _goals_file(state, {"goals": [{"goal_id": "Core!"}]})
    with pytest.raises(ReviewError, match="goal_id"):
        _review(state)
    _goals_file(state, {"goals": [{"goal_id": "core", "allocation_pct": 60}]})
    with pytest.raises(ReviewError, match="unknown keys allocation_pct"):
        _review(state)


def test_explicit_records_and_goal_combine(state: Path):
    ids = _scenario(state)
    data = _review(state, goal_ids=["swing"], record_ids=[ids["core"], ids["swing"]])
    assert data["scope"]["kind"] == "goal_and_explicit_records"
    assert data["decisions"]["record_ids"]["enter"] == [ids["swing"]]
    empty = _review(state, goal_ids=["swing"], record_ids=[ids["core"]])
    assert sum(empty["decisions"]["counts"].values()) == 0  # an empty selection is not "all records"


def _portfolio(tmp_path: Path, **extra) -> Path:
    data = {"as_of": "2026-12-11T16:30:00-05:00", "cash": 1000,
            "holdings": [{"symbol": "SYN-A", "market_value": 9000, "target_weight_pct": 90, "tolerance_pct": 5}],
            **extra}
    path = tmp_path / "pf.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def test_investment_view_uses_only_a_portfolio_file_kept_for_the_goal(state: Path, tmp_path: Path):
    _scenario(state)
    whole = _portfolio(tmp_path)
    with pytest.raises(ReviewError, match="whole-account allocation is not used"):
        wi.weekly_review_report(state, "investment", FIRST, LAST, as_of=AS_OF, portfolio_file=whole,
                                goal_ids=["core"])
    data = wi.weekly_review_report(state, "investment", FIRST, LAST, as_of=AS_OF,
                                   portfolio_file=_portfolio(tmp_path, goal_id="core"), goal_ids=["core"])
    assert data["scope"]["goal_ids"] == ["core"] and data["scope"]["goals"][0]["name"] == "Long-term core"
    assert data["investment"]["allocation"]["rows"][0]["actual_pct"] in ("90.00", "90")
    both = wi.weekly_review_report(state, "both", FIRST, LAST, as_of=AS_OF,
                                   portfolio_file=_portfolio(tmp_path, goal_id="core"), goal_ids=["core"])
    assert both["scope"]["investment"]["goal_ids"] == ["core"] and both["scope"]["trade"]["goal_ids"] == ["core"]
    with pytest.raises(ReviewError, match="not in"):
        wi.weekly_review_report(state, "investment", FIRST, LAST, as_of=AS_OF,
                                portfolio_file=_portfolio(tmp_path, goal_id="ghost"))


def test_cli_goal_list_link_and_weekly(state: Path, tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(state))
    ids = _scenario(state)
    assert main(["goal", "list"]) == 0
    out = capsys.readouterr().out
    assert "core: Long-term core [active]" in out and "Unclassified current records: 1 of 3" in out
    assert main(["goal", "link", ids["plain"], "swing", "--by", "Alex Operator"]) == 0
    assert "the record itself is unchanged" in capsys.readouterr().out
    assert main(["review", "weekly", "--from", FIRST, "--to", LAST, "--as-of", AS_OF, "--goal", "swing",
                 "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["scope"]["records_by_goal"]["by_goal"] == {"swing": 2}
    assert main(["goal", "unlink", ids["plain"], "--by", "Alex Operator"]) == 0


def test_links_are_ignored_without_a_goals_file_and_undefined_goals_are_flagged(state: Path):
    ids = _scenario(state)
    (state / "goals" / "goals.yaml").unlink()
    data = _review(state)
    assert data["scope"]["records_by_goal"] == {"total": 3, "by_goal": {}, "unclassified": 3}
    _goals_file(state, {"goals": [g for g in GOALS["goals"] if g["goal_id"] != "swing"]})
    data = _review(state)
    assert data["scope"]["records_by_goal"]["by_goal"] == {"core": 1}
    assert data["scope"]["records_by_goal"]["unclassified"] == 2
    assert data["scope"]["links_to_undefined_goals"] == ["swing"]
    assert ids["swing"] in json.dumps(data["decisions"])


def test_torn_final_line_is_skipped_and_the_next_link_survives(state: Path):
    ids = _scenario(state)
    log = state / "goals" / "links.jsonl"
    log.write_text(log.read_text() + '{"event":"link","rec')
    assert goals.record_goals(state, goal_defs=goals.load_goals(state))[ids["core"]] == "core"
    goals.link(state, ids["plain"], "swing", by="Alex Operator")
    assert goals.record_goals(state, goal_defs=goals.load_goals(state))[ids["plain"]] == "swing"
    log.write_text("not json\n" + log.read_text())
    with pytest.raises(ReviewError, match="not JSON"):
        _review(state)


def test_link_on_a_superseded_id_names_the_current_record(state: Path):
    ids = _scenario(state)
    fixed = _save(state, setup="pullback (corrected)", supersedes=ids["swing"])
    assert goals.link(state, ids["swing"], "core", by="Alex Operator")["applies_to"] == fixed


def test_investment_mode_checks_goal_id_without_goal_flag(state: Path, tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(state))
    _scenario(state)
    pf = _portfolio(tmp_path, goal_id="ghost")
    assert main(["review", "weekly", "--mode", "investment", "--from", FIRST, "--to", LAST, "--as-of", AS_OF,
                 "--portfolio", str(pf)]) == 2
    assert "ghost" in capsys.readouterr().err
