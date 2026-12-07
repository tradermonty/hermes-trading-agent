"""HERMES-05a: `hermes-trading store ...` and the capture -> store path end to end."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from store_fakes import ACCOUNT_ID, ORDER_A, fill, make_capture, order, ticket

from hermes_trading_runtime.cli import main
from hermes_trading_runtime.store import Store

SCOPE = f"alpaca/paper/{ACCOUNT_ID}"


@pytest.fixture
def cli_env(monkeypatch, home: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(("HERMES_", "ALPACA_", "CLAUDE_TRADING")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    state_dir = home / "st"
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(state_dir))
    return state_dir


def run(capsys, *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_ingest_twice_then_trace_from_the_original(cli_env, tmp_path, capsys):
    cap = make_capture(tmp_path / "caps", "cap-1", orders=[order()], activities=[fill("f1")])
    code, out, _ = run(capsys, "store", "run", "start", "--kind", "alpaca-capture", "--run-id", "run-cli-1")
    assert code == 0 and out.strip() == "run-cli-1"

    code, out, _ = run(capsys, "store", "ingest-capture", str(cap), "--run-id", "run-cli-1", "--json")
    first = json.loads(out)
    # exit 0: complete capture, and the order's filled_qty 4 equals the known fill
    assert first["fills_new"] == 1 and first["outcome"] == "ingested"
    assert code == 0

    code, out, _ = run(capsys, "store", "ingest-capture", str(cap), "--json")
    assert code == 0 and json.loads(out)["outcome"] == "already_ingested"

    code, out, _ = run(capsys, "store", "trace", "capture:cap-1")
    trace = json.loads(out)
    assert code == 0 and trace["capture"]["run_id"] == "run-cli-1"
    assert [f["fill_id"] for f in trace["fills_first_seen"]] == ["f1"]


def test_ingest_reports_gaps_with_exit_1(cli_env, tmp_path, capsys):
    cap = make_capture(tmp_path / "caps", "cap-1", orders=[order(filled="10", status="filled")], activities=[])
    code, out, _ = run(capsys, "store", "ingest-capture", str(cap))
    assert code == 1
    assert "fill gap" in out and "not filled in" in out


def test_tampered_capture_exits_2_and_writes_nothing(cli_env, tmp_path, capsys):
    cap = make_capture(tmp_path / "caps", "cap-1", activities=[fill("f1")])
    (cap / "activities-001.json").write_text("[]")
    code, _, err = run(capsys, "store", "ingest-capture", str(cap))
    assert code == 2 and "SHA-256" in err
    with Store(cli_env) as s:
        assert s.conn.execute("SELECT COUNT(*) FROM captures").fetchone()[0] == 0


def test_ticket_link_unassigned_unlink(cli_env, tmp_path, capsys):
    cap = make_capture(tmp_path / "caps", "cap-1", orders=[order()], activities=[fill("f1")])
    run(capsys, "store", "ingest-capture", str(cap))
    path = tmp_path / "TKT-20261206-abc123.ticket.yaml"
    path.write_bytes(ticket("APPROVED"))

    code, out, _ = run(capsys, "store", "ticket", "add", str(path), "--json")
    assert code == 0 and json.loads(out)["version"] == 1
    code, out, _ = run(capsys, "store", "ticket", "add", str(path))
    assert "already recorded" in out

    code, out, _ = run(capsys, "store", "unassigned", "--json")
    left = json.loads(out)
    assert [f["fill"] for f in left["fills"]] == [f"{SCOPE}/f1"]

    code, out, _ = run(capsys, "store", "link", "ticket:TKT-20261206-abc123", f"order:{ORDER_A}",
                       "--by", "operator", "--json")
    link_id = json.loads(out)["link_id"]
    code, out, _ = run(capsys, "store", "unassigned", "--json")
    assert json.loads(out)["fills"] == []

    code, out, _ = run(capsys, "store", "unlink", link_id, "--by", "operator", "--note", "wrong ticket")
    assert code == 0 and "retracted" in out
    code, out, _ = run(capsys, "store", "unassigned")
    assert "fills without a link: 1" in out


def test_ticket_file_name_only_is_stored(cli_env, tmp_path, capsys):
    path = tmp_path / "private-folder" / "t.yaml"
    path.parent.mkdir()
    path.write_bytes(ticket())
    run(capsys, "store", "ticket", "add", str(path))
    with Store(cli_env) as s:
        assert s.conn.execute("SELECT source_name FROM tickets").fetchone()[0] == "t.yaml"


def test_bad_ref_and_unknown_link_are_usage_errors(cli_env, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["store", "trace", "nonsense"])
    assert exc.value.code == 2
    code, _, err = run(capsys, "store", "unlink", "lnk-missing", "--by", "operator")
    assert code == 2 and "no link" in err


def test_event_record_is_kept_once(cli_env, tmp_path, capsys):
    payload = tmp_path / "p.json"
    payload.write_text('{"target": "local"}')
    assert run(capsys, "store", "event", "record", "--key", "evt-1", "--kind", "delivery", "--file", str(payload))[0] == 0
    code, out, _ = run(capsys, "store", "event", "record", "--key", "evt-1", "--kind", "delivery", "--file", str(payload))
    assert code == 0 and "already recorded" in out
    payload.write_text('{"target": "telegram"}')
    code, _, err = run(capsys, "store", "event", "record", "--key", "evt-1", "--kind", "delivery", "--file", str(payload))
    assert code == 2 and "different content" in err


def test_store_inside_hermes_home_is_refused(monkeypatch, home, capsys):
    for key in list(os.environ):
        if key.startswith(("HERMES_", "ALPACA_", "CLAUDE_TRADING")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(home / ".hermes" / "state"))
    code, _, err = run(capsys, "store", "unassigned")
    assert code == 2 and "HERMES_TRADING_STATE_DIR" in err
    assert not (home / ".hermes").exists()


# -- end to end with the real capture writer (fake transport) -----------------


def test_real_capture_ingests_and_repeats_without_growth(tmp_path):
    from conftest import require_alpaca

    require_alpaca()
    from alpaca_fakes import CREDS, FakeAlpaca

    from hermes_trading_runtime.adapters.alpaca import run_capture
    from hermes_trading_runtime.broker_config import BrokerSettings
    from hermes_trading_runtime.ingest import ingest_capture

    settings = BrokerSettings(provider="alpaca", environment="paper", access="read", execution_enabled=False,
                              account_alias="paper_main", endpoint="https://paper-api.alpaca.markets",
                              credentials_file=None, source="test")
    t = [datetime(2026, 12, 6, 16, 0, tzinfo=timezone.utc)]

    def clock():
        t[0] += timedelta(milliseconds=5)
        return t[0]

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    fake = FakeAlpaca()
    first = run_capture(settings, CREDS, state, transport=fake, now=clock, sleep=lambda s: None)
    second = run_capture(settings, CREDS, state, transport=fake, now=clock, sleep=lambda s: None)
    assert first.status == second.status == "complete"
    methods_before = set(fake.methods)

    with Store(state) as s:
        a = ingest_capture(s, first.capture_dir)
        b = ingest_capture(s, second.capture_dir)
        again = ingest_capture(s, first.capture_dir)
        fills = s.conn.execute("SELECT fill_id, qty FROM fills").fetchall()
        assert a.fills_new == 1 and b.fills_new == 0 and b.fills_known == 1
        assert again.outcome == "already_ingested"
        assert [tuple(r) for r in fills] == [("20261201000000000::a1", "4")]
        # The partially filled order placed elsewhere stays unassigned.
        assert any(o["client_order_id"] == "placed-in-alpaca-web-ui" for o in s.unassigned()["orders"])
        trace = s.trace("capture", first.manifest["capture_id"])
        assert {o["check"] for o in trace["originals"]} == {"ok"}
    assert fake.methods == methods_before == {"GET"}
