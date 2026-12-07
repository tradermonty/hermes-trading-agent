"""HERMES-05b: `hermes-trading memory` commands (store side; memory is faked or absent)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from memory_fakes import FakeMemory, thesis
from store_fakes import ORDER_A, make_capture, order
from test_memory_bridge import ENTRY, ENTRY_FILLS, TH

from hermes_trading_runtime import memory_cli
from hermes_trading_runtime.cli import main
from hermes_trading_runtime.ingest import ingest_capture
from hermes_trading_runtime.store import Store


@pytest.fixture
def cli_env(monkeypatch, home: Path, tmp_path: Path) -> Path:
    for key in list(os.environ):
        if key.startswith(("HERMES_", "ALPACA_", "CLAUDE_TRADING")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    state_dir = home / "st"
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(state_dir))
    caps = tmp_path / "caps"
    caps.mkdir()
    make_capture(caps, "cap-1", orders=[order(ORDER_A, qty="10", filled="10", status="filled")], activities=ENTRY_FILLS,
                 extra_files={"positions-001.json": ("positions", [{"symbol": "FICTA", "qty": "10"}])})
    with Store(state_dir) as store:
        ingest_capture(store, caps / "cap-1")
        store.link(("order", ORDER_A), ("thesis", TH), created_by="operator")
    return state_dir


@pytest.fixture
def fake(monkeypatch, tmp_path: Path) -> FakeMemory:
    memory = FakeMemory(thesis(TH))
    (tmp_path / "theses").mkdir()
    monkeypatch.setenv(memory_cli.MEMORY_DIR_ENV, str(tmp_path / "theses"))
    monkeypatch.setenv(memory_cli.CTS_ENV, str(tmp_path / "cts"))
    monkeypatch.setattr(memory_cli, "CtsMemoryClient", lambda *a, **k: memory)
    return memory


def run(capsys, *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    out = capsys.readouterr()
    return code, out.out, out.err


def test_plan_apply_status_end_to_end(cli_env, fake, capsys):
    code, out, _ = run(capsys, "memory", "plan")
    assert code == 0 and "1 new" in out and "Nothing was sent" in out
    code, out, _ = run(capsys, "memory", "apply")
    assert code == 0 and ENTRY in out
    code, out, _ = run(capsys, "memory", "apply", "--json")
    assert json.loads(out)["applied"] == []
    code, out, _ = run(capsys, "memory", "status")
    assert code == 0 and ": matched" in out
    assert len(fake.calls) == 1


def test_status_without_memory_dir_is_not_matched(cli_env, capsys):
    run(capsys, "memory", "plan")
    code, out, _ = run(capsys, "memory", "status")
    assert code == 1
    assert "matched" not in out
    assert "not verified: memory not read" in out


def test_apply_needs_a_memory_dir(cli_env, capsys):
    code, _, err = run(capsys, "memory", "apply")
    assert code == 2 and "--memory-dir" in err


def test_apply_needs_the_cts_checkout(cli_env, monkeypatch, tmp_path, capsys):
    (tmp_path / "theses").mkdir()
    code, _, err = run(capsys, "memory", "apply", "--memory-dir", str(tmp_path / "theses"))
    assert code == 2 and "CLAUDE_TRADING_SKILLS_REPO" in err


def test_resolve_refuses_a_pending_op(cli_env, capsys):
    run(capsys, "memory", "plan")
    code, _, err = run(capsys, "memory", "resolve", ENTRY, "--outcome", "applied", "--by", "me")
    assert code == 2 and "only unknown, rejected or in-flight" in err


def test_apply_reports_unknown_with_exit_1(cli_env, fake, capsys):
    fake.theses[TH]["status"] = "ACTIVE"
    run(capsys, "memory", "plan")
    code, out, _ = run(capsys, "memory", "apply")
    assert code == 1 and "result unknown" in out
    code, out, _ = run(capsys, "memory", "resolve", ENTRY, "--outcome", "applied", "--by", "me")
    assert code == 0 and "applied" in out


def test_conflict_is_held_then_settled_with_store_event_record(cli_env, fake, tmp_path, capsys):
    # FIX-R2 (review finding 3): no new command; the decision is an operational event.
    caps = tmp_path / "caps"
    changed = [dict(f) for f in ENTRY_FILLS]
    changed[0]["price"] = "15"
    make_capture(caps, "cap-2", orders=[order(ORDER_A, qty="10", filled="10", status="filled")], activities=changed,
                 received_at="2026-12-07T16:00:00Z",
                 extra_files={"positions-001.json": ("positions", [{"symbol": "FICTA", "qty": "10"}])})
    with Store(cli_env) as store:
        ingest_capture(store, caps / "cap-2")
        row = dict(store.conn.execute("SELECT * FROM conflicts").fetchone())
    code, out, _ = run(capsys, "memory", "plan")
    assert code == 1 and "conflicting broker data" in out and "0 new" in out
    run(capsys, "memory", "apply")  # no call was derived, so there is nothing to send
    assert fake.calls == []
    code, out, _ = run(capsys, "memory", "status")
    assert code == 1 and "unverifiable" in out
    decision = tmp_path / "decision.json"
    decision.write_text(json.dumps({"conflict_kind": "fill", "identity": row["identity"],
                                    "keep_sha256": row["kept_sha256"], "rejected_sha256": [row["seen_sha256"]],
                                    "by": "operator"}))
    code, _, err = run(capsys, "store", "event", "record", "--key", "settle-f-1", "--kind", "conflict-resolution",
                       "--file", str(decision))
    assert code == 0, err
    assert run(capsys, "memory", "plan")[0] == 0
    assert run(capsys, "memory", "apply")[0] == 0
    code, out, _ = run(capsys, "memory", "status")
    assert code == 0 and ": matched" in out


def test_holdings_of_an_account_with_no_fills_are_listed_without_changing_the_exit_code(cli_env, fake, tmp_path,
                                                                                       capsys):
    # FIX-R2 (review finding 4): reported as unmanaged; exit code keeps its meaning (all groups matched → 0).
    from store_fakes import OTHER_ACCOUNT_ID

    make_capture(tmp_path / "caps", "cap-b", orders=[], activities=[], account_id=OTHER_ACCOUNT_ID,
                 extra_files={"positions-001.json": ("positions", [{"symbol": "FICTB", "qty": "500"}])})
    with Store(cli_env) as store:
        ingest_capture(store, tmp_path / "caps" / "cap-b")
    run(capsys, "memory", "plan")
    run(capsys, "memory", "apply")
    code, out, _ = run(capsys, "memory", "status")
    assert code == 0
    assert f"alpaca/paper/{OTHER_ACCOUNT_ID} FICTB: broker 500, no managed thesis" in out


def test_lifecycle_process_inherits_the_bridge_lock(tmp_path, monkeypatch):
    """A killed bridge must not free the lock while its CTS child may still write."""
    import sys

    from hermes_trading_runtime.memory_client import THESIS_STORE, CtsMemoryClient, MemoryError_

    script = tmp_path / "cts" / THESIS_STORE
    script.parent.mkdir(parents=True)
    script.write_text(
        "import os, sys\n"
        "os.fstat(int(os.environ['HERMES_TEST_FD']))\n"  # exits 1 if the descriptor was not passed on
        "print('thesis_id: ' + sys.argv[-1])\n"
    )
    fd = os.open(tmp_path / "lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        monkeypatch.setenv("HERMES_TEST_FD", str(fd))
        client = CtsMemoryClient(tmp_path / "cts", tmp_path, python=sys.executable)
        with pytest.raises(MemoryError_):
            client.get("th_x")
        client.inherit_fds = (fd,)
        assert client.get("th_x") == {"thesis_id": "th_x"}
    finally:
        os.close(fd)
