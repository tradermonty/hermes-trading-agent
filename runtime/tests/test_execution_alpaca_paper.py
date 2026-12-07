"""HERMES-09b: the Alpaca Paper order client, against a fake transport only.

Every answer comes from ``fixtures/execution`` or a scripted exception.
Nothing here reaches Alpaca.
"""
from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal

import pytest
import requests
from execution_fakes import NOW, context, request, write_policy
from paper_fakes import ORDER_ID, FakeTransport, order_fixture

from hermes_trading_runtime.adapters.alpaca.client import AlpacaCredentials
from hermes_trading_runtime.execution.alpaca_paper import (
    LIST_PAGE_LIMIT,
    PAPER_BASE_URL,
    AlpacaPaperBroker,
    OrderRequestRefused,
    PaperOrderSession,
)
from hermes_trading_runtime.execution.broker import (
    BrokerUnavailable,
    OrderNotFound,
    OrderRejected,
    OrderRequest,
    SubmitOutcomeUnknown,
)
from hermes_trading_runtime.execution.entry import prepare_entry, send_prepared
from hermes_trading_runtime.execution.ledger import ExecutionLedger
from hermes_trading_runtime.execution.policy import EXECUTION_DIR_ENV, load_execution_policy

CREDS = AlpacaCredentials(key_id="test-key-id", secret_key="test-secret")
COID = "hte-000000000000000000000001"
ORDER = OrderRequest(client_order_id=COID, symbol="AAPL", side="buy", quantity=10, limit_price=Decimal("100.10"))


@pytest.fixture
def transport():
    return FakeTransport()


@pytest.fixture
def broker(transport):
    return AlpacaPaperBroker(CREDS, transport=transport)


def _fixture(name):
    return order_fixture(name, client_order_id=COID)


# --- submit -----------------------------------------------------------------


def test_submit_posts_once_with_the_client_order_id(broker, transport):
    transport.queue("POST", "/v2/orders", (200, _fixture("order_new")))
    assert broker.submit_order(ORDER) == ORDER_ID
    (req,) = transport.requests
    assert req.url == f"{PAPER_BASE_URL}/v2/orders"
    body = json.loads(req.body)
    assert body == {"symbol": "AAPL", "qty": "10", "side": "buy", "type": "limit", "time_in_force": "day",
                    "limit_price": "100.10", "client_order_id": COID}
    assert req.headers["APCA-API-KEY-ID"] == "test-key-id"


@pytest.mark.parametrize("error", [requests.ReadTimeout("read timed out"), requests.ConnectTimeout("connect"),
                                   requests.ConnectionError("reset by peer")])
def test_a_post_timeout_or_disconnect_is_unknown_and_not_retried(broker, transport, error):
    transport.queue("POST", "/v2/orders", error)
    with pytest.raises(SubmitOutcomeUnknown, match="may exist"):
        broker.submit_order(ORDER)
    assert [c[:2] for c in transport.calls()] == [("POST", "/v2/orders")]


@pytest.mark.parametrize("status", [500, 502, 503, 504, 429, 422, 409, 400])
def test_other_post_answers_are_unknown_not_rejected(broker, transport, status):
    # 422 can mean "client_order_id must be unique": the order may already exist.
    transport.queue("POST", "/v2/orders", (status, {"message": "x"}))
    with pytest.raises(SubmitOutcomeUnknown):
        broker.submit_order(ORDER)
    assert len(transport.requests) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_401_and_403_are_rejections(broker, transport, status):
    transport.queue("POST", "/v2/orders", (status, order_fixture("error_forbidden")))
    with pytest.raises(OrderRejected) as exc:
        broker.submit_order(ORDER)
    assert exc.value.status == status


def test_a_2xx_answer_for_another_client_order_id_is_unknown(broker, transport):
    transport.queue("POST", "/v2/orders", (200, order_fixture("order_new", client_order_id="hte-other")))
    with pytest.raises(SubmitOutcomeUnknown, match="hte-other"):
        broker.submit_order(ORDER)


def test_a_2xx_answer_without_an_order_is_unknown(broker, transport):
    transport.queue("POST", "/v2/orders", (200, b"not json"))
    with pytest.raises(SubmitOutcomeUnknown):
        broker.submit_order(ORDER)


# --- the sealed session -------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("POST", "https://api.alpaca.markets/v2/orders"),  # live host
        ("GET", "http://paper-api.alpaca.markets/v2/orders"),
        ("DELETE", f"{PAPER_BASE_URL}/v2/orders"),  # cancel all
        ("DELETE", f"{PAPER_BASE_URL}/v2/positions"),  # liquidate all
        ("DELETE", f"{PAPER_BASE_URL}/v2/positions/AAPL"),
        ("PATCH", f"{PAPER_BASE_URL}/v2/orders/{ORDER_ID}"),  # replace
        ("PATCH", f"{PAPER_BASE_URL}/v2/account/configurations"),
        ("GET", f"{PAPER_BASE_URL}/v2/account"),
        ("POST", f"{PAPER_BASE_URL}/v2/orders?x=1"),
        ("GET", f"{PAPER_BASE_URL}/v2/orders/not-a-uuid"),
        ("GET", f"https://user:pw@{PAPER_BASE_URL[8:]}/v2/orders"),
    ],
)
def test_the_session_refuses_everything_outside_the_allowlist(transport, method, url):
    session = PaperOrderSession(transport)
    with pytest.raises(OrderRequestRefused):
        session.request(method, url)
    prepared = requests.Request(method, url).prepare()
    with pytest.raises(OrderRequestRefused):
        session.send(prepared)
    assert transport.requests == []


def test_the_session_takes_no_other_transport(transport):
    session = PaperOrderSession(transport)
    with pytest.raises(OrderRequestRefused):
        session.mount("https://", transport)


def test_the_broker_hides_credentials():
    broker = AlpacaPaperBroker(CREDS, transport=FakeTransport())
    assert "secret" not in repr(broker)
    assert "test-secret" not in repr(CREDS)


# --- reads ---------------------------------------------------------------------


def test_lookup_by_client_order_id(broker, transport):
    transport.queue("GET", "/v2/orders:by_client_order_id", (200, _fixture("order_partially_filled")))
    order = broker.get_order_by_client_id(COID)
    assert order.status == "partially_filled"
    assert order.filled_qty == Decimal("4")
    assert transport.calls()[0][2] == {"client_order_id": COID}


def test_a_404_lookup_is_only_not_found(broker, transport):
    transport.queue("GET", "/v2/orders:by_client_order_id", (404, order_fixture("error_not_found")))
    with pytest.raises(OrderNotFound):
        broker.get_order_by_client_id(COID)


@pytest.mark.parametrize(
    ("answer", "kind"),
    [((500, {"m": 1}), "http_error"), ((403, {"m": 1}), "auth_failed"), ((200, b"{"), "invalid_response"),
     (requests.ReadTimeout("t"), "network"), ((200, {"id": ORDER_ID}), "invalid_response")],
)
def test_a_failed_lookup_concludes_nothing(broker, transport, answer, kind):
    transport.queue("GET", f"/v2/orders/{ORDER_ID}", answer)
    with pytest.raises(BrokerUnavailable) as exc:
        broker.get_order(ORDER_ID)
    assert exc.value.kind == kind


def _page(n, start_minute=0, same_time=False):
    rows = []
    for i in range(n):
        minute = start_minute if same_time else start_minute + i
        rows.append(order_fixture("order_new", id=f"00000000-0000-4000-8000-{start_minute * 1000 + i:012d}",
                                  client_order_id=f"other-{start_minute}-{i}",
                                  submitted_at=(NOW + timedelta(seconds=minute)).isoformat()))
    return rows


def test_listing_pages_until_a_short_page(broker, transport):
    transport.queue("GET", "/v2/orders", (200, _page(LIST_PAGE_LIMIT)), (200, _page(3, start_minute=LIST_PAGE_LIMIT)))
    orders = broker.list_orders(after=NOW - timedelta(hours=1), until=NOW + timedelta(hours=1))
    assert len(orders) == LIST_PAGE_LIMIT + 3
    first, second = transport.calls()
    assert first[2]["status"] == "all" and first[2]["direction"] == "asc"
    assert second[2]["after"] < (NOW + timedelta(seconds=LIST_PAGE_LIMIT - 1)).isoformat().replace("+00:00", "Z")


def test_a_listing_that_cannot_be_shown_complete_raises(broker, transport):
    transport.queue("GET", "/v2/orders", (200, _page(LIST_PAGE_LIMIT, same_time=True)),
                    (200, _page(LIST_PAGE_LIMIT, same_time=True)))
    with pytest.raises(BrokerUnavailable) as exc:
        broker.list_orders(after=NOW, until=NOW + timedelta(hours=1))
    assert exc.value.kind == "incomplete_listing"


# --- cancel ----------------------------------------------------------------------


@pytest.mark.parametrize(("status", "outcome"), [(204, "accepted"), (200, "accepted"), (422, "not_cancelable"),
                                                 (404, "not_found")])
def test_cancel_answers(broker, transport, status, outcome):
    transport.queue("DELETE", f"/v2/orders/{ORDER_ID}", (status, b""))
    assert broker.cancel_order(ORDER_ID).outcome == outcome


def test_a_lost_cancel_answer_is_unavailable(broker, transport):
    transport.queue("DELETE", f"/v2/orders/{ORDER_ID}", requests.ReadTimeout("t"))
    with pytest.raises(BrokerUnavailable, match="may have arrived"):
        broker.cancel_order(ORDER_ID)


# --- send_prepared with the Alpaca Paper broker -----------------------------------


@pytest.fixture
def ledger_and_policy(env, tmp_path):
    exec_dir = tmp_path / "exec"
    write_policy(exec_dir)
    policy = load_execution_policy({**env, EXECUTION_DIR_ENV: str(exec_dir)}).policy
    with ExecutionLedger.open_writer(exec_dir, policy) as ledger:
        yield ledger, policy


def test_send_with_a_post_timeout_is_submit_unknown(ledger_and_policy, broker, transport):
    ledger, policy = ledger_and_policy
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    transport.queue("POST", "/v2/orders", requests.ReadTimeout("read timed out"))
    result = send_prepared(ledger, policy, intent["intent_id"], broker, context(), now=NOW)
    assert result["status"] == "SUBMIT_UNKNOWN"
    assert "may exist" in result["detail"]
    assert ledger.reserved_notional() == Decimal("1001.0")


def test_send_with_a_403_is_rejected_and_releases_the_reservation(ledger_and_policy, broker, transport):
    ledger, policy = ledger_and_policy
    intent = prepare_entry(ledger, policy, request(), context(), now=NOW)
    transport.queue("POST", "/v2/orders", (403, order_fixture("error_forbidden")))
    result = send_prepared(ledger, policy, intent["intent_id"], broker, context(), now=NOW)
    assert result["status"] == "REJECTED"
    assert ledger.reserved_notional() == 0
    assert ledger.events(intent["intent_id"])[-1]["kind"] == "send_rejected"
