"""HERMES-05b: broker fills → trader-memory-core lifecycle, without double counting.

All broker data and theses are fictional, test-only fixtures. The memory
side is ``FakeMemory``; ``test_memory_cts_contract.py`` runs the same flow
against the pinned trader-memory-core.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from memory_fakes import FakeMemory, Stop, thesis
from store_fakes import ACCOUNT_ID, ORDER_A, ORDER_B, OTHER_ACCOUNT_ID, make_capture, order, ticket

from hermes_trading_runtime import memory_bridge as mb
from hermes_trading_runtime import store as store_mod
from hermes_trading_runtime.ingest import ingest_capture
from hermes_trading_runtime.store import Store, StoreError

SCOPE = f"alpaca/paper/{ACCOUNT_ID}"
TH = "th_ficta_test_001"
TH2 = "th_ficta_test_002"
ORDER_SELL = "aaaaaaaa-0000-0000-0000-000000000003"
ORDER_SELL2 = "aaaaaaaa-0000-0000-0000-000000000004"
ENTRY = f"{TH}:open_position:{SCOPE}/{ORDER_A}"


def fill(fid: str, *, order_id: str = ORDER_A, side: str = "buy", qty: str = "4", price: str = "12.5",
         when: str = "2026-12-01T15:00:01Z", symbol: str = "FICTA") -> dict:
    return {"id": fid, "activity_type": "FILL", "type": "fill", "symbol": symbol, "qty": qty, "side": side,
            "price": price, "transaction_time": when, "order_id": order_id, "cum_qty": qty, "leaves_qty": "0"}


def sell_order(oid: str, *, qty: str, filled: str, status: str = "filled", symbol: str = "FICTA") -> dict:
    o = order(oid, qty=qty, filled=filled, status=status, symbol=symbol)
    o["side"] = "sell"
    return o


ENTRY_FILLS = [fill("f-1", qty="4", price="12.5"), fill("f-2", qty="6", price="12.75", when="2026-12-01T15:00:05Z")]


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "state"


class World:
    """A store fed from synthetic captures, plus a fake memory."""

    def __init__(self, tmp_path: Path, state: Path) -> None:
        self.caps = tmp_path / "captures"
        self.caps.mkdir()
        self.store = Store(state)
        self.memory = FakeMemory(thesis(TH))
        self.n = 0

    def capture(self, *, orders: list, activities: list, positions: list | None = None,
                received_at: str | None = None, **kwargs) -> str:  # noqa: ANN003
        self.n += 1
        cid = f"cap-{self.n:03d}"
        extra = {"positions-001.json": ("positions", positions)} if positions is not None else None
        make_capture(self.caps, cid, orders=orders, activities=activities, extra_files=extra,
                     received_at=received_at or f"2026-12-0{min(self.n, 9)}T21:00:00Z", **kwargs)
        ingest_capture(self.store, self.caps / cid)
        return cid

    def link(self, a: tuple[str, str], b: tuple[str, str]) -> None:
        self.store.link(a, b, created_by="operator")

    def ops(self) -> dict[str, str]:
        return {r["op_key"]: r["state"] for r in self.store.conn.execute("SELECT op_key, state FROM memory_ops")}


@pytest.fixture
def world(tmp_path, state):
    w = World(tmp_path, state)
    yield w
    w.store.close()


def entered(world: World, *, positions: list | None = None) -> None:
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled")], activities=ENTRY_FILLS,
                  positions=positions)
    world.link(("order", ORDER_A), ("thesis", TH))


# -- entry: partial fills of one order, idempotent -------------------------------


def test_partial_fills_of_one_order_become_one_open_position(world):
    entered(world)
    report = mb.plan(world.store)
    assert report.created == [ENTRY]
    op = world.store.conn.execute("SELECT * FROM memory_ops").fetchone()
    args = json.loads(op["args"])
    assert args["shares"] == "10"
    assert args["price"] == "12.65"  # (4*12.5 + 6*12.75) / 10
    assert json.loads(op["source_fills"]) == [f"{SCOPE}/f-1", f"{SCOPE}/f-2"]
    assert op["state"] == "pending"

    result = mb.apply(world.store, world.memory)
    assert result.applied == [ENTRY]
    assert [c[0] for c in world.memory.calls] == ["open_position"]


def test_same_capture_and_fills_twice_add_no_op_and_no_call(world):
    entered(world)
    mb.plan(world.store)
    mb.apply(world.store, world.memory)
    # The same fills arrive again in a later capture, and plan/apply run again.
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled")], activities=ENTRY_FILLS)
    again = mb.plan(world.store)
    assert again.created == []
    assert again.already_known == 1
    mb.apply(world.store, world.memory)
    assert len(world.memory.calls) == 1
    assert world.store.conn.execute("SELECT COUNT(*) FROM memory_ops").fetchone()[0] == 1


def test_cumulative_filled_qty_is_not_a_new_fill(world):
    # The order grows from 4 to 10 filled across captures; only the two fill ids count.
    world.capture(orders=[order(ORDER_A, qty="10", filled="4", status="partially_filled")], activities=ENTRY_FILLS[:1])
    world.link(("order", ORDER_A), ("thesis", TH))
    held = mb.plan(world.store)
    assert held.created == []
    assert "not final" in held.held[0]["reason"]
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled")], activities=ENTRY_FILLS)
    mb.plan(world.store)
    args = json.loads(world.store.conn.execute("SELECT args FROM memory_ops").fetchone()["args"])
    assert args["shares"] == "10"


def test_fill_gap_holds_the_entry(world):
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled")], activities=ENTRY_FILLS[:1])
    world.link(("order", ORDER_A), ("thesis", TH))
    report = mb.plan(world.store)
    assert report.created == []
    assert "fill gap" in report.held[0]["reason"]


def test_second_buy_order_is_held_not_added(world):
    entered(world)
    world.capture(orders=[order(ORDER_B, qty="5", filled="5", status="filled")],
                  activities=[fill("f-9", order_id=ORDER_B, qty="5", when="2026-12-02T15:00:00Z")])
    world.link(("order", ORDER_B), ("thesis", TH))
    report = mb.plan(world.store)
    assert any("second buy order" in h["reason"] for h in report.held)
    assert set(world.ops()) == {ENTRY}


# -- exits: partial and full ----------------------------------------------------------


def test_partial_exit_then_rest_trim_in_order(world):
    entered(world)
    world.capture(orders=[sell_order(ORDER_SELL, qty="3", filled="3")],
                  activities=[fill("s-1", order_id=ORDER_SELL, side="sell", qty="3", price="14",
                                   when="2026-12-03T15:00:00Z")])
    world.capture(orders=[sell_order(ORDER_SELL2, qty="7", filled="7")],
                  activities=[fill("s-2", order_id=ORDER_SELL2, side="sell", qty="7", price="15",
                                   when="2026-12-04T15:00:00Z")])
    world.link(("order", ORDER_SELL), ("thesis", TH))
    world.link(("order", ORDER_SELL2), ("thesis", TH))
    mb.plan(world.store)
    # Trims wait for the entry; one apply sends all three in order.
    assert world.ops()[f"{TH}:trim:{SCOPE}/s-1"] == "normalized"
    result = mb.apply(world.store, world.memory)
    assert [c[0] for c in world.memory.calls] == ["open_position", "trim", "trim"]
    assert len(result.applied) == 3
    assert world.memory.theses[TH]["status"] == "CLOSED"
    mb.plan(world.store)
    mb.apply(world.store, world.memory)
    assert len(world.memory.calls) == 3


def test_sell_seen_before_its_entry_is_held_then_sent_in_order(world):
    world.capture(orders=[sell_order(ORDER_SELL, qty="3", filled="3")],
                  activities=[fill("s-1", order_id=ORDER_SELL, side="sell", qty="3", when="2026-12-03T15:00:00Z")])
    world.link(("order", ORDER_SELL), ("thesis", TH))
    report = mb.plan(world.store)
    assert report.created == []
    assert "short or negative" in report.held[0]["reason"]
    # The entry fills (earlier in time) arrive in a later capture.
    entered(world)
    mb.plan(world.store)
    mb.apply(world.store, world.memory)
    assert [c[0] for c in world.memory.calls] == ["open_position", "trim"]


# -- attribution: manual trade, ticket, multiple theses ------------------------------


def test_manual_trade_without_link_stays_unassigned(world):
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled", client="placed-in-alpaca-web-ui")],
                  activities=ENTRY_FILLS)
    report = mb.plan(world.store)
    assert report.created == []
    assert {u["fill"] for u in report.unassigned} == {f"{SCOPE}/f-1", f"{SCOPE}/f-2"}
    mb.apply(world.store, world.memory)
    assert world.memory.calls == []


def test_order_linked_through_a_ticket_is_attributed(world):
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled")], activities=ENTRY_FILLS)
    world.store.add_ticket(ticket("APPROVED"))
    world.link(("ticket", "TKT-20261206-abc123"), ("order", ORDER_A))
    world.link(("ticket", "TKT-20261206-abc123"), ("thesis", TH))
    assert mb.plan(world.store).created == [ENTRY]


def test_two_theses_on_one_symbol_are_not_attributed(world):
    world.memory.theses[TH2] = thesis(TH2)
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled"),
                          order(ORDER_B, qty="5", filled="5", status="filled")],
                  activities=ENTRY_FILLS + [fill("f-3", order_id=ORDER_B, qty="5", when="2026-12-01T16:00:00Z")])
    world.link(("order", ORDER_A), ("thesis", TH))
    world.link(("order", ORDER_B), ("thesis", TH2))
    report = mb.plan(world.store)
    assert report.created == []
    assert all("more than one thesis" in h["reason"] for h in report.held)
    assert len(report.held) == 3
    mb.apply(world.store, world.memory)
    assert world.memory.calls == []


def test_retracted_link_moves_a_pending_op_back(world):
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled")], activities=ENTRY_FILLS)
    link = world.store.link(("order", ORDER_A), ("thesis", TH), created_by="operator")
    mb.plan(world.store)
    world.store.retract_link(link["link_id"], retracted_by="operator", note="wrong thesis")
    mb.plan(world.store)
    assert world.ops()[ENTRY] == "normalized"
    mb.apply(world.store, world.memory)
    assert world.memory.calls == []


# -- missing memory -------------------------------------------------------------------


def test_missing_memory_sends_nothing_and_is_reported(world):
    world.memory = FakeMemory()  # the thesis was never registered, or the memory dir is another one
    entered(world, positions=[{"symbol": "FICTA", "qty": "10"}])
    mb.plan(world.store)
    result = mb.apply(world.store, world.memory)
    assert world.memory.calls == []
    assert "not found in memory" in result.held[0]["reason"]
    report = mb.status(world.store, world.memory)
    group = report["groups"][0]
    assert group["status"] == "unverifiable"
    assert any("missing memory" in r for r in group["unverified_because"])


# -- stop around the lifecycle call -------------------------------------------------


def test_stop_before_the_call_is_resent_once_after_read_back(world):
    entered(world)
    mb.plan(world.store)
    world.memory.stop_before = 1
    with pytest.raises(Stop):
        mb.apply(world.store, world.memory)
    assert world.ops()[ENTRY] == "in_flight"
    assert world.memory.calls == []
    result = mb.apply(world.store, world.memory)
    assert result.recovered[0]["state"] == "pending"
    assert [c[0] for c in world.memory.calls] == ["open_position"]
    assert world.ops()[ENTRY] == "applied"


def test_stop_after_the_call_is_not_sent_again(world):
    entered(world)
    mb.plan(world.store)
    world.memory.stop_after = 1
    with pytest.raises(Stop):
        mb.apply(world.store, world.memory)
    assert world.ops()[ENTRY] == "in_flight"
    result = mb.apply(world.store, world.memory)
    assert result.recovered[0]["state"] == "applied"
    assert len(world.memory.calls) == 1
    assert len(world.memory.theses[TH]["status_history"]) == 3


def test_stop_after_a_trim_is_not_sent_again(world):
    entered(world)
    world.capture(orders=[sell_order(ORDER_SELL, qty="3", filled="3")],
                  activities=[fill("s-1", order_id=ORDER_SELL, side="sell", qty="3", when="2026-12-03T15:00:00Z")])
    world.link(("order", ORDER_SELL), ("thesis", TH))
    mb.plan(world.store)
    world.memory.stop_after = 2
    with pytest.raises(Stop):
        mb.apply(world.store, world.memory)
    mb.apply(world.store, world.memory)
    assert [c[0] for c in world.memory.calls] == ["open_position", "trim"]
    assert world.memory.theses[TH]["position"]["shares_remaining"] == 7


def test_status_also_settles_an_in_flight_op(world):
    entered(world)
    mb.plan(world.store)
    world.memory.stop_after = 1
    with pytest.raises(Stop):
        mb.apply(world.store, world.memory)
    mb.status(world.store, world.memory)
    assert world.ops()[ENTRY] == "applied"


def test_error_after_the_write_is_read_back_as_applied(world):
    entered(world)
    mb.plan(world.store)
    world.memory.fail_after_write = 1
    result = mb.apply(world.store, world.memory)
    assert result.applied == [ENTRY]
    mb.apply(world.store, world.memory)
    assert len(world.memory.calls) == 1


def test_unreadable_memory_after_a_stop_keeps_it_in_flight(world):
    entered(world)
    mb.plan(world.store)
    world.memory.stop_after = 1
    with pytest.raises(Stop):
        mb.apply(world.store, world.memory)
    world.memory.unreadable = True
    mb.apply(world.store, world.memory)
    assert world.ops()[ENTRY] == "in_flight"
    world.memory.unreadable = False
    mb.apply(world.store, world.memory)
    assert world.ops()[ENTRY] == "applied"
    assert len(world.memory.calls) == 1


def test_thesis_changed_by_someone_else_is_unknown_and_never_resent(world):
    entered(world)
    mb.plan(world.store)
    world.memory.stop_after = 1
    with pytest.raises(Stop):
        mb.apply(world.store, world.memory)
    # Someone also edits the thesis by hand before the next run.
    world.memory.theses[TH]["status_history"].append({"status": "ACTIVE", "at": "x", "reason": "by hand"})
    mb.apply(world.store, world.memory)
    mb.apply(world.store, world.memory)
    assert world.ops()[ENTRY] == "unknown"
    assert len(world.memory.calls) == 1
    resolved = mb.resolve(world.store, ENTRY, applied=True, by="operator", note="checked")
    assert resolved["state"] == "applied"
    log = world.store.conn.execute("SELECT actor, to_state FROM memory_op_log WHERE op_key = ? ORDER BY rowid",
                                   (ENTRY,)).fetchall()
    assert (log[-1]["actor"], log[-1]["to_state"]) == ("operator", "applied")


def test_link_to_a_thesis_of_another_ticker_is_held(world):
    world.memory.theses[TH]["ticker"] = "FICTB"
    entered(world)
    mb.plan(world.store)
    result = mb.apply(world.store, world.memory)
    assert world.memory.calls == []
    assert "not the fill symbol" in result.held[0]["reason"]


def test_entry_already_active_is_not_sent(world):
    world.memory.theses[TH]["status"] = "ACTIVE"  # recorded by hand earlier
    entered(world)
    mb.plan(world.store)
    result = mb.apply(world.store, world.memory)
    assert world.memory.calls == []
    assert "ENTRY_READY" in result.unknown[0]["detail"]


def test_refused_call_is_rejected_and_waits_for_a_person(world):
    entered(world)
    mb.plan(world.store)
    world.memory.refuse = "ERROR: equity accounting is long-only"
    result = mb.apply(world.store, world.memory)
    assert result.rejected[0]["op"] == ENTRY
    world.memory.refuse = None
    mb.apply(world.store, world.memory)
    assert world.memory.calls == []  # not retried on its own
    mb.resolve(world.store, ENTRY, applied=False, by="operator")
    mb.apply(world.store, world.memory)
    assert len(world.memory.calls) == 1


def test_resolve_only_settles_unknown_or_rejected(world):
    entered(world)
    mb.plan(world.store)
    with pytest.raises(StoreError, match="only unknown, rejected or in-flight"):
        mb.resolve(world.store, ENTRY, applied=True, by="operator")
    with pytest.raises(StoreError, match="--by"):
        mb.resolve(world.store, ENTRY, applied=True, by=" ")


def test_a_second_command_is_refused_while_one_holds_the_lock(world):
    with mb.bridge_lock(world.store), pytest.raises(mb.BridgeBusy):
        mb.apply(world.store, world.memory)


# -- op rows: what is sent never changes, history is kept --------------------------------


def test_op_args_and_log_are_immutable(world):
    entered(world)
    mb.plan(world.store)
    with pytest.raises(sqlite3.IntegrityError, match="never changes what it sends"):
        world.store.conn.execute("UPDATE memory_ops SET args = '{}'")
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        world.store.conn.execute("UPDATE memory_op_log SET actor = 'x'")
    with pytest.raises(sqlite3.IntegrityError, match="kept"):
        world.store.conn.execute("DELETE FROM memory_ops")


def test_v1_store_migrates_to_v2_and_keeps_data(state, tmp_path, monkeypatch):
    monkeypatch.setattr(store_mod, "STORE_SCHEMA_VERSION", 1)
    with Store(state) as s:
        s.add_ticket(ticket())
        assert s.schema_version() == 1
    monkeypatch.undo()
    with Store(state) as s:
        assert s.schema_version() == 2
        assert s.conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 1
        assert s.conn.execute("SELECT COUNT(*) FROM memory_ops").fetchone()[0] == 0


# -- status: matched only when complete ---------------------------------------------------


def test_status_matched_when_everything_agrees(world):
    entered(world, positions=[{"symbol": "FICTA", "qty": "10"}])
    mb.plan(world.store)
    mb.apply(world.store, world.memory)
    report = mb.status(world.store, world.memory)
    (group,) = report["groups"]
    assert group["status"] == "matched"
    assert (group["broker_qty"], group["memory_qty"], group["attributed_fills_net_qty"]) == ("10", "10", "10")


def test_core_holding_is_a_mismatch_not_dropped(world):
    # 5 more shares were already held before the thesis; the broker shows 15.
    entered(world, positions=[{"symbol": "FICTA", "qty": "15"}, {"symbol": "FICTB", "qty": "20"}])
    mb.plan(world.store)
    mb.apply(world.store, world.memory)
    report = mb.status(world.store, world.memory)
    (group,) = report["groups"]
    assert group["status"] == "mismatch"
    assert "broker 15 vs memory 10" in group["differences"]
    assert report["unmanaged_holdings"][0]["symbol"] == "FICTB"


@pytest.mark.parametrize("case", ["no_positions", "pending_op", "no_memory_dir", "unassigned_fill", "two_theses"])
def test_status_never_says_matched_when_incomplete(world, case):
    positions = None if case == "no_positions" else [{"symbol": "FICTA", "qty": "10"}]
    entered(world, positions=positions)
    mb.plan(world.store)
    if case != "pending_op":
        mb.apply(world.store, world.memory)
    if case == "unassigned_fill":
        world.capture(orders=[order(ORDER_B, qty="1", filled="1", status="filled")],
                      activities=[fill("f-x", order_id=ORDER_B, qty="1", when="2026-12-05T15:00:00Z")],
                      positions=[{"symbol": "FICTA", "qty": "10"}])
    if case == "two_theses":
        world.memory.theses[TH2] = thesis(TH2)
        world.capture(orders=[order(ORDER_B, qty="1", filled="1", status="filled")],
                      activities=[fill("f-y", order_id=ORDER_B, qty="1", when="2026-12-05T15:00:00Z")],
                      positions=[{"symbol": "FICTA", "qty": "10"}])
        world.link(("order", ORDER_B), ("thesis", TH2))
    report = mb.status(world.store, None if case == "no_memory_dir" else world.memory)
    for group in report["groups"]:
        assert group["status"] != "matched"
        assert group["unverified_because"]
    assert "matched" not in json.dumps(report)
    assert any("CTS #493" in n for n in report["notes"])


# -- review findings: attribution and safety --------------------------------------


def test_fill_applied_to_one_thesis_is_never_sent_to_another_after_relink(world):
    world.memory.theses[TH2] = thesis(TH2)
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled")], activities=ENTRY_FILLS)
    link = world.store.link(("order", ORDER_A), ("thesis", TH), created_by="operator")
    mb.plan(world.store)
    mb.apply(world.store, world.memory)
    world.store.retract_link(link["link_id"], retracted_by="operator", note="wrong thesis")
    world.link(("order", ORDER_A), ("thesis", TH2))
    report = mb.plan(world.store)
    assert report.created == []
    assert all("never sent to two theses" in h["reason"] for h in report.held)
    mb.apply(world.store, world.memory)
    assert [c[1] for c in world.memory.calls] == [TH]


def test_one_thesis_linked_from_two_accounts_is_held(world):
    live_buy = "aaaaaaaa-0000-0000-0000-000000000011"
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled")], activities=ENTRY_FILLS)
    world.capture(orders=[order(live_buy, qty="5", filled="5", status="filled")],
                  activities=[fill("l-1", order_id=live_buy, qty="5", price="20")], account_id=OTHER_ACCOUNT_ID)
    world.link(("order", ORDER_A), ("thesis", TH))
    world.link(("order", live_buy), ("thesis", TH))
    report = mb.plan(world.store)
    assert report.created == []
    assert len(report.held) == 3
    assert all("more than one account or symbol" in h["reason"] for h in report.held)
    mb.apply(world.store, world.memory)
    assert world.memory.calls == []


def test_buy_that_covers_a_short_is_not_an_entry(world):
    world.capture(orders=[sell_order(ORDER_SELL, qty="10", filled="10"),
                          order(ORDER_A, qty="10", filled="10", status="filled")],
                  activities=[fill("s-1", order_id=ORDER_SELL, side="sell_short", qty="10", price="13",
                                   when="2026-12-01T14:00:00Z"),
                              fill("c-1", order_id=ORDER_A, qty="10", price="12", when="2026-12-02T14:00:00Z")])
    world.link(("order", ORDER_SELL), ("thesis", TH))
    world.link(("order", ORDER_A), ("thesis", TH))
    report = mb.plan(world.store)
    assert report.created == []
    assert all("long-only" in h["reason"] for h in report.held)


def test_done_for_day_is_not_final_and_later_fills_are_not_dropped(world):
    world.capture(orders=[order(ORDER_A, qty="10", filled="4", status="done_for_day")], activities=ENTRY_FILLS[:1])
    world.link(("order", ORDER_A), ("thesis", TH))
    report = mb.plan(world.store)
    assert report.created == []
    assert "not final" in report.held[0]["reason"]


def test_fills_after_the_entry_was_derived_are_held_and_reported(world):
    # A "replaced" order is final for its id; a stray later fill on it must not vanish.
    world.capture(orders=[order(ORDER_A, qty="10", filled="4", status="replaced")], activities=ENTRY_FILLS[:1])
    world.link(("order", ORDER_A), ("thesis", TH))
    assert mb.plan(world.store).created == [ENTRY]
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="replaced")], activities=ENTRY_FILLS)
    report = mb.plan(world.store)
    assert any(h["fill"] == f"{SCOPE}/f-2" and "arrived after" in h["reason"] for h in report.held)


def test_wrong_entry_link_can_be_dropped_and_rederived(world):
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled"),
                          order(ORDER_B, qty="5", filled="5", status="filled")],
                  activities=ENTRY_FILLS + [fill("f-b", order_id=ORDER_B, qty="5", price="11",
                                                 when="2026-12-01T16:00:00Z")])
    link = world.store.link(("order", ORDER_A), ("thesis", TH), created_by="operator")
    mb.plan(world.store)
    world.store.retract_link(link["link_id"], retracted_by="operator", note="order A was another idea")
    world.link(("order", ORDER_B), ("thesis", TH))
    report = mb.plan(world.store)
    assert any("memory drop" in h["reason"] for h in report.held)
    assert world.ops()[ENTRY] == "normalized"
    mb.drop(world.store, ENTRY, by="operator", note="wrong entry order")
    report = mb.plan(world.store)
    entry_b = f"{TH}:open_position:{SCOPE}/{ORDER_B}"
    assert report.created == [entry_b]
    mb.apply(world.store, world.memory)
    assert world.memory.calls == [("open_position", TH, {"shares": "5", "price": "11", "date": "2026-12-01T16:00:00Z"})]
    with pytest.raises(StoreError, match="never sent"):
        mb.drop(world.store, entry_b, by="operator")


def test_consecutive_theses_on_one_symbol_are_held(world):
    # Documented limit: one thesis per account and symbol over the store's history.
    world.memory.theses[TH2] = thesis(TH2)
    entered(world)
    world.capture(orders=[sell_order(ORDER_SELL, qty="10", filled="10"),
                          order(ORDER_B, qty="5", filled="5", status="filled")],
                  activities=[fill("s-1", order_id=ORDER_SELL, side="sell", qty="10", when="2026-12-03T15:00:00Z"),
                              fill("f-9", order_id=ORDER_B, qty="5", when="2026-12-10T15:00:00Z")])
    world.link(("order", ORDER_SELL), ("thesis", TH))
    world.link(("order", ORDER_B), ("thesis", TH2))
    report = mb.plan(world.store)
    assert report.created == []
    assert all("more than one thesis" in h["reason"] for h in report.held)


def test_attached_position_of_other_size_is_rejected_with_the_manual_path(world):
    world.memory.theses[TH]["position"] = {"shares": 12.0, "shares_remaining": 12.0}
    entered(world)
    mb.plan(world.store)
    result = mb.apply(world.store, world.memory)
    assert world.memory.calls == []
    assert "attached position" in result.rejected[0]["error"]
    assert "memory resolve --outcome applied" in result.rejected[0]["error"]
    # Never sent, so it may also be dropped.
    assert mb.drop(world.store, ENTRY, by="operator")["state"] == "superseded"


def test_gap_fill_below_the_stop_is_rejected_not_sent(world):
    world.memory.theses[TH]["exit"]["stop_loss"] = 13.0
    entered(world)
    mb.plan(world.store)
    result = mb.apply(world.store, world.memory)
    assert world.memory.calls == []
    assert "gap fill" in result.rejected[0]["error"]


def test_memory_hold_reason_is_kept_until_memory_changes(world):
    world.memory = FakeMemory()
    entered(world)
    mb.plan(world.store)
    mb.apply(world.store, world.memory)
    mb.plan(world.store)
    row = world.store.conn.execute("SELECT state, hold_reason FROM memory_ops").fetchone()
    assert row["state"] == "normalized" and "missing memory" in row["hold_reason"]
    logged = world.store.conn.execute("SELECT COUNT(*) FROM memory_op_log").fetchone()[0]
    mb.apply(world.store, world.memory)
    assert world.store.conn.execute("SELECT COUNT(*) FROM memory_op_log").fetchone()[0] == logged
    world.memory.theses[TH] = thesis(TH)  # registered now
    mb.apply(world.store, world.memory)
    assert world.ops()[ENTRY] == "applied"


def test_wrong_memory_dir_after_a_stop_keeps_the_call_in_flight(world):
    entered(world)
    mb.plan(world.store)
    world.memory.stop_after = 1
    with pytest.raises(Stop):
        mb.apply(world.store, world.memory)
    right = world.memory
    mb.apply(world.store, FakeMemory())  # pointed at an empty memory dir by mistake
    assert world.ops()[ENTRY] == "in_flight"
    mb.apply(world.store, right)
    assert world.ops()[ENTRY] == "applied"
    assert len(right.calls) == 1


def test_fill_order_uses_instants_not_text(world):
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled"),
                          order(ORDER_B, qty="5", filled="5", status="filled")],
                  activities=[fill("f-1", qty="10", when="2026-12-01T15:00:00.5Z"),
                              fill("f-2", order_id=ORDER_B, qty="5", when="2026-12-01T15:00:00Z")])
    world.link(("order", ORDER_A), ("thesis", TH))
    world.link(("order", ORDER_B), ("thesis", TH))
    report = mb.plan(world.store)
    # ORDER_B filled first (…:00Z is earlier than …:00.5Z), so it is the entry.
    assert report.created == [f"{TH}:open_position:{SCOPE}/{ORDER_B}"]


def test_status_is_not_matched_when_linked_fills_never_reached_memory(world):
    # A linked round trip, plan never run, memory still ENTRY_READY, broker flat.
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled"),
                          sell_order(ORDER_SELL, qty="10", filled="10")],
                  activities=ENTRY_FILLS + [fill("s-1", order_id=ORDER_SELL, side="sell", qty="10",
                                                 when="2026-12-02T15:00:00Z")],
                  positions=[])
    world.link(("order", ORDER_A), ("thesis", TH))
    world.link(("order", ORDER_SELL), ("thesis", TH))
    (group,) = mb.status(world.store, world.memory)["groups"]
    assert group["status"] == "unverifiable"
    assert any("not reflected" in r for r in group["unverified_because"])
    assert any("ENTRY_READY in memory although fills" in r for r in group["unverified_because"])


def test_other_open_thesis_on_the_ticker_makes_status_unverifiable(world):
    other = thesis(TH2, status="ACTIVE")
    world.memory.theses[TH2] = other
    entered(world, positions=[{"symbol": "FICTA", "qty": "10"}])
    mb.plan(world.store)
    mb.apply(world.store, world.memory)
    (group,) = mb.status(world.store, world.memory)["groups"]
    assert group["status"] == "unverifiable"
    assert any(TH2 in r for r in group["unverified_because"])


def test_status_clears_the_lock_fd_it_handed_to_the_client(world):
    class Client(FakeMemory):
        inherit_fds: tuple = ()

        def get(self, thesis_id):  # noqa: ANN001, ANN201
            self.seen = self.inherit_fds
            return super().get(thesis_id)

    client = Client(thesis(TH))
    entered(world, positions=[{"symbol": "FICTA", "qty": "10"}])
    mb.plan(world.store)
    mb.apply(world.store, client)
    assert client.inherit_fds == ()
    mb.status(world.store, client)
    assert client.inherit_fds == ()
    assert client.seen == ()  # the comparison read ran after the lock was released


# -- second review ---------------------------------------------------------------------


def test_link_to_a_second_thesis_after_derivation_stops_the_pending_entry(world):
    world.memory.theses[TH2] = thesis(TH2)
    entered(world)
    mb.plan(world.store)
    assert world.ops()[ENTRY] == "pending"
    world.capture(orders=[sell_order(ORDER_SELL, qty="3", filled="3")],
                  activities=[fill("s-1", order_id=ORDER_SELL, side="sell", qty="3", when="2026-12-03T15:00:00Z")])
    world.link(("order", ORDER_SELL), ("thesis", TH2))
    mb.plan(world.store)
    mb.apply(world.store, world.memory)
    assert world.memory.calls == []
    assert world.ops()[ENTRY] == "normalized"


def test_dropped_entry_is_derived_again_under_a_new_key(world):
    entered(world)
    mb.plan(world.store)
    mb.drop(world.store, ENTRY, by="operator", note="checking")
    report = mb.plan(world.store)
    assert report.created == [f"{ENTRY}#2"]
    assert mb.plan(world.store).created == []
    mb.apply(world.store, world.memory)
    assert len(world.memory.calls) == 1


def test_dropped_entry_with_changed_fills_does_not_break_plan(world):
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled")], activities=ENTRY_FILLS)
    link = world.store.link(("order", ORDER_A), ("thesis", TH), created_by="operator")
    mb.plan(world.store)
    mb.drop(world.store, ENTRY, by="operator")
    world.store.retract_link(link["link_id"], retracted_by="operator")
    world.link(("fill", f"{SCOPE}/f-1"), ("thesis", TH))
    report = mb.plan(world.store)  # must not raise
    assert report.created == []
    assert "only 4 of the 10" in report.held[0]["reason"]


def test_partly_linked_entry_order_is_held(world):
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled")], activities=ENTRY_FILLS)
    world.link(("fill", f"{SCOPE}/f-1"), ("thesis", TH))
    report = mb.plan(world.store)
    assert report.created == []
    assert "only 4 of the 10" in report.held[0]["reason"]


def test_stuck_in_flight_is_reported_and_can_be_resolved(world):
    entered(world)
    mb.plan(world.store)
    world.memory.stop_after = 1
    with pytest.raises(Stop):
        mb.apply(world.store, world.memory)
    result = mb.apply(world.store, FakeMemory())  # thesis gone from this memory dir
    assert result.unknown and "still in flight" in result.unknown[0]["detail"]
    resolved = mb.resolve(world.store, ENTRY, applied=True, by="operator", note="checked the right dir")
    assert resolved["state"] == "applied"


def test_refused_call_can_be_dropped(world):
    entered(world)
    mb.plan(world.store)
    world.memory.refuse = "ERROR: refused (test)"
    mb.apply(world.store, world.memory)
    assert world.ops()[ENTRY] == "rejected"
    assert mb.drop(world.store, ENTRY, by="operator")["state"] == "superseded"


def test_newer_unusable_capture_makes_positions_stale(world):
    entered(world, positions=[{"symbol": "FICTA", "qty": "10"}])
    mb.plan(world.store)
    mb.apply(world.store, world.memory)
    make_capture(world.caps, "cap-late", orders=[], activities=[], status="partial",
                 received_at="2026-12-09T21:00:00Z")
    ingest_capture(world.store, world.caps / "cap-late")
    (group,) = mb.status(world.store, world.memory)["groups"]
    assert group["status"] == "unverifiable"
    assert any("may be out of date" in r for r in group["unverified_because"])


# -- code review of main fc9e362 (FIX-R1) -------------------------------------------------


def test_retracting_one_fill_link_holds_the_entry_derived_from_both(world):
    # Review finding 1: 4 + 6 shares linked fill by fill, an entry of 10 derived,
    # then the 6-share link retracted. The old union check still saw {TH} and sent 10.
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled")], activities=ENTRY_FILLS)
    world.link(("fill", f"{SCOPE}/f-1"), ("thesis", TH))
    six = world.store.link(("fill", f"{SCOPE}/f-2"), ("thesis", TH), created_by="operator")
    assert mb.plan(world.store).created == [ENTRY]
    assert world.ops()[ENTRY] == "pending"
    world.store.retract_link(six["link_id"], retracted_by="operator", note="belongs elsewhere")
    report = mb.plan(world.store)
    assert [u["fill"] for u in report.unassigned] == [f"{SCOPE}/f-2"]
    assert world.ops()[ENTRY] == "normalized"
    result = mb.apply(world.store, world.memory)
    assert world.memory.calls == []
    (held,) = [h for h in result.held if h["op"] == ENTRY]
    assert f"{SCOPE}/f-2" in held["reason"]
    assert "memory drop" in held["reason"]
    # Dropping it and planning again derives nothing from the 4 shares alone.
    mb.drop(world.store, ENTRY, by="operator")
    again = mb.plan(world.store)
    assert again.created == []
    assert "only 4 of the 10" in again.held[0]["reason"]


def test_one_fill_linked_to_a_second_thesis_holds_the_entry(world):
    world.memory.theses[TH2] = thesis(TH2)
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled")], activities=ENTRY_FILLS)
    world.link(("fill", f"{SCOPE}/f-1"), ("thesis", TH))
    world.link(("fill", f"{SCOPE}/f-2"), ("thesis", TH))
    mb.plan(world.store)
    world.link(("fill", f"{SCOPE}/f-2"), ("thesis", TH2))
    result = mb.apply(world.store, world.memory)
    assert world.memory.calls == []
    assert world.ops()[ENTRY] == "normalized"
    (held,) = [h for h in result.held if h["op"] == ENTRY]
    assert f"{SCOPE}/f-2 is linked to {TH}, {TH2}" in held["reason"]


class RetractOnRead(FakeMemory):
    """Another process retracts a link after apply's refresh, while apply reads the thesis."""

    def __init__(self, world: World, link_id: str) -> None:
        super().__init__(thesis(TH))
        self.world, self.link_id = world, link_id

    def get(self, thesis_id: str) -> dict:
        if self.link_id:
            self.world.store.retract_link(self.link_id, retracted_by="operator")
            self.link_id = ""
        return super().get(thesis_id)


def test_link_retracted_just_before_the_send_is_not_sent(world):
    world.capture(orders=[order(ORDER_A, qty="10", filled="10", status="filled")], activities=ENTRY_FILLS)
    world.link(("fill", f"{SCOPE}/f-1"), ("thesis", TH))
    six = world.store.link(("fill", f"{SCOPE}/f-2"), ("thesis", TH), created_by="operator")
    mb.plan(world.store)
    memory = RetractOnRead(world, six["link_id"])
    result = mb.apply(world.store, memory)
    assert memory.calls == []
    assert world.ops()[ENTRY] == "normalized"
    assert any(f"{SCOPE}/f-2" in h["reason"] for h in result.held)


def test_retracting_a_trim_fill_link_holds_the_trim(world):
    entered(world)
    world.capture(orders=[sell_order(ORDER_SELL, qty="3", filled="3")],
                  activities=[fill("s-1", order_id=ORDER_SELL, side="sell", qty="3", when="2026-12-03T15:00:00Z")])
    link = world.store.link(("fill", f"{SCOPE}/s-1"), ("thesis", TH), created_by="operator")
    mb.plan(world.store)
    world.store.retract_link(link["link_id"], retracted_by="operator")
    mb.apply(world.store, world.memory)
    assert [c[0] for c in world.memory.calls] == ["open_position"]
    assert world.ops()[f"{TH}:trim:{SCOPE}/s-1"] == "normalized"


def _sold_out(world: World) -> None:
    entered(world)
    world.capture(orders=[sell_order(ORDER_SELL, qty="10", filled="10")],
                  activities=[fill("s-1", order_id=ORDER_SELL, side="sell", qty="10", price="14",
                                   when="2026-12-03T15:00:00Z")], positions=[])
    world.link(("order", ORDER_SELL), ("thesis", TH))
    mb.plan(world.store)
    world.memory.stop_after = 2  # the trim that sells the rest is written, then the process stops
    with pytest.raises(Stop):
        mb.apply(world.store, world.memory)
    assert world.ops()[f"{TH}:trim:{SCOPE}/s-1"] == "in_flight"
    assert world.memory.theses[TH]["status"] == "CLOSED"


@pytest.mark.parametrize("first", ["apply", "status"])
def test_stop_after_the_full_exit_recovers(world, first):
    # Review finding 2: shares_remaining 0 after the full exit was read as missing (NaN).
    _sold_out(world)
    if first == "apply":
        result = mb.apply(world.store, world.memory)
        assert result.recovered[0]["state"] == "applied"
    report = mb.status(world.store, world.memory)
    assert world.ops()[f"{TH}:trim:{SCOPE}/s-1"] == "applied"
    assert [c[0] for c in world.memory.calls] == ["open_position", "trim"]
    (group,) = report["groups"]
    assert group["memory_qty"] == "0"
    assert group["status"] == "matched", group


def test_missing_shares_remaining_after_a_trim_is_not_applied(world):
    # None (missing) and 0 are different: a thesis without shares_remaining is not this trim's result.
    _sold_out(world)
    del world.memory.theses[TH]["position"]["shares_remaining"]
    result = mb.apply(world.store, world.memory)
    assert result.recovered[0]["state"] == "unknown"


# -- code review of main fc9e362 (FIX-R2): conflicting fills, accounts with no fills ------


ONE_ORDER = [order(ORDER_A, qty="10", filled="10", status="filled")]


def _conflicting_fill(world: World, *, link_first: bool = True) -> None:
    """The same fill id f-1 arrives as 10 @ 12.50, then as 10 @ 15.00."""
    world.capture(orders=ONE_ORDER, activities=[fill("f-1", qty="10", price="12.5")],
                  positions=[{"symbol": "FICTA", "qty": "10"}])
    if link_first:
        world.link(("order", ORDER_A), ("thesis", TH))
    world.capture(orders=ONE_ORDER, activities=[fill("f-1", qty="10", price="15")],
                  positions=[{"symbol": "FICTA", "qty": "10"}])
    conflicts = world.store.conn.execute("SELECT * FROM conflicts WHERE kind = 'fill'").fetchall()
    assert len(conflicts) == 1  # ingest keeps both versions: the row as first seen, the other in conflicts


def _resolve_conflict(world: World, *, keep: str, key: str = "res-1") -> None:
    row = world.store.conn.execute("SELECT * FROM conflicts WHERE kind = 'fill'").fetchone()
    world.store.record_event(key, mb.CONFLICT_RESOLUTION_KIND, {
        "conflict_kind": "fill", "identity": row["identity"],
        "keep_sha256": row["kept_sha256"] if keep == "kept" else row["seen_sha256"],
        "rejected_sha256": [row["seen_sha256"] if keep == "kept" else row["kept_sha256"]],
        "by": "operator", "note": "checked the broker statement"})


def test_conflicting_fill_holds_the_plan_and_the_apply(world):
    # Review finding 3: plan said nothing, apply sent 12.50, status said matched.
    _conflicting_fill(world)
    report = mb.plan(world.store)
    assert report.created == []
    assert report.held and all("conflicting" in h["reason"] for h in report.held)
    assert report.held[0]["fill"] == f"{SCOPE}/f-1"
    result = mb.apply(world.store, world.memory)
    assert world.memory.calls == []
    assert result.applied == []
    (group,) = mb.status(world.store, world.memory)["groups"]
    assert group["status"] == "unverifiable"
    assert any("conflicting" in r for r in group["unverified_because"])


def test_conflict_after_the_op_was_derived_holds_the_pending_op(world):
    world.capture(orders=ONE_ORDER, activities=[fill("f-1", qty="10", price="12.5")])
    world.link(("order", ORDER_A), ("thesis", TH))
    assert mb.plan(world.store).created == [ENTRY]
    world.capture(orders=ONE_ORDER, activities=[fill("f-1", qty="10", price="15")])
    report = mb.plan(world.store)
    assert world.ops()[ENTRY] == "normalized"
    assert any(h.get("op") == ENTRY and "conflicting" in h["reason"] for h in report.held)
    result = mb.apply(world.store, world.memory)
    assert world.memory.calls == []
    (held,) = [h for h in result.held if h["op"] == ENTRY]
    assert "conflicting" in held["reason"]
    assert mb.CONFLICT_RESOLUTION_KIND in held["reason"]  # says how to settle it


def test_conflict_settled_by_a_recorded_decision_lets_the_entry_through(world):
    _conflicting_fill(world)
    _resolve_conflict(world, keep="kept")
    assert mb.plan(world.store).created == [ENTRY]
    mb.apply(world.store, world.memory)
    assert world.memory.calls[0][2]["price"] == "12.5"
    (group,) = mb.status(world.store, world.memory)["groups"]
    assert group["status"] == "matched", group


def test_conflict_settled_for_the_later_version_stays_held(world):
    # The stored fill row is immutable and holds the first version; it cannot carry 15.00.
    _conflicting_fill(world)
    _resolve_conflict(world, keep="seen")
    report = mb.plan(world.store)
    assert report.created == []
    assert any("by hand" in h["reason"] for h in report.held)
    mb.apply(world.store, world.memory)
    assert world.memory.calls == []
    (group,) = mb.status(world.store, world.memory)["groups"]
    assert group["status"] == "unverifiable"


def test_a_decision_covers_only_the_versions_it_names(world):
    _conflicting_fill(world)
    _resolve_conflict(world, keep="kept")
    world.capture(orders=ONE_ORDER, activities=[fill("f-1", qty="10", price="16")])  # a third version
    report = mb.plan(world.store)
    assert report.created == []
    assert any("conflicting" in h["reason"] for h in report.held)


def test_conflicting_trim_fill_is_held(world):
    entered(world)
    sell = [sell_order(ORDER_SELL, qty="3", filled="3")]
    world.capture(orders=sell, activities=[fill("s-1", order_id=ORDER_SELL, side="sell", qty="3",
                                                when="2026-12-03T15:00:00Z")])
    world.capture(orders=sell, activities=[fill("s-1", order_id=ORDER_SELL, side="sell", qty="3", price="13",
                                                when="2026-12-03T15:00:00Z")])
    world.link(("order", ORDER_SELL), ("thesis", TH))
    report = mb.plan(world.store)
    assert f"{TH}:trim:{SCOPE}/s-1" not in report.created
    assert any(h["fill"] == f"{SCOPE}/s-1" and "conflicting" in h["reason"] for h in report.held)
    mb.apply(world.store, world.memory)
    assert [c[0] for c in world.memory.calls] == ["open_position"]


@pytest.mark.parametrize("derived_first", [False, True])
def test_later_sell_waits_while_an_earlier_sell_is_in_conflict(world, derived_first):
    # Independent review: s-2 (clean) must not be trimmed while s-1 (earlier) is unsettled.
    entered(world)
    s1 = fill("s-1", order_id=ORDER_SELL, side="sell", qty="3", when="2026-12-03T15:00:00Z")
    s2 = fill("s-2", order_id=ORDER_SELL2, side="sell", qty="2", when="2026-12-04T15:00:00Z")
    orders = [sell_order(ORDER_SELL, qty="3", filled="3"), sell_order(ORDER_SELL2, qty="2", filled="2")]
    world.link(("order", ORDER_A), ("thesis", TH))
    if derived_first:
        world.capture(orders=orders, activities=[s1, s2])
        world.link(("order", ORDER_SELL), ("thesis", TH))
        world.link(("order", ORDER_SELL2), ("thesis", TH))
        mb.plan(world.store)
        world.capture(orders=orders, activities=[dict(s1, price="13")])
    else:
        world.capture(orders=orders, activities=[s1, s2])
        world.capture(orders=orders, activities=[dict(s1, price="13")])
        world.link(("order", ORDER_SELL), ("thesis", TH))
        world.link(("order", ORDER_SELL2), ("thesis", TH))
    report = mb.plan(world.store)
    assert any(h["fill"] == f"{SCOPE}/s-2" for h in report.held) or \
        world.ops().get(f"{TH}:trim:{SCOPE}/s-2") in (None, "normalized")
    mb.apply(world.store, world.memory)
    assert [c[0] for c in world.memory.calls] == ["open_position"]


def test_decision_without_a_person_does_not_settle(world):
    _conflicting_fill(world)
    row = world.store.conn.execute("SELECT * FROM conflicts WHERE kind = 'fill'").fetchone()
    world.store.record_event("res-x", mb.CONFLICT_RESOLUTION_KIND, {
        "conflict_kind": "fill", "identity": row["identity"], "keep_sha256": row["kept_sha256"],
        "rejected_sha256": [row["seen_sha256"]]})
    assert mb.plan(world.store).created == []


def test_account_with_only_unattributable_captures_is_noted(world):
    entered(world, positions=[{"symbol": "FICTA", "qty": "10"}])
    make_capture(world.caps, "cap-b", orders=[], activities=[], account_id=OTHER_ACCOUNT_ID, status="partial",
                 recheck=None, extra_files={"positions-001.json": ("positions", [{"symbol": "FICTB", "qty": "500"}])})
    ingest_capture(world.store, world.caps / "cap-b")
    report = mb.status(world.store, world.memory)
    assert report["unmanaged_holdings"] == []
    assert any(OTHER_ACCOUNT_ID in n and "not attributable" in n for n in report["notes"])


def test_account_with_holdings_but_no_fills_is_reported(world):
    # Review finding 4: account B (500 FICTB, no fills in the window) vanished from status.
    entered(world, positions=[{"symbol": "FICTA", "qty": "10"}])
    mb.plan(world.store)
    mb.apply(world.store, world.memory)
    make_capture(world.caps, "cap-b", orders=[], activities=[], account_id=OTHER_ACCOUNT_ID,
                 extra_files={"positions-001.json": ("positions", [{"symbol": "FICTB", "qty": "500"}])})
    ingest_capture(world.store, world.caps / "cap-b")
    report = mb.status(world.store, world.memory)
    (group,) = report["groups"]
    assert group["status"] == "matched"
    (unmanaged,) = report["unmanaged_holdings"]
    assert (unmanaged["scope"], unmanaged["symbol"], unmanaged["broker_qty"]) == (
        f"alpaca/paper/{OTHER_ACCOUNT_ID}", "FICTB", "500")
    assert "no managed thesis" in unmanaged["note"]


def test_account_with_no_usable_positions_and_no_fills_is_noted(world):
    entered(world, positions=[{"symbol": "FICTA", "qty": "10"}])
    make_capture(world.caps, "cap-b", orders=[], activities=[], account_id=OTHER_ACCOUNT_ID)  # no positions read
    ingest_capture(world.store, world.caps / "cap-b")
    report = mb.status(world.store, world.memory)
    assert any(OTHER_ACCOUNT_ID in n and "did not read positions" in n for n in report["notes"])
