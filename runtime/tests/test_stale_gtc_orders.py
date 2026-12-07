"""FIX-R3: orders older than the capture window still reach their final state.

A GTC order submitted before ``orders_days`` is read through ``status=open``
while it is live. Once it fills, is canceled or expires, it drops out of both
list queries. The capture then reads it by id: every stored order that is
not final, and every order a new fill refers to. All Alpaca traffic goes to
the fake transport; nothing here reaches a real endpoint.
"""
from __future__ import annotations

import json
import os
import shutil
from datetime import timedelta

import pytest
from conftest import require_alpaca

require_alpaca()

from alpaca_fakes import ACCOUNT_ID, CREDS, FakeAlpaca  # noqa: E402
from memory_fakes import FakeMemory, thesis  # noqa: E402
from test_alpaca_observe import Clock, capture, settings  # noqa: E402

from hermes_trading_runtime import memory_bridge as mb  # noqa: E402
from hermes_trading_runtime.adapters.alpaca import CaptureOptions, run_capture  # noqa: E402
from hermes_trading_runtime.adapters.alpaca.transport import MutationRefused, check_request  # noqa: E402
from hermes_trading_runtime.ingest import ingest_capture  # noqa: E402
from hermes_trading_runtime.store import Store  # noqa: E402

TH = "th_ficta_test_001"
OLD_ID = "bbbbbbbb-0000-0000-0000-00000000000a"
OTHER_ID = "bbbbbbbb-0000-0000-0000-00000000000b"
HOST = "paper-api.alpaca.markets"


def gtc(status: str = "new", filled: str = "0", oid: str = OLD_ID) -> dict:
    return {"id": oid, "client_order_id": "gtc-from-june", "symbol": "FICTA", "side": "buy", "qty": "10",
            "filled_qty": filled, "status": status, "time_in_force": "gtc",
            "submitted_at": "2026-06-01T15:00:00Z", "legs": None}


FILL = {"id": "20261205000000000::f1", "activity_type": "FILL", "type": "fill", "symbol": "FICTA", "qty": "10",
        "cum_qty": "10", "leaves_qty": "0", "side": "buy", "price": "12.5",
        "transaction_time": "2026-12-05T15:00:01Z", "order_id": OLD_ID}


@pytest.fixture
def state(tmp_path):
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


def live_then(final: dict | None, *, activities: list | None = None, order_route: object = None) -> tuple:
    """Two fakes: the first sees the old GTC order live, the second after it left both list queries."""
    first = FakeAlpaca({"/v2/orders": lambda q: [gtc()] if q.get("status") == "open" else [],
                        "/v2/account/activities": []})
    second = FakeAlpaca({"/v2/orders": [], "/v2/account/activities": activities or []})
    if order_route is not None:
        second.set(f"/v2/orders/{OLD_ID}", order_route)
    elif final is not None:
        second.set(f"/v2/orders/{OLD_ID}", final)
    return first, second


def stored_order(store: Store, oid: str = OLD_ID):
    return store.conn.execute("SELECT status, filled_qty FROM orders WHERE order_id = ?", (oid,)).fetchone()


def test_old_gtc_order_filled_after_the_window_reaches_memory(state):
    # The reproduction from review finding 5, end to end.
    first, second = live_then(gtc("filled", "10"), activities=[FILL])
    store = Store(state)
    r1 = capture(state, first)
    assert r1.status == "complete"
    ingest_capture(store, r1.capture_dir)
    store.link(("order", OLD_ID), ("thesis", TH), created_by="operator")
    assert dict(stored_order(store)) == {"status": "new", "filled_qty": "0"}

    r2 = capture(state, second)
    assert r2.status == "complete"
    assert ("GET", f"/v2/orders/{OLD_ID}") in {(m, p) for m, p, _ in second.requests}
    report = ingest_capture(store, r2.capture_dir)
    assert report.fills_new == 1
    assert dict(stored_order(store)) == {"status": "filled", "filled_qty": "10"}
    assert report.fill_gaps == []

    plan = mb.plan(store)
    assert plan.held == []
    assert len(plan.created) == 1 and plan.created[0].startswith(f"{TH}:open_position:")
    memory = FakeMemory(thesis(TH))
    assert len(mb.apply(store, memory).applied) == 1


def test_stored_open_order_canceled_without_a_fill_is_read_by_id(state):
    first, second = live_then(gtc("canceled"))
    store = Store(state)
    first_dir = capture(state, first).capture_dir
    ingest_capture(store, first_dir)
    shutil.rmtree(first_dir)  # the store alone must be enough
    r2 = capture(state, second)
    assert r2.status == "complete"
    by_id = r2.manifest["operations"]["orders"]["by_id"]
    assert by_id["sources"] == {OLD_ID: ["store"]}
    assert (by_id["store"], by_id["previous_capture"]) == ("read", None)
    ingest_capture(store, r2.capture_dir)
    assert stored_order(store)["status"] == "canceled"


def test_previous_capture_alone_tracks_the_order_with_a_readable_store(state):
    # The order was captured but never ingested: only the previous manifest knows it.
    first, second = live_then(gtc("expired"))
    Store(state)  # an empty, readable store
    r1 = capture_at(state, first, 1)
    r2 = capture_at(state, second, 2)
    assert r2.status == "complete"
    by_id = r2.manifest["operations"]["orders"]["by_id"]
    assert by_id["store"] == "read"
    assert by_id["previous_capture"] == r1.capture_dir.name
    assert by_id["sources"] == {OLD_ID: ["previous_capture"]}


def test_order_named_by_a_fill_is_read_without_a_store(state):
    # No store yet: the fill alone is enough to look the order up.
    _, second = live_then(gtc("filled", "10"), activities=[FILL])
    r = capture(state, second)
    assert r.status == "complete"
    by_id = r.manifest["operations"]["orders"]["by_id"]
    assert by_id["requested"] == [OLD_ID]
    assert by_id["sources"][OLD_ID] == ["fill"]
    assert by_id["store"] == "absent"
    assert r.manifest["summary"]["unresolved_orders"] == []


def test_failed_lookup_makes_the_capture_partial(state):
    first, second = live_then(None, activities=[FILL], order_route=(500, {"message": "boom"}))
    store = Store(state)
    ingest_capture(store, capture(state, first).capture_dir)
    r2 = capture(state, second, max_attempts=1)
    assert r2.status == "partial"
    assert r2.manifest["complete"] is False
    orders = r2.manifest["operations"]["orders"]
    assert orders["complete"] is False
    assert orders["by_id"]["failed"][0]["order_id"] == OLD_ID


def test_unknown_order_id_is_partial_not_complete(state):
    _, second = live_then(None, activities=[FILL], order_route=(404, {"message": "order not found"}))
    r = capture(state, second, max_attempts=1)
    assert r.status == "partial"
    assert r.manifest["operations"]["orders"]["by_id"]["failed"][0]["error"]["http_status"] == 404


def test_order_already_final_in_the_lists_is_not_read_again(state):
    fake = FakeAlpaca({"/v2/orders": [gtc("filled", "10") | {"submitted_at": "2026-12-05T15:00:00Z"}],
                       "/v2/account/activities": [FILL]})
    r = capture(state, fake)
    assert r.status == "complete"
    assert r.manifest["operations"]["orders"]["by_id"]["requested"] == []
    assert not [p for p in fake.paths() if p.startswith("/v2/orders/")]


def test_store_order_of_another_account_is_not_read(state):
    first = FakeAlpaca({"/v2/orders": lambda q: [gtc(oid=OTHER_ID)] if q.get("status") == "open" else [],
                        "/v2/account/activities": []})
    store = Store(state)
    first_dir = capture(state, first).capture_dir
    ingest_capture(store, first_dir)
    shutil.rmtree(first_dir)  # only the store remembers the order now
    store.conn.execute("UPDATE orders SET account_id = 'someone-else' WHERE order_id = ?", (OTHER_ID,))
    r = capture(state, FakeAlpaca({"/v2/orders": [], "/v2/account/activities": []}))
    assert r.status == "complete"
    by_id = r.manifest["operations"]["orders"]["by_id"]
    assert (by_id["store"], by_id["previous_capture"], by_id["requested"]) == ("read", None, [])


def test_previous_capture_tracks_the_order_when_the_store_is_unreadable(state):
    # The capture runs as the broker adapter's user, who may not read the store.
    first, second = live_then(gtc("expired"))
    r1 = capture(state, first)
    (state / "runs").mkdir(mode=0o700, exist_ok=True)
    (state / "runs" / "store.sqlite3").write_bytes(b"not a database")
    r2 = capture(state, second)
    assert r2.status == "complete"
    by_id = r2.manifest["operations"]["orders"]["by_id"]
    assert by_id["store"] == "unreadable"
    assert by_id["previous_capture"] == r1.capture_dir.name
    assert by_id["sources"] == {OLD_ID: ["previous_capture"]}
    assert r2.manifest["summary"]["unresolved_orders"] == []


def capture_at(state, fake: FakeAlpaca, hours: int, **opts):  # noqa: ANN003
    """A capture one or more hours after NOW, so capture ids sort in time order."""
    clock = Clock()
    clock.t += timedelta(hours=hours)
    return run_capture(settings(), CREDS, state, transport=fake, now=clock, sleep=lambda _: None,
                       options=CaptureOptions(**opts))


CURSOR = f"raw/alpaca/cursors/alpaca-paper-{ACCOUNT_ID}.json"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
def test_runs_directory_of_another_user_is_unreadable_not_a_crash(state):
    first, second = live_then(gtc("canceled"))
    capture_at(state, first, 1)
    runs = state / "runs"
    runs.mkdir(mode=0o700)
    runs.chmod(0)
    try:
        r2 = capture_at(state, second, 2)
    finally:
        runs.chmod(0o700)
    assert r2.status == "complete"
    by_id = r2.manifest["operations"]["orders"]["by_id"]
    assert by_id["store"] == "unreadable"
    assert by_id["read"] == [OLD_ID]


def test_failed_fill_lookup_keeps_the_cursor_and_the_next_capture_retries(state):
    _, failing = live_then(None, activities=[FILL], order_route=(503, {"message": "busy"}))
    r1 = capture_at(state, failing, 1, max_attempts=1)
    assert r1.status == "partial"
    assert r1.cursor_after is None
    assert not (state / CURSOR).exists()
    # Nothing in the store, and the failed id is the only trace: the fill comes back.
    _, healthy = live_then(gtc("filled", "10"), activities=[FILL])
    r2 = capture_at(state, healthy, 2)
    assert r2.status == "complete"
    assert r2.manifest["operations"]["orders"]["by_id"]["read"] == [OLD_ID]
    assert json.loads((state / CURSOR).read_text())["activities_page_token"] == FILL["id"]


def test_failed_id_is_carried_forward_without_freezing_the_previous_capture(state):
    poison = "bbbbbbbb-0000-0000-0000-0000000000ff"
    newer = gtc(oid=OTHER_ID)
    # Capture 1: lists complete, one stored-open id keeps failing by id.
    first = FakeAlpaca({"/v2/orders": lambda q: [gtc(oid=poison)] if q.get("status") == "open" else [],
                        "/v2/account/activities": []})
    capture_at(state, first, 1)
    second = FakeAlpaca({"/v2/orders": lambda q: [newer] if q.get("status") == "open" else [],
                         "/v2/account/activities": [], f"/v2/orders/{poison}": (404, {"message": "gone"})})
    r2 = capture_at(state, second, 2, max_attempts=1)
    assert r2.status == "partial"
    assert r2.manifest["operations"]["orders"]["lists_complete"] is True
    # Capture 3: both the poison id and the order first seen in capture 2 are still tracked.
    third = FakeAlpaca({"/v2/orders": [], "/v2/account/activities": [],
                        f"/v2/orders/{poison}": (404, {"message": "gone"}),
                        f"/v2/orders/{OTHER_ID}": gtc("expired", oid=OTHER_ID)})
    r3 = capture_at(state, third, 3, max_attempts=1)
    by_id = r3.manifest["operations"]["orders"]["by_id"]
    assert by_id["previous_capture"] == r2.capture_dir.name
    assert by_id["requested"] == sorted([poison, OTHER_ID])
    assert by_id["read"] == [OTHER_ID]


def test_fill_after_an_open_list_copy_reads_the_order_again(state):
    # Still open when the lists were read, filled before the activities read.
    fake = FakeAlpaca({"/v2/orders": lambda q: [gtc()] if q.get("status") == "open" else [],
                       "/v2/account/activities": [FILL], f"/v2/orders/{OLD_ID}": gtc("filled", "10")})
    r = capture(state, fake)
    assert r.status == "complete"
    assert r.manifest["operations"]["orders"]["by_id"]["sources"] == {OLD_ID: ["fill"]}
    store = Store(state)
    ingest_capture(store, r.capture_dir)
    assert dict(stored_order(store)) == {"status": "filled", "filled_qty": "10"}
    assert r.manifest["summary"]["unresolved_orders"] == []


def test_response_for_another_order_is_kept_but_not_ingested(state):
    _, second = live_then(None, activities=[FILL], order_route=gtc("filled", "10", oid=OTHER_ID))
    r = capture(state, second)
    assert r.status == "partial"
    ops = {f["operation"] for f in r.manifest["files"]}
    assert "orders-by-id-rejected" in ops and "orders-by-id" not in ops
    store = Store(state)
    ingest_capture(store, r.capture_dir)
    assert stored_order(store, OTHER_ID) is None


def test_incomplete_lists_skip_the_lookups_and_keep_the_cursor(state):
    fake = FakeAlpaca({"/v2/orders": (500, {"message": "down"}), "/v2/account/activities": [FILL]})
    r = capture(state, fake, max_attempts=1)
    assert r.status == "partial"
    by_id = r.manifest["operations"]["orders"]["by_id"]
    assert by_id["skipped"] and by_id["unresolved"] == [OLD_ID]
    assert not [p for p in fake.paths() if p.startswith("/v2/orders/")]
    assert not (state / CURSOR).exists()


def test_order_read_by_id_is_not_tracked_again(state):
    first, second = live_then(gtc("canceled"))
    capture_at(state, first, 1)
    assert capture_at(state, second, 2).manifest["operations"]["orders"]["by_id"]["read"] == [OLD_ID]
    third = FakeAlpaca({"/v2/orders": [], "/v2/account/activities": []})
    r3 = capture_at(state, third, 3)
    assert r3.manifest["operations"]["orders"]["by_id"]["requested"] == []
    assert not [p for p in third.paths() if p.startswith("/v2/orders/")]


def test_lookup_runs_only_when_orders_are_captured(state):
    fake = FakeAlpaca({"/v2/account/activities": [FILL]})
    r = capture(state, fake, operations=("activities",))
    assert r.status == "complete"
    assert not [p for p in fake.paths() if p.startswith("/v2/orders")]


def test_by_id_response_is_saved_raw_and_ingested(state):
    _, second = live_then(gtc("filled", "10"), activities=[FILL])
    r = capture(state, second)
    files = [f for f in r.manifest["files"] if f["operation"] == "orders-by-id"]
    assert len(files) == 1
    assert json.loads((r.capture_dir / files[0]["path"]).read_bytes())["id"] == OLD_ID
    store = Store(state)
    ingest_capture(store, r.capture_dir)
    row = store.conn.execute("SELECT account_id, status FROM orders WHERE order_id = ?", (OLD_ID,)).fetchone()
    assert dict(row) == {"account_id": ACCOUNT_ID, "status": "filled"}


@pytest.mark.parametrize("method,path", [
    ("GET", f"/v2/orders/{OLD_ID}"),
])
def test_guard_allows_reading_one_order(method, path):
    check_request(method, f"https://{HOST}{path}", HOST)


@pytest.mark.parametrize("method,path", [
    ("DELETE", f"/v2/orders/{OLD_ID}"),
    ("PATCH", f"/v2/orders/{OLD_ID}"),
    ("POST", "/v2/orders"),
    ("GET", "/v2/orders/not-a-uuid"),
    ("GET", f"/v2/orders/{OLD_ID}/extra"),
    ("GET", "/v2/orders:by_client_order_id"),
    ("GET", f"/v2/orders/{OLD_ID}%2F.."),
])
def test_guard_refuses_everything_else_on_orders(method, path):
    with pytest.raises(MutationRefused):
        check_request(method, f"https://{HOST}{path}", HOST)


def test_guard_refuses_order_by_id_on_market_data_paths():
    # The order-by-id read belongs to the trading allowlist only; a session
    # built with the market data paths must not reach /v2/orders/{id}.
    from hermes_trading_runtime.adapters.alpaca import MARKET_DATA_PATHS
    with pytest.raises(MutationRefused):
        check_request("GET", f"https://{HOST}/v2/orders/{OLD_ID}", HOST, MARKET_DATA_PATHS)


def test_permanent_lookup_failure_does_not_freeze_the_cursor(state):
    # A 404 would fail on every retry: the cursor moves on, the id is carried forward.
    _, gone = live_then(None, activities=[FILL], order_route=(404, {"message": "order not found"}))
    r1 = capture_at(state, gone, 1, max_attempts=1)
    assert r1.status == "partial"
    assert json.loads((state / CURSOR).read_text())["activities_page_token"] == FILL["id"]
    later = FakeAlpaca({"/v2/orders": [], "/v2/account/activities": [],
                        f"/v2/orders/{OLD_ID}": gtc("filled", "10")})
    r2 = capture_at(state, later, 2)
    by_id = r2.manifest["operations"]["orders"]["by_id"]
    assert by_id["sources"] == {OLD_ID: ["previous_capture"]}
    assert by_id["read"] == [OLD_ID]
    assert r2.status == "complete"


def test_stale_open_copy_below_the_cumulative_fill_is_read_again(state):
    # 3 shares filled earlier; a new fill of 2 makes 5, but the listed copy still says 3.
    stale = gtc("partially_filled", "3")
    fresh = gtc("partially_filled", "5")
    second_fill = dict(FILL, id="20261205000000000::f2", qty="2", cum_qty="5", leaves_qty="5")
    fake = FakeAlpaca({"/v2/orders": lambda q: [stale] if q.get("status") == "open" else [],
                       "/v2/account/activities": [second_fill], f"/v2/orders/{OLD_ID}": fresh})
    r = capture(state, fake)
    assert r.status == "complete"
    assert r.manifest["operations"]["orders"]["by_id"]["read"] == [OLD_ID]


def test_open_copy_that_covers_the_fills_is_not_read_again(state):
    current = gtc("partially_filled", "5")
    second_fill = dict(FILL, id="20261205000000000::f2", qty="2", cum_qty="5", leaves_qty="5")
    fake = FakeAlpaca({"/v2/orders": lambda q: [current] if q.get("status") == "open" else [],
                       "/v2/account/activities": [second_fill]})
    r = capture(state, fake)
    assert r.status == "complete"
    assert not [p for p in fake.paths() if p.startswith("/v2/orders/")]
