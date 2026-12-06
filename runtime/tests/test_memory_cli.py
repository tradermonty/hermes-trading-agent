"""HERMES-05b: `hermes-trading memory` commands (store side; memory is faked or absent)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from memory_fakes import FakeMemory, thesis
from store_fakes import ORDER_A, make_capture, order
from test_memory_bridge import ENTRY_FILLS, TH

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
    assert code == 0 and f"{TH}:open_position" in out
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
    code, _, err = run(capsys, "memory", "resolve", f"{TH}:open_position", "--outcome", "applied", "--by", "me")
    assert code == 2 and "only unknown or rejected" in err


def test_apply_reports_unknown_with_exit_1(cli_env, fake, capsys):
    fake.theses[TH]["status"] = "ACTIVE"
    run(capsys, "memory", "plan")
    code, out, _ = run(capsys, "memory", "apply")
    assert code == 1 and "result unknown" in out
    code, out, _ = run(capsys, "memory", "resolve", f"{TH}:open_position", "--outcome", "applied", "--by", "me")
    assert code == 0 and "applied" in out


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
