"""HERMES-04a review fixes: open orders and legs, stale page copies, failure
finalisation, activities coverage without a cursor, timeouts, credentials."""
from __future__ import annotations

import json

import pytest
from conftest import require_alpaca

require_alpaca()

from alpaca_fakes import ACTIVITIES, CREDS, ORDER_FILLED, FakeAlpaca  # noqa: E402
from test_alpaca_observe import NOW, Clock, capture, settings  # noqa: E402

from hermes_trading_runtime.adapters.alpaca import AlpacaObserver, CaptureOptions, run_capture  # noqa: E402
from hermes_trading_runtime.adapters.alpaca.capture import _parse_ts  # noqa: E402
from hermes_trading_runtime.adapters.alpaca.transport import DEFAULT_TIMEOUT  # noqa: E402


@pytest.fixture
def state(tmp_path):
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


# The default fake activities hold a fill for an order these tests do not
# list, which the capture would then read by id (FIX-R3). Keep only the
# dividend so these tests stay about the order lists.
NO_FILLS = [a for a in ACTIVITIES if a["activity_type"] != "FILL"]

OLD_GTC = {"id": "gtc-old", "symbol": "FICTC", "side": "sell", "qty": "5", "filled_qty": "0", "status": "new",
           "time_in_force": "gtc", "submitted_at": "2026-06-01T15:00:00Z", "legs": None}
BRACKET = {
    "id": "parent", "symbol": "FICTA", "side": "buy", "qty": "1", "filled_qty": "1", "status": "filled",
    "order_class": "bracket", "submitted_at": "2026-12-03T15:00:00Z",
    "legs": [
        {"id": "tp", "symbol": "FICTA", "side": "sell", "qty": "1", "filled_qty": "0", "status": "new"},
        {"id": "sl", "symbol": "FICTA", "side": "sell", "qty": "1", "filled_qty": "0", "status": "held"},
    ],
}


def test_old_open_order_outside_the_window_is_read(state):
    def orders(query):
        return [OLD_GTC] if query.get("status") == "open" else [ORDER_FILLED]

    fake = FakeAlpaca({"/v2/orders": orders, "/v2/account/activities": NO_FILLS})
    result = capture(state, fake)
    assert result.status == "complete"
    assert [o["id"] for o in result.manifest["summary"]["unresolved_orders"]] == ["gtc-old"]
    open_reads = [q for _, p, q in fake.requests if p == "/v2/orders" and q.get("status") == "open"]
    assert open_reads and "after" not in open_reads[0]
    assert (result.capture_dir / "orders-open-001.json").is_file()


def test_open_bracket_legs_are_reported(state):
    result = capture(state, FakeAlpaca({"/v2/orders": [BRACKET]}))
    unresolved = {o["id"]: o["status"] for o in result.manifest["summary"]["unresolved_orders"]}
    assert unresolved == {"tp": "new", "sl": "held"}
    assert result.manifest["summary"]["orders_by_status"] == {"filled": 1, "held": 1, "new": 1}


def test_later_copy_of_an_order_replaces_the_earlier(state):
    partial = {"id": "o1", "symbol": "FICTA", "status": "partially_filled", "qty": "2", "filled_qty": "1",
               "submitted_at": "2026-12-01T15:00:00Z"}
    filled = dict(partial, status="filled", filled_qty="2")
    earlier = dict(ORDER_FILLED, id="o0", submitted_at="2026-11-30T15:00:00Z")
    fake = FakeAlpaca({"/v2/account/activities": NO_FILLS})
    # Page 1 is full and ends with o1 still partially filled; the overlapping
    # page 2 returns o1 again, now filled.
    fake.queue("/v2/orders", [earlier, partial])
    fake.set("/v2/orders", lambda q: [] if q.get("status") == "open" else [filled])
    result = capture(state, fake, orders_page_size=2)
    assert result.status == "complete"
    assert result.manifest["summary"]["orders_by_status"] == {"filled": 2}
    assert result.manifest["summary"]["unresolved_orders"] == []
    assert result.manifest["operations"]["orders"]["records"] == 2


def test_numeric_quantities_do_not_lose_the_manifest(state):
    order = dict(OLD_GTC, qty=10.5)
    result = capture(state, FakeAlpaca({"/v2/orders": [order], "/v2/account/activities": NO_FILLS}))
    assert result.status == "complete"
    assert (result.capture_dir / "manifest.json").is_file()
    assert json.loads((result.capture_dir / "manifest.json").read_text())["summary"]["unresolved_orders"][0]["qty"] == "10.5"


def test_bad_timestamp_is_invalid_response_with_manifest(state):
    rows = [dict(ORDER_FILLED, id=f"b{i}", submitted_at="yesterday") for i in range(2)]
    result = capture(state, FakeAlpaca({"/v2/orders": rows}), orders_page_size=2)
    op = result.manifest["operations"]["orders"]
    assert op["status"] == "partial" and op["error"]["kind"] == "invalid_response"
    assert result.status == "partial"
    assert (result.capture_dir / "manifest.json").is_file()


def test_unexpected_error_still_writes_a_failed_manifest_and_keeps_the_cursor(state, monkeypatch):
    first = capture(state, FakeAlpaca())
    import hermes_trading_runtime.adapters.alpaca.capture as cap_mod

    def boom(cap):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(cap_mod, "_summary", boom)
    result = capture(state, FakeAlpaca({"/v2/account/activities": [{"id": "z9", "activity_type": "FILL"}]}))
    assert result.status == "failed"
    manifest = json.loads((result.capture_dir / "manifest.json").read_text())
    assert manifest["error"]["kind"] == "internal_error"
    cursor = next((state / "raw/alpaca/cursors").glob("*.json"))
    assert json.loads(cursor.read_text())["activities_page_token"] == first.cursor_after


def test_corrupt_bindings_file_fails_with_a_manifest(state):
    (state / "raw/alpaca").mkdir(parents=True)
    (state / "raw/alpaca/bindings.json").write_text("{not json")
    result = capture(state, FakeAlpaca())
    assert result.status == "failed"
    assert "bindings.json" in result.manifest["error"]["detail"]


def test_empty_first_capture_anchors_the_next_one(state):
    capture(state, FakeAlpaca({"/v2/account/activities": []}))
    fake = FakeAlpaca({"/v2/account/activities": ACTIVITIES})
    later = run_capture(settings(), CREDS, state, transport=fake, now=Clock(), sleep=lambda s: None)
    queries = [q for _, p, q in fake.requests if p == "/v2/account/activities"]
    # Continues from the previous complete capture (minus a day), not "now - 30 days".
    assert queries[0].get("after") == "2026-12-05"
    assert later.cursor_after == ACTIVITIES[-1]["id"]


def test_parse_ts_keeps_the_offset():
    assert _parse_ts("2026-12-01T15:00:00.123456789Z").isoformat() == "2026-12-01T15:00:00.123456+00:00"
    assert _parse_ts("2026-12-01T10:00:00-05:00").utcoffset().total_seconds() == -5 * 3600


def test_requests_get_a_timeout():
    seen = {}
    fake = FakeAlpaca()
    original = fake.send

    def send(request, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        return original(request, **kwargs)

    fake.send = send
    AlpacaObserver(settings(), CREDS, transport=fake, sleep=lambda s: None).clock()
    assert seen["timeout"] == DEFAULT_TIMEOUT


def test_window_days_must_be_positive():
    with pytest.raises(ValueError):
        CaptureOptions(orders_days=0)
    with pytest.raises(ValueError):
        CaptureOptions(activities_days=-1)


def test_inline_comment_is_not_part_of_the_secret(tmp_path):
    from hermes_trading_runtime.adapters.alpaca import load_credentials

    path = tmp_path / "a.env"
    path.write_text("APCA_API_KEY_ID=KEY # paper key\nAPCA_API_SECRET_KEY='S#1'\n")
    creds = load_credentials(path)
    assert (creds.key_id, creds.secret_key) == ("KEY", "S#1")


assert NOW.tzinfo is not None
