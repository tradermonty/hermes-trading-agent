"""HERMES-04a: Alpaca account observation adapter (read-only).

Every test uses the fake transport in ``alpaca_fakes``; nothing reaches a
real Alpaca endpoint.
"""
from __future__ import annotations

import hashlib
import json
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests

from conftest import require_alpaca  # noqa: E402

require_alpaca()

from alpaca_fakes import (  # noqa: E402
    ACCOUNT_ID,
    ACTIVITIES,
    CREDS,
    ORDER_FILLED,
    ORDER_PARTIAL_EXTERNAL,
    OTHER_ACCOUNT_ID,
    FakeAlpaca,
    account,
)

from hermes_trading_runtime.adapters.alpaca import (  # noqa: E402
    OBSERVE_OPERATIONS,
    AlpacaObserver,
    CaptureOptions,
    MutationRefused,
    run_capture,
)
from hermes_trading_runtime.broker_config import BrokerSettings  # noqa: E402

NOW = datetime(2026, 12, 6, 16, 0, tzinfo=timezone.utc)


def settings(alias: str | None = "paper_main", environment: str = "paper") -> BrokerSettings:
    endpoint = {"paper": "https://paper-api.alpaca.markets", "live": "https://api.alpaca.markets"}[environment]
    return BrokerSettings(
        provider="alpaca", environment=environment, access="read", execution_enabled=False,
        account_alias=alias, endpoint=endpoint, credentials_file=None, source="test",
    )


class Clock:
    def __init__(self) -> None:
        self.t = NOW

    def __call__(self) -> datetime:
        self.t += timedelta(milliseconds=5)
        return self.t


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


def capture(state: Path, fake: FakeAlpaca, *, s: BrokerSettings | None = None, creds=CREDS, sleeps=None, **opts):
    sleeps = [] if sleeps is None else sleeps
    return run_capture(
        s or settings(), creds, state, transport=fake, now=Clock(), sleep=sleeps.append,
        options=CaptureOptions(**opts),
    )


# -- outcomes -------------------------------------------------------------


def test_success_saves_raw_pages_and_manifest(state):
    fake = FakeAlpaca()
    result = capture(state, fake)
    assert result.status == "complete"
    m = result.manifest
    assert m["complete"] is True
    assert m["provider"] == "alpaca" and m["environment"] == "paper"
    assert m["endpoint"] == "https://paper-api.alpaca.markets"
    assert m["account"]["account_id"] == ACCOUNT_ID
    assert m["account"]["binding"] == "new"
    assert m["adapter"]["name"] == "hermes-trading-runtime.alpaca" and m["adapter"]["version"]
    assert m["adapter"]["alpaca_py"]
    assert m["started_at"] < m["finished_at"]
    assert m["atomic_snapshot"] is False
    assert set(m["operations"]) == set(OBSERVE_OPERATIONS) - {"account"}
    for name, op in m["operations"].items():
        assert op["status"] == "complete", name
        assert op["complete"] is True
        assert op["pagination_complete"] is True
    assert m["operations"]["positions"]["records"] == 2
    assert m["operations"]["orders"]["records"] == 2
    assert m["operations"]["activities"]["records"] == 2
    # Every file is listed with its hash, and the hash matches the bytes.
    for entry in m["files"]:
        data = (result.capture_dir / entry["path"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == entry["sha256"]
        assert len(data) == entry["bytes"]
    # Fractional quantities stay decimal strings, exactly as Alpaca sent them.
    positions = json.loads((result.capture_dir / "positions-001.json").read_text())
    assert [p["qty"] for p in positions] == ["10", "0.125"]
    # Private state: dir 0700, files 0600.
    assert stat.S_IMODE(result.capture_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((result.capture_dir / "manifest.json").stat().st_mode) == 0o600
    assert fake.methods == {"GET"}


def test_empty_account_is_complete_not_failure(state):
    fake = FakeAlpaca({"/v2/positions": [], "/v2/orders": [], "/v2/account/activities": []})
    result = capture(state, fake)
    assert result.status == "complete"
    for name in ("positions", "orders", "activities"):
        op = result.manifest["operations"][name]
        assert op["status"] == "complete" and op["records"] == 0 and op["empty"] is True


def test_multiple_pages_are_followed_and_deduplicated(state):
    rows = [
        {"id": f"o{i}", "symbol": "FICTA", "status": "filled", "qty": "1", "filled_qty": "1",
         "submitted_at": f"2026-12-01T15:00:0{i}.000000Z"}
        for i in range(5)
    ]

    def orders(query):
        after = query.get("after")
        def ts(text):
            return datetime.fromisoformat(text.replace("Z", "+00:00"))

        if query.get("status") == "open":
            return []  # every row here is filled
        remaining = [r for r in rows if after is None or ts(r["submitted_at"]) > ts(after)]
        return remaining[: int(query["limit"])]

    acts = [{"id": f"2026120{i}::x", "activity_type": "FILL", "qty": "1"} for i in range(1, 6)]

    def activities(query):
        token = query.get("page_token")
        start = 0 if token is None else [a["id"] for a in acts].index(token) + 1
        return acts[start : start + int(query["page_size"])]

    fake = FakeAlpaca({"/v2/orders": orders, "/v2/account/activities": activities})
    result = capture(state, fake, orders_page_size=2, activities_page_size=2)
    assert result.status == "complete"
    ops = result.manifest["operations"]
    # Orders page on submitted_at starting 1 microsecond before the last row,
    # so each full page repeats one row (merged by id): 5 rows, size 2 -> 5 pages,
    # plus one page for the separate status=open read.
    assert ops["orders"]["records"] == 5 and ops["orders"]["pages"] == 6
    ids = [o["id"] for o in json.loads((result.capture_dir / "orders-001.json").read_text())]
    assert ids == ["o0", "o1"]
    assert ops["activities"]["records"] == 5 and ops["activities"]["pages"] == 3
    tokens = [q.get("page_token") for _, p, q in fake.requests if p == "/v2/account/activities"]
    assert tokens == [None, "20261202::x", "20261204::x"]


def test_partial_capture_is_not_complete_and_keeps_cursor(state):
    acts = [{"id": f"2026120{i}::x", "activity_type": "FILL", "qty": "1"} for i in range(1, 4)]
    fake = FakeAlpaca()
    fake.queue("/v2/account/activities", acts[:2])
    fake.set("/v2/account/activities", (500, {"message": "upstream"}))
    result = capture(state, fake, activities_page_size=2, max_attempts=2)
    assert result.status == "partial"
    assert result.manifest["complete"] is False
    op = result.manifest["operations"]["activities"]
    assert op["status"] == "partial" and op["complete"] is False and op["pagination_complete"] is False
    assert op["records"] == 2 and op["error"]["kind"] == "server_error"
    assert result.manifest["operations"]["positions"]["status"] == "complete"
    # The activities cursor must not move past an incomplete capture.
    assert result.cursor_after is None
    fake2 = FakeAlpaca()
    second = capture(state, fake2)
    assert second.manifest["operations"]["activities"]["cursor_before"] is None
    assert [q.get("page_token") for _, p, q in fake2.requests if p == "/v2/account/activities"] == [None]


def test_expired_auth_stops_without_retry(state):
    fake = FakeAlpaca({"/v2/account": (401, {"code": 40110000, "message": "request is not authorized"})})
    sleeps: list[float] = []
    result = capture(state, fake, sleeps=sleeps)
    assert result.status == "failed"
    assert result.manifest["account"]["error"]["kind"] == "auth_failed"
    assert fake.paths() == ["/v2/account"]
    assert sleeps == []
    for op in result.manifest["operations"].values():
        assert op["status"] == "not_run"


def test_rate_limit_retries_then_succeeds(state):
    fake = FakeAlpaca()
    fake.queue("/v2/positions", (429, {"message": "too many requests"}, {"Retry-After": "2"}))
    sleeps: list[float] = []
    result = capture(state, fake, sleeps=sleeps)
    assert result.status == "complete"
    assert result.manifest["operations"]["positions"]["attempts"] == 2
    assert sleeps == [2.0]
    assert fake.paths().count("/v2/positions") == 2


def test_rate_limit_exhausted_is_reported_as_rate_limited(state):
    fake = FakeAlpaca({"/v2/positions": (429, {"message": "too many requests"})})
    sleeps: list[float] = []
    result = capture(state, fake, sleeps=sleeps, max_attempts=3)
    op = result.manifest["operations"]["positions"]
    assert op["status"] == "failed" and op["error"]["kind"] == "rate_limited"
    assert fake.paths().count("/v2/positions") == 3
    assert len(sleeps) == 2
    assert result.status == "partial"


def test_network_failure_is_reported_as_network(state):
    fake = FakeAlpaca({"/v2/positions": requests.ConnectionError("connection reset")})
    result = capture(state, fake, max_attempts=2)
    op = result.manifest["operations"]["positions"]
    assert op["status"] == "failed" and op["error"]["kind"] == "network"
    assert result.status == "partial"


def test_account_mismatch_with_saved_binding_stops(state):
    capture(state, FakeAlpaca())
    fake = FakeAlpaca({"/v2/account": account(OTHER_ACCOUNT_ID)})
    result = capture(state, fake)
    assert result.status == "account_mismatch"
    assert result.manifest["account"]["binding"] == "mismatch"
    assert fake.paths() == ["/v2/account"]


def test_account_change_during_capture_is_mismatch(state):
    fake = FakeAlpaca()
    fake.queue("/v2/account", account())
    fake.set("/v2/account", account(OTHER_ACCOUNT_ID))
    result = capture(state, fake)
    assert result.status == "account_mismatch"
    assert result.manifest["complete"] is False
    assert result.cursor_after is None


def test_not_configured_makes_no_request_and_writes_nothing(state):
    fake = FakeAlpaca()
    result = run_capture(settings(), None, state, transport=fake, now=Clock(), sleep=lambda s: None)
    assert result.status == "not_configured"
    assert fake.requests == []
    assert not any(state.rglob("manifest.json"))


def test_alpaca_py_missing_is_not_configured(state, monkeypatch):
    import hermes_trading_runtime.adapters.alpaca.client as client_mod

    def missing():
        raise ImportError("No module named 'alpaca'")

    monkeypatch.setattr(client_mod, "_import_trading_client", missing)
    result = capture(state, FakeAlpaca())
    assert result.status == "not_configured"
    assert "alpaca-py" in result.detail


# -- observation of orders placed elsewhere and unknown activity types ---


def test_orders_placed_elsewhere_and_partial_fills_are_reported_untouched(state):
    fake = FakeAlpaca()
    result = capture(state, fake)
    summary = result.manifest["summary"]
    unresolved = summary["unresolved_orders"]
    assert [o["id"] for o in unresolved] == [ORDER_PARTIAL_EXTERNAL["id"]]
    assert unresolved[0]["status"] == "partially_filled"
    assert unresolved[0]["filled_qty"] == "4" and unresolved[0]["qty"] == "10"
    assert summary["orders_by_status"] == {"filled": 1, "partially_filled": 1}
    assert ORDER_FILLED["id"] not in [o["id"] for o in unresolved]
    assert fake.methods == {"GET"}
    # A second capture with the same unresolved order still changes nothing.
    capture(state, fake)
    assert fake.methods == {"GET"}


def test_unknown_activity_type_is_kept_unclassified(state):
    acts = [*ACTIVITIES, {"id": "20261203::z", "activity_type": "NEWTHING", "net_amount": "1"}, {"id": "20261203::y"}]
    result = capture(state, FakeAlpaca({"/v2/account/activities": acts}))
    summary = result.manifest["summary"]
    assert summary["activities_by_type"]["FILL"] == 1
    assert summary["unclassified_activities"] == [
        {"id": "20261203::z", "activity_type": "NEWTHING"},
        {"id": "20261203::y", "activity_type": None},
    ]
    raw = json.loads((result.capture_dir / "activities-001.json").read_text())
    assert len(raw) == 4


# -- cursor and binding scope --------------------------------------------


def test_activity_cursor_is_scoped_by_environment_and_account(state):
    first = capture(state, FakeAlpaca())
    assert first.cursor_after == ACTIVITIES[-1]["id"]
    fake = FakeAlpaca({"/v2/account/activities": []})
    capture(state, fake)
    tokens = [q.get("page_token") for _, p, q in fake.requests if p == "/v2/account/activities"]
    assert tokens == [ACTIVITIES[-1]["id"]]
    # Another account (other alias, so no binding conflict) starts fresh.
    fake = FakeAlpaca({"/v2/account": account(OTHER_ACCOUNT_ID), "/v2/account/activities": []})
    capture(state, fake, s=settings(alias="paper_second"))
    tokens = [q.get("page_token") for _, p, q in fake.requests if p == "/v2/account/activities"]
    assert tokens == [None]
    # Live with the same account id does not reuse the paper cursor either.
    fake = FakeAlpaca({"/v2/account/activities": []})
    capture(state, fake, s=settings(alias="live_main", environment="live"))
    tokens = [q.get("page_token") for _, p, q in fake.requests if p == "/v2/account/activities"]
    assert tokens == [None]


def test_alias_is_bound_to_the_observed_account_not_assumed(state):
    result = capture(state, FakeAlpaca(), s=settings(alias=None))
    assert result.manifest["account"]["binding"] == "unaliased"
    assert result.manifest["account"]["alias"] is None


# -- read-only, on the public API and on the HTTP transport ---------------


FORBIDDEN_WORDS = ("submit", "order_by", "cancel", "replace", "close", "liquidat", "exercise",
                   "watchlist", "configur", "client", "session", "request", "post", "delete", "patch", "put")


def test_public_surface_is_the_read_allowlist():
    assert set(OBSERVE_OPERATIONS) == {"account", "positions", "orders", "activities", "calendar", "clock"}
    public = {name for name in dir(AlpacaObserver) if not name.startswith("_")}
    # "order" reads one order by id (FIX-R3); the transport guard still allows GET only.
    assert public == set(OBSERVE_OPERATIONS) | {"order"}
    import hermes_trading_runtime.adapters.alpaca as pkg

    for name in pkg.__all__:
        lowered = name.lower()
        assert not any(word in lowered for word in ("submit", "cancel", "liquidat", "client", "session")), name


def test_observer_hides_sdk_client(state):
    observer = AlpacaObserver(settings(), CREDS, transport=FakeAlpaca(), sleep=lambda s: None)
    assert not [n for n in vars(observer) if not n.startswith("_")]
    with pytest.raises(AttributeError):
        observer.client  # noqa: B018
    with pytest.raises(AttributeError):
        observer.submit_order  # noqa: B018


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.submit_order(order_data=None),
        lambda c: c.cancel_orders(),
        lambda c: c.cancel_order_by_id("x"),
        lambda c: c.close_all_positions(cancel_orders=True),
        lambda c: c.close_position("FICTA"),
        lambda c: c.set_account_configurations(None),
        lambda c: c.create_watchlist(None),
        lambda c: c.delete_watchlist_by_id("x"),
        lambda c: c.post("/orders", {"symbol": "FICTA"}),
        lambda c: c.delete("/positions"),
        lambda c: c.patch("/account/configurations", {}),
        lambda c: c.get("/account/configurations"),
        lambda c: c.get("/watchlists"),
    ],
)
def test_transport_refuses_anything_but_allowlisted_get_even_via_private_client(call):
    fake = FakeAlpaca()
    observer = AlpacaObserver(settings(), CREDS, transport=fake, sleep=lambda s: None)
    sdk = observer._sdk_client_for_tests()
    with pytest.raises((MutationRefused, AttributeError, TypeError, ValueError)):
        call(sdk)
    assert fake.requests == [], "nothing may reach the HTTP transport"


def test_transport_refuses_other_hosts_and_remounting():
    fake = FakeAlpaca()
    observer = AlpacaObserver(settings(), CREDS, transport=fake, sleep=lambda s: None)
    session = observer._sdk_client_for_tests()._session
    with pytest.raises(MutationRefused):
        session.get("https://api.alpaca.markets/v2/account")  # live host from a paper adapter
    with pytest.raises(MutationRefused):
        session.get("http://paper-api.alpaca.markets/v2/account")
    with pytest.raises(MutationRefused):
        session.mount("https://", requests.adapters.HTTPAdapter())
    with pytest.raises(MutationRefused):
        session.request("POST", "https://paper-api.alpaca.markets/v2/orders")
    assert fake.requests == []


def test_capture_never_sends_a_mutating_method(state):
    fake = FakeAlpaca()
    capture(state, fake)
    assert fake.methods == {"GET"}
    assert set(fake.paths()) <= {
        "/v2/account", "/v2/positions", "/v2/orders", "/v2/account/activities", "/v2/calendar", "/v2/clock",
    }


def test_execute_access_is_refused(state):
    s = BrokerSettings(
        provider="alpaca", environment="paper", access="execute", execution_enabled=True,
        account_alias="x", endpoint="https://paper-api.alpaca.markets", credentials_file=None, source="test",
    )
    with pytest.raises(ValueError):
        run_capture(s, CREDS, state, transport=FakeAlpaca(), now=Clock(), sleep=lambda s: None)


def test_credentials_never_written_to_capture(state):
    result = capture(state, FakeAlpaca())
    for path in result.capture_dir.rglob("*"):
        text = path.read_text()
        assert CREDS.secret_key not in text and CREDS.key_id not in text
    assert CREDS.secret_key not in repr(CREDS)
