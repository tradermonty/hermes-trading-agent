"""HERMES-05b: the bridge against the pinned trader-memory-core (CTS) lifecycle.

Needs a claude-trading-skills checkout in CLAUDE_TRADING_SKILLS_REPO and
jsonschema. Without them the tests skip, unless HERMES_REQUIRE_UPSTREAM=1
(CI), where they fail instead. The thesis and broker data are fictional and
live in a temp directory; the CTS checkout is only read.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest
from memory_fakes import Stop
from store_fakes import ORDER_A, make_capture, order
from test_memory_bridge import ENTRY_FILLS, ORDER_SELL, fill, sell_order

from hermes_trading_runtime import memory_bridge as mb
from hermes_trading_runtime.ingest import ingest_capture
from hermes_trading_runtime.memory_client import THESIS_STORE, CtsMemoryClient, ThesisNotFound
from hermes_trading_runtime.store import Store


def _cts_root() -> Path:
    raw = os.environ.get("CLAUDE_TRADING_SKILLS_REPO", "")
    root = Path(raw) if raw else None
    missing = root is None or not (root / THESIS_STORE).is_file()
    if not missing:
        try:
            import jsonschema  # noqa: F401
        except ImportError:
            missing = True
    if missing:
        if os.environ.get("HERMES_REQUIRE_UPSTREAM") == "1":
            pytest.fail("HERMES_REQUIRE_UPSTREAM=1 but trader-memory-core (or jsonschema) is not available")
        pytest.skip("CLAUDE_TRADING_SKILLS_REPO with trader-memory-core and jsonschema needed")
    return root


def _thesis_store(cts: Path):  # noqa: ANN202 - test-only setup through the CTS module
    path = cts / THESIS_STORE
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("cts_thesis_store_for_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    return module


@pytest.fixture
def cts() -> Path:
    return _cts_root()


@pytest.fixture
def memory_dir(cts: Path, tmp_path: Path) -> tuple[Path, str]:
    """A temp memory dir with one fictional ENTRY_READY thesis, set up through CTS itself."""
    ts = _thesis_store(cts)
    folder = tmp_path / "theses"
    folder.mkdir()
    thesis_id = ts.register(folder, {
        "ticker": "FICTA", "thesis_type": "pivot_breakout", "thesis_statement": "test-only thesis",
        "origin": {"skill": "test-only", "output_file": "test-only.json"},
        "entry": {"target_price": 12.5}, "exit": {"stop_loss": 11.0},
        "_source_date": "2026-11-30",
    })
    ts.transition(folder, thesis_id, "ENTRY_READY", "test-only", event_date="2026-11-30T12:00:00+00:00")
    return folder, thesis_id


def _world(tmp_path: Path, thesis_id: str, *, sell: bool = False, sell_qty: str = "3") -> Store:
    caps = tmp_path / "caps"
    caps.mkdir()
    store = Store(tmp_path / "state")
    left = str(10 - int(sell_qty))
    make_capture(caps, "cap-1", orders=[order(ORDER_A, qty="10", filled="10", status="filled")],
                 activities=ENTRY_FILLS, extra_files={"positions-001.json": ("positions", [{"symbol": "FICTA", "qty": "7"}])})
    ingest_capture(store, caps / "cap-1")
    store.link(("order", ORDER_A), ("thesis", thesis_id), created_by="operator")
    if sell:
        held = [{"symbol": "FICTA", "qty": left}] if left != "0" else []
        make_capture(caps, "cap-2", orders=[sell_order(ORDER_SELL, qty=sell_qty, filled=sell_qty)],
                     activities=[fill("s-1", order_id=ORDER_SELL, side="sell", qty=sell_qty, price="14",
                                      when="2026-12-03T15:00:00Z")],
                     extra_files={"positions-001.json": ("positions", held)},
                     # After cap-1 (make_capture's default 2026-12-06), so cap-2 holds the latest positions.
                     received_at="2026-12-07T21:00:00Z")
        ingest_capture(store, caps / "cap-2")
        store.link(("order", ORDER_SELL), ("thesis", thesis_id), created_by="operator")
    return store


def test_open_and_trim_through_the_real_lifecycle_once(cts, memory_dir, tmp_path):
    folder, thesis_id = memory_dir
    client = CtsMemoryClient(cts, folder)
    with _world(tmp_path, thesis_id, sell=True) as store:
        mb.plan(store)
        result = mb.apply(store, client)
        assert len(result.applied) == 2, result.to_dict()
        t = client.get(thesis_id)
        assert t["status"] == "PARTIALLY_CLOSED"
        assert t["position"]["shares"] == 10
        assert t["position"]["shares_remaining"] == 7
        assert t["entry"]["actual_price"] == pytest.approx(12.65)
        history = len(t["status_history"])
        mb.plan(store)
        mb.apply(store, client)
        assert len(client.get(thesis_id)["status_history"]) == history
        report = mb.status(store, client)
        (group,) = report["groups"]
        assert group["status"] == "matched", group


class StopAfterRealCall(CtsMemoryClient):
    """The real call runs, then the process 'stops' before the bridge records it."""

    def open_position(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        super().open_position(*args, **kwargs)
        raise Stop("stopped after the real open-position")


def test_stop_after_the_real_call_is_not_sent_again(cts, memory_dir, tmp_path):
    folder, thesis_id = memory_dir
    with _world(tmp_path, thesis_id) as store:
        mb.plan(store)
        with pytest.raises(Stop):
            mb.apply(store, StopAfterRealCall(cts, folder))
        client = CtsMemoryClient(cts, folder)
        result = mb.apply(store, client)
        assert result.recovered[0]["state"] == "applied", result.to_dict()
        t = client.get(thesis_id)
        assert t["status"] == "ACTIVE"
        assert [h["status"] for h in t["status_history"]].count("ACTIVE") == 1


class StopAfterRealTrim(CtsMemoryClient):
    """The real trim runs, then the process 'stops' before the bridge records it."""

    def trim(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        super().trim(*args, **kwargs)
        raise Stop("stopped after the real trim")


@pytest.mark.parametrize("first", ["apply", "status"])
def test_stop_after_the_real_full_exit_recovers(cts, memory_dir, tmp_path, first):
    # Review finding 2 (FIX-R1): the real lifecycle leaves CLOSED with shares_remaining 0.
    folder, thesis_id = memory_dir
    with _world(tmp_path, thesis_id, sell=True, sell_qty="10") as store:
        mb.plan(store)
        with pytest.raises(Stop):
            mb.apply(store, StopAfterRealTrim(cts, folder))
        client = CtsMemoryClient(cts, folder)
        t = client.get(thesis_id)
        assert t["status"] == "CLOSED"
        assert t["position"]["shares_remaining"] == 0
        if first == "apply":
            result = mb.apply(store, client)
            assert result.recovered[0]["state"] == "applied", result.to_dict()
        report = mb.status(store, client)
        assert {o["state"] for o in report["ops"]} == {"applied"}, report["ops"]
        (group,) = report["groups"]
        assert group["status"] == "matched", group
        assert len(client.get(thesis_id)["status_history"]) == len(t["status_history"])


def test_real_refusal_is_rejected_with_the_thesis_unchanged(cts, memory_dir, tmp_path):
    folder, thesis_id = memory_dir
    ts = _thesis_store(cts)
    # Recorded by hand already: the real lifecycle refuses a second open.
    ts.open_position(folder, thesis_id, 12.0, "2026-12-01T15:00:00+00:00", shares=10)
    with _world(tmp_path, thesis_id) as store:
        mb.plan(store)
        result = mb.apply(store, CtsMemoryClient(cts, folder))
        assert result.unknown and "ENTRY_READY" in result.unknown[0]["detail"]


def test_missing_thesis_is_reported_by_the_real_cli(cts, tmp_path):
    folder = tmp_path / "empty"
    folder.mkdir()
    with pytest.raises(ThesisNotFound):
        CtsMemoryClient(cts, folder).get("th_ficta_pvt_20261130_0000")
