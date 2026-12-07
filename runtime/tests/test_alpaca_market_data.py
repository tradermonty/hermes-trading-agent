"""HERMES-04b: market data (bars, latest quote, latest bar) with an explicit feed.

Every test uses the fake transport in ``alpaca_fakes``; nothing reaches a
real Alpaca endpoint.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests

from conftest import require_alpaca  # noqa: E402

require_alpaca()

from alpaca_fakes import (  # noqa: E402
    CREDS,
    SIP_NOT_ENTITLED,
    FakeAlpaca,
    bars_route,
)

from hermes_trading_runtime.adapters.alpaca import (  # noqa: E402
    MARKET_DATA_PATHS,
    AlpacaMarketData,
    CaptureOptions,
    MarketDataMismatch,
    MarketDataRequest,
    MutationRefused,
    NotVerifiedOhlcv,
    check_entitlement,
    entitlement_path,
    load_market_data_capture,
    run_capture,
    run_market_data_capture,
    verified_ohlcv,
)
from hermes_trading_runtime.broker_config import BrokerSettings  # noqa: E402
from hermes_trading_runtime.market_data_settings import MarketDataSettings  # noqa: E402

NOW = datetime(2026, 12, 6, 16, 0, tzinfo=timezone.utc)


def md(feed: str | None = "iex", adjustment: str | None = "split", stale: int = 300) -> MarketDataSettings:
    return MarketDataSettings(provider="alpaca", feed=feed, adjustment=adjustment, stale_after_seconds=stale,
                              source="test")


class Clock:
    def __init__(self, start: datetime = NOW) -> None:
        self.t = start

    def __call__(self) -> datetime:
        self.t += timedelta(milliseconds=5)
        return self.t


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


BARS_REQ = MarketDataRequest(operation="bars", symbols=("FICTA", "FICTB"), timeframe="1Day",
                             start=datetime(2026, 12, 1, tzinfo=timezone.utc),
                             end=datetime(2026, 12, 3, tzinfo=timezone.utc))


def fetch(state: Path, fake: FakeAlpaca, request: MarketDataRequest = BARS_REQ, *, settings=None, creds=CREDS,
          sleeps=None, clock=None, max_attempts: int = 4):
    sleeps = [] if sleeps is None else sleeps
    return run_market_data_capture(
        settings or md(), creds, state, request, transport=fake, now=clock or Clock(), sleep=sleeps.append,
        broker_environment="paper", max_attempts=max_attempts,
    )


def md_requests(fake: FakeAlpaca) -> list[tuple[str, str, dict]]:
    return [r for r in fake.requests if r[1] in MARKET_DATA_PATHS]


# -- feed not set: nothing is requested -----------------------------------


@pytest.mark.parametrize("operation", ["bars", "latest_quote", "latest_bar"])
def test_feed_not_set_is_not_configured_and_sends_nothing(state, operation):
    fake = FakeAlpaca()
    req = BARS_REQ if operation == "bars" else MarketDataRequest(operation=operation, symbols=("FICTA",))
    result = fetch(state, fake, req, settings=md(feed=None))
    assert result.status == "not_configured"
    assert "market_data.feed" in result.detail
    assert fake.requests == []
    assert result.capture_dir is None


def test_bars_without_adjustment_are_not_configured(state):
    fake = FakeAlpaca()
    result = fetch(state, fake, settings=md(adjustment=None))
    assert result.status == "not_configured"
    assert "adjustment" in result.detail
    assert fake.requests == []


def test_request_adjustment_overrides_the_setting(state):
    fake = FakeAlpaca()
    req = MarketDataRequest(operation="bars", symbols=("FICTA",), timeframe="1Day",
                            start=datetime(2026, 12, 1, tzinfo=timezone.utc), adjustment="raw")
    result = fetch(state, fake, req, settings=md(adjustment=None))
    assert result.status == "complete"
    assert result.manifest["adjustment"] == "raw"
    assert md_requests(fake)[0][2]["adjustment"] == "raw"


def test_no_credentials_is_not_configured(state):
    fake = FakeAlpaca()
    result = fetch(state, fake, creds=None)
    assert result.status == "not_configured"
    assert fake.requests == []


# -- the feed is always explicit and never switched -----------------------


@pytest.mark.parametrize("feed", ["iex", "sip", "delayed_sip"])
def test_every_request_names_the_configured_feed(state, feed):
    fake = FakeAlpaca()
    fetch(state, fake, settings=md(feed=feed))
    fetch(state, fake, MarketDataRequest(operation="latest_quote", symbols=("FICTA",)), settings=md(feed=feed))
    fetch(state, fake, MarketDataRequest(operation="latest_bar", symbols=("FICTA",)), settings=md(feed=feed))
    sent = md_requests(fake)
    assert sent and all(q.get("feed") == feed for _, _, q in sent)
    assert all(q.get("adjustment") == "split" for _, p, q in sent if p == "/v2/stocks/bars")
    assert fake.methods == {"GET"}


def test_sip_not_entitled_is_reported_and_never_falls_back_to_iex(state):
    fake = FakeAlpaca({"/v2/stocks/quotes/latest": SIP_NOT_ENTITLED})
    sleeps: list[float] = []
    result = fetch(state, fake, MarketDataRequest(operation="latest_quote", symbols=("FICTA",)),
                   settings=md(feed="sip"), sleeps=sleeps)
    assert result.status == "not_entitled"
    assert result.manifest["error"]["kind"] == "not_entitled"
    assert "sip" in result.detail
    sent = md_requests(fake)
    assert len(sent) == 1 and sent[0][2]["feed"] == "sip"  # one try, no iex retry
    assert sleeps == []
    assert result.records == {}


def test_plain_auth_failure_is_auth_failed_not_entitlement(state):
    fake = FakeAlpaca({"/v2/stocks/bars": (401, {"message": "unauthorized."})})
    result = fetch(state, fake)
    assert result.status == "failed"
    assert result.manifest["error"]["kind"] == "auth_failed"
    assert len(md_requests(fake)) == 1


def test_guard_refuses_market_data_requests_without_the_configured_feed(state):
    fake = FakeAlpaca()
    client = AlpacaMarketData(md(feed="iex"), CREDS, transport=fake, sleep=lambda s: None)
    sdk = client._sdk_client_for_tests()
    with pytest.raises(MutationRefused, match="feed"):
        sdk.get("/stocks/quotes/latest", {"symbols": "FICTA"})  # Alpaca would pick a feed
    with pytest.raises(MutationRefused, match="feed"):
        sdk.get("/stocks/quotes/latest", {"symbols": "FICTA", "feed": "sip"})  # silent switch
    with pytest.raises(MutationRefused, match="adjustment"):
        sdk.get("/stocks/bars", {"symbols": "FICTA", "timeframe": "1Day", "feed": "iex"})
    with pytest.raises(MutationRefused):
        sdk.get("/stocks/trades", {"symbols": "FICTA", "feed": "iex"})  # not in the allowlist
    with pytest.raises(MutationRefused):
        sdk.post("/stocks/bars", {"symbols": "FICTA", "feed": "iex"})
    with pytest.raises(MutationRefused):
        sdk._session.request("GET", "https://paper-api.alpaca.markets/v2/orders")  # trading host
    with pytest.raises(MutationRefused):
        sdk._session.mount("https://", requests.adapters.HTTPAdapter())
    assert fake.requests == []


def test_unsupported_feed_or_operation_is_refused_before_any_request():
    with pytest.raises(ValueError, match="feed"):
        AlpacaMarketData(md(feed="boats"), CREDS, transport=FakeAlpaca())
    with pytest.raises(ValueError):
        MarketDataRequest(operation="trades", symbols=("FICTA",))
    with pytest.raises(ValueError, match="timeframe"):
        MarketDataRequest(operation="bars", symbols=("FICTA",), timeframe="7Days",
                          start=datetime(2026, 12, 1, tzinfo=timezone.utc))
    with pytest.raises(ValueError, match="start"):
        MarketDataRequest(operation="bars", symbols=("FICTA",), timeframe="1Day")
    with pytest.raises(ValueError, match="symbol"):
        MarketDataRequest(operation="latest_quote", symbols=("fic ta",))
    with pytest.raises(ValueError, match="symbol"):
        MarketDataRequest(operation="latest_quote", symbols=())


# -- bars: provenance, pages, failures ------------------------------------


def test_bars_record_provider_feed_adjustment_and_raw_pages(state):
    fake = FakeAlpaca({"/v2/stocks/bars": bars_route(page_size=2)})
    result = fetch(state, fake, settings=md(feed="iex", adjustment="all"))
    assert result.status == "complete"
    m = result.manifest
    assert m["kind"] == "market_data" and m["operation"] == "bars"
    assert m["provider"] == "alpaca" and m["endpoint"] == "https://data.alpaca.markets"
    assert m["feed"] == "iex" and m["feed_source"] == "request"
    assert m["feed_profile"]["coverage"] == "single_venue_iex"
    assert m["adjustment"] == "all" and m["timeframe"] == "1Day"
    assert m["price_basis"] == "market_data"
    assert m["credentials_environment"] == "paper"
    assert m["pages"] == 2 and m["pagination_complete"] is True and m["complete"] is True
    assert m["delay"]["declared_seconds"] == 0
    assert m["atomic_snapshot"] is False
    assert [r["t"] for r in result.records["FICTA"]] == ["2026-12-01T05:00:00Z", "2026-12-02T05:00:00Z"]
    assert m["per_symbol"]["FICTA"] == {"records": 2, "first_t": "2026-12-01T05:00:00Z",
                                        "last_t": "2026-12-02T05:00:00Z"}
    assert m["missing_symbols"] == []
    for entry in m["files"]:
        data = (result.capture_dir / entry["path"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == entry["sha256"]
    tokens = [q.get("page_token") for _, p, q in md_requests(fake)]
    assert tokens == [None, "2"]


def test_prices_stay_exact_decimal_strings_and_missing_fields_stay_missing(state):
    body = (b'{"bars": {"FICTA": [{"t": "2026-12-01T05:00:00Z", "o": 12.30, "h": 12.90, "l": 12.10, '
            b'"c": 12.50, "v": 1000}]}, "next_page_token": null}')
    fake = FakeAlpaca({"/v2/stocks/bars": (200, body)})
    result = fetch(state, fake, MarketDataRequest(operation="bars", symbols=("FICTA",), timeframe="1Day",
                                                  start=datetime(2026, 12, 1, tzinfo=timezone.utc)))
    row = result.records["FICTA"][0]
    assert row["o"] == "12.30" and row["h"] == "12.90" and row["c"] == "12.50"
    assert row["v"] == 1000
    assert row["vw"] is None and row["n"] is None  # not sent: not filled in


def test_symbol_without_data_is_listed_not_invented(state):
    fake = FakeAlpaca()
    req = MarketDataRequest(operation="bars", symbols=("FICTA", "FICTZ"), timeframe="1Day",
                            start=datetime(2026, 12, 1, tzinfo=timezone.utc))
    result = fetch(state, fake, req)
    assert result.status == "complete"
    assert result.manifest["missing_symbols"] == ["FICTZ"]
    assert "FICTZ" not in result.records


def test_failure_on_a_later_page_is_partial(state):
    fake = FakeAlpaca({"/v2/stocks/bars": bars_route(page_size=2)})
    first = bars_route(page_size=2)({"symbols": "FICTA,FICTB", "limit": "10000"})
    fake.queue("/v2/stocks/bars", first, (500, {"message": "boom"}), (500, {"message": "boom"}))
    result = fetch(state, fake, max_attempts=2)
    assert result.status == "partial"
    m = result.manifest
    assert m["complete"] is False and m["pagination_complete"] is False
    assert m["error"]["kind"] == "server_error" and m["pages"] == 1


def test_repeated_page_token_stops_as_partial(state):
    page = {"bars": {"FICTA": [{"t": "2026-12-01T05:00:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}]},
            "next_page_token": "same"}
    fake = FakeAlpaca({"/v2/stocks/bars": page})
    result = fetch(state, fake)
    assert result.status == "partial"
    assert result.manifest["error"]["kind"] == "pagination_stalled"


def test_rate_limit_is_retried_with_retry_after(state):
    fake = FakeAlpaca()
    fake.queue("/v2/stocks/bars", (429, {"message": "too many requests"}, {"Retry-After": "3"}))
    sleeps: list[float] = []
    result = fetch(state, fake, sleeps=sleeps)
    assert result.status == "complete"
    assert sleeps == [3.0]
    assert result.manifest["attempts"] == 2


def test_network_failure_is_failed(state):
    fake = FakeAlpaca({"/v2/stocks/bars": requests.ConnectionError("down")})
    result = fetch(state, fake, max_attempts=2)
    assert result.status == "failed"
    assert result.manifest["error"]["kind"] == "network"


def test_unexpected_body_is_failed_not_guessed(state):
    fake = FakeAlpaca({"/v2/stocks/bars": {"unexpected": True}})
    result = fetch(state, fake)
    assert result.status == "failed"
    assert result.manifest["error"]["kind"] == "invalid_response"
    assert result.records == {}


# -- latest: current, delayed, stale --------------------------------------


def test_latest_quote_from_realtime_feed_is_current(state):
    fake = FakeAlpaca()
    result = fetch(state, fake, MarketDataRequest(operation="latest_quote", symbols=("FICTA",)),
                   settings=md(feed="iex"))
    assert result.status == "complete"
    d = result.manifest["delay"]
    assert d["declared_seconds"] == 0
    assert d["freshness"]["FICTA"] == "current"
    assert 0 < d["observed_age_seconds"]["FICTA"] < 300
    assert result.manifest["adjustment"] is None and result.manifest["adjustment_applies"] is False
    assert result.records["FICTA"][0]["bp"] == "12.98"


def test_delayed_feed_is_labelled_delayed(state):
    fake = FakeAlpaca()
    result = fetch(state, fake, MarketDataRequest(operation="latest_quote", symbols=("FICTA",)),
                   settings=md(feed="delayed_sip"))
    d = result.manifest["delay"]
    assert d["declared_seconds"] == 900
    assert d["freshness"]["FICTA"] == "delayed"


def test_old_latest_bar_is_labelled_stale(state):
    fake = FakeAlpaca()
    later = Clock(NOW + timedelta(hours=2))
    result = fetch(state, fake, MarketDataRequest(operation="latest_bar", symbols=("FICTA",)),
                   settings=md(feed="iex", stale=300), clock=later)
    d = result.manifest["delay"]
    assert d["freshness"]["FICTA"] == "stale"
    assert d["observed_age_seconds"]["FICTA"] > 7000


def test_latest_without_timestamp_is_unknown_freshness(state):
    fake = FakeAlpaca({"/v2/stocks/quotes/latest": {"quotes": {"FICTA": {"bp": 1, "ap": 2}}}})
    result = fetch(state, fake, MarketDataRequest(operation="latest_quote", symbols=("FICTA",)))
    d = result.manifest["delay"]
    assert d["freshness"]["FICTA"] == "unknown"
    assert d["observed_age_seconds"]["FICTA"] is None


# -- one OHLCV series: one feed, one adjustment, market data only ---------


def _bars(state: Path, feed: str, adjustment: str = "split", bars=None):
    fake = FakeAlpaca({"/v2/stocks/bars": bars_route(bars)})
    return fetch(state, fake, MarketDataRequest(operation="bars", symbols=("FICTA",), timeframe="1Day",
                                                start=datetime(2026, 12, 1, tzinfo=timezone.utc),
                                                end=datetime(2026, 12, 3, tzinfo=timezone.utc)),
                 settings=md(feed=feed, adjustment=adjustment))


def test_verified_ohlcv_from_one_feed(state):
    a = _bars(state, "iex")
    series = verified_ohlcv([a], "FICTA")
    assert series["feed"] == "iex" and series["adjustment"] == "split" and series["timeframe"] == "1Day"
    assert series["price_basis"] == "market_data"
    assert [b["t"] for b in series["bars"]] == ["2026-12-01T05:00:00Z", "2026-12-02T05:00:00Z"]
    assert series["sources"] == [a.manifest["capture_id"]]


def test_mixed_feeds_are_refused(state):
    iex = _bars(state, "iex")
    sip = _bars(state, "sip")
    with pytest.raises(MarketDataMismatch, match="feed"):
        verified_ohlcv([iex, sip], "FICTA")


def test_mixed_adjustments_are_refused(state):
    with pytest.raises(MarketDataMismatch, match="adjustment"):
        verified_ohlcv([_bars(state, "iex", "raw"), _bars(state, "iex", "split")], "FICTA")


def test_same_bar_with_different_values_is_refused(state):
    other = {"FICTA": [{"t": "2026-12-01T05:00:00Z", "o": 99, "h": 99, "l": 99, "c": 99, "v": 1}]}
    with pytest.raises(MarketDataMismatch, match="2026-12-01"):
        verified_ohlcv([_bars(state, "iex"), _bars(state, "iex", bars=other)], "FICTA")


def test_partial_capture_and_latest_quotes_are_not_ohlcv(state):
    fake = FakeAlpaca({"/v2/stocks/bars": requests.ConnectionError("down")})
    failed = fetch(state, fake, max_attempts=1)
    with pytest.raises(NotVerifiedOhlcv, match="complete"):
        verified_ohlcv([failed], "FICTA")
    quote = fetch(state, FakeAlpaca(), MarketDataRequest(operation="latest_quote", symbols=("FICTA",)))
    with pytest.raises(NotVerifiedOhlcv, match="bars"):
        verified_ohlcv([quote], "FICTA")
    with pytest.raises(NotVerifiedOhlcv, match="FICTB"):
        verified_ohlcv([_bars(state, "iex")], "FICTB")


def test_account_valuation_prices_are_not_ohlcv(state):
    """Position current_price / market_value from an account capture never become bars."""
    settings = BrokerSettings(provider="alpaca", environment="paper", access="read", execution_enabled=False,
                              account_alias=None, endpoint="https://paper-api.alpaca.markets",
                              credentials_file=None, source="test")
    account_capture = run_capture(settings, CREDS, state, transport=FakeAlpaca(), now=Clock(),
                                  sleep=lambda s: None, options=CaptureOptions(operations=("positions",)))
    assert account_capture.status == "complete"
    with pytest.raises(NotVerifiedOhlcv, match="account"):
        load_market_data_capture(account_capture.capture_dir)
    with pytest.raises(NotVerifiedOhlcv):
        verified_ohlcv([account_capture], "FICTA")


def test_saved_capture_reloads_and_detects_edits(state):
    result = _bars(state, "iex")
    again = load_market_data_capture(result.capture_dir)
    assert again.records == result.records
    assert verified_ohlcv([again], "FICTA")["bars"] == verified_ohlcv([result], "FICTA")["bars"]
    page = result.capture_dir / result.manifest["files"][0]["path"]
    page.chmod(0o600)
    page.write_bytes(page.read_bytes().replace(b"12.5", b"99.9"))
    with pytest.raises(NotVerifiedOhlcv, match="hash"):
        load_market_data_capture(result.capture_dir)


@pytest.mark.parametrize(
    "feed, route, outcome, status",
    [
        ("iex", None, "entitled", "OK"),
        ("sip", SIP_NOT_ENTITLED, "not_entitled", "WARN"),
        ("iex", (401, {"message": "unauthorized."}), "auth_failed", "WARN"),
    ],
)
def test_entitlement_check_is_saved_and_read_by_doctor(tmp_path, feed, route, outcome, status):
    from hermes_trading_runtime.doctor import Status, run_doctor

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    fake = FakeAlpaca({"/v2/stocks/bars/latest": route} if route else None)
    result = check_entitlement(md(feed=feed), CREDS, state, "FICTA", broker_environment="paper",
                               transport=fake, now=Clock(datetime.now(timezone.utc)), sleep=lambda s: None)
    saved = json.loads(entitlement_path(state).read_text())
    assert saved["outcome"] == outcome and saved["feed"] == feed and saved["scope"] == "latest_bar"
    assert saved["capture_id"] == result.manifest["capture_id"]
    assert len(md_requests(fake)) == 1 and md_requests(fake)[0][2]["feed"] == feed
    home = tmp_path / "home"
    home.mkdir()
    config = tmp_path / "config.yaml"
    config.write_text(f"broker:\n  provider: alpaca\n  environment: paper\n  access: read\n"
                      f"market_data:\n  feed: {feed}\n")
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "HERMES_TRADING_CONFIG": str(config),
           "HERMES_TRADING_STATE_DIR": str(state)}
    check = {c.name: c for c in run_doctor(env).checks}["market_data_entitlement"]
    assert check.status is getattr(Status, status)


# -- review fixes ------------------------------------------------------------


def test_guard_refuses_a_repeated_feed_or_adjustment_key():
    fake = FakeAlpaca()
    sdk = AlpacaMarketData(md(feed="iex"), CREDS, transport=fake, sleep=lambda s: None)._sdk_client_for_tests()
    with pytest.raises(MutationRefused, match="repeated"):
        sdk.get("/stocks/quotes/latest", {"symbols": "FICTA", "feed": ["iex", "sip"]})
    with pytest.raises(MutationRefused, match="repeated"):
        sdk.get("/stocks/quotes/latest?feed=iex", {"symbols": "FICTA", "feed": "sip"})
    with pytest.raises(MutationRefused, match="repeated"):
        sdk.get("/stocks/bars", {"symbols": "FICTA", "timeframe": "1Day", "feed": "iex",
                                 "adjustment": ["raw", "all"]})
    assert fake.requests == []


def test_whole_number_prices_become_strings(state):
    body = (b'{"bars": {"FICTA": [{"t": "2026-12-01T05:00:00Z", "o": 12, "h": 12.5, "l": 11, "c": 12.0, '
            b'"v": 10, "n": 2, "vw": 12}]}, "next_page_token": null}')
    result = fetch(state, FakeAlpaca({"/v2/stocks/bars": (200, body)}))
    row = result.records["FICTA"][0]
    assert (row["o"], row["h"], row["l"], row["c"], row["vw"]) == ("12", "12.5", "11", "12.0", "12")
    assert row["v"] == 10 and row["n"] == 2  # counts stay integers


def test_bars_null_for_an_empty_window_is_empty_not_failed(state):
    result = fetch(state, FakeAlpaca({"/v2/stocks/bars": {"bars": None, "next_page_token": None}}))
    assert result.status == "complete"
    assert result.records == {} and result.manifest["missing_symbols"] == ["FICTA", "FICTB"]


def test_partial_read_lists_unread_symbols_as_not_reached(state):
    fake = FakeAlpaca({"/v2/stocks/bars": bars_route(page_size=2)})
    first = bars_route(page_size=2)({"symbols": "FICTA,FICTB", "limit": "10000"})
    fake.queue("/v2/stocks/bars", first, (500, {"message": "boom"}))
    result = fetch(state, fake, max_attempts=1)
    assert result.status == "partial"
    assert result.manifest["not_reached_symbols"] == ["FICTB"]
    assert result.manifest["missing_symbols"] == []


def test_old_value_on_a_delayed_feed_is_stale_not_delayed(state):
    later = Clock(NOW + timedelta(days=36))
    result = fetch(state, FakeAlpaca(), MarketDataRequest(operation="latest_bar", symbols=("FICTA",)),
                   settings=md(feed="delayed_sip"), clock=later)
    assert result.manifest["delay"]["freshness"]["FICTA"] == "stale"


def test_403_that_is_not_about_a_subscription_is_auth_failed(state):
    fake = FakeAlpaca({"/v2/stocks/bars": (403, {"message": "access not permitted for this key"})})
    result = fetch(state, fake)
    assert result.manifest["error"]["kind"] == "auth_failed"


def test_refused_request_still_writes_a_manifest(state, monkeypatch):
    from hermes_trading_runtime.adapters.alpaca import market_data as module

    def boom(*args, **kwargs):
        raise MutationRefused("refused for the test")

    monkeypatch.setattr(module.AlpacaMarketData, "latest_quotes", boom)
    with pytest.raises(MutationRefused):
        fetch(state, FakeAlpaca(), MarketDataRequest(operation="latest_quote", symbols=("FICTA",)))
    manifests = list((state / "raw" / "alpaca" / "market-data").glob("*/manifest.json"))
    assert len(manifests) == 1
    saved = json.loads(manifests[0].read_text())
    assert saved["status"] == "failed" and saved["error"]["kind"] == "refused"


@pytest.mark.parametrize("bad", [{"o": None}, {"c": None}, {"v": None}, {"t": "yesterday"}])
def test_bars_with_missing_ohlcv_are_not_verified(state, bad):
    row = {"t": "2026-12-01T05:00:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 1, **bad}
    result = _bars(state, "iex", bars={"FICTA": [row]})
    assert result.status == "complete"
    with pytest.raises(NotVerifiedOhlcv):
        verified_ohlcv([result], "FICTA")


def _window_bars(state: Path, start: datetime, end: datetime, t: str):
    fake = FakeAlpaca({"/v2/stocks/bars": bars_route({"FICTA": [
        {"t": t, "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}]})})
    return fetch(state, fake, MarketDataRequest(operation="bars", symbols=("FICTA",), timeframe="1Day",
                                                start=start, end=end))


def test_gap_between_capture_windows_is_refused_and_windows_are_reported(state):
    jan = _window_bars(state, datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 2, 1, tzinfo=timezone.utc),
                       "2026-01-02T05:00:00Z")
    feb = _window_bars(state, datetime(2026, 2, 1, tzinfo=timezone.utc), datetime(2026, 3, 1, tzinfo=timezone.utc),
                       "2026-02-02T05:00:00Z")
    mar = _window_bars(state, datetime(2026, 3, 2, tzinfo=timezone.utc), datetime(2026, 4, 1, tzinfo=timezone.utc),
                       "2026-03-02T05:00:00Z")
    series = verified_ohlcv([feb, jan], "FICTA")
    assert series["start"] == "2026-01-01T00:00:00Z" and series["end"] == "2026-03-01T00:00:00Z"
    assert [w["capture_id"] for w in series["windows"]] == [jan.manifest["capture_id"], feb.manifest["capture_id"]]
    assert series["windows"][0]["feed_profile"]["coverage"] == "single_venue_iex"
    with pytest.raises(MarketDataMismatch, match="gap"):
        verified_ohlcv([jan, mar], "FICTA")


def test_open_ended_or_unfinished_windows_are_not_verified(state):
    fake = FakeAlpaca()
    open_ended = fetch(state, fake, MarketDataRequest(operation="bars", symbols=("FICTA",), timeframe="1Day",
                                                      start=datetime(2026, 12, 1, tzinfo=timezone.utc)))
    with pytest.raises(NotVerifiedOhlcv, match="no end"):
        verified_ohlcv([open_ended], "FICTA")
    # Ends after the capture ran (NOW): the last bar may still be forming.
    future = fetch(state, fake, MarketDataRequest(operation="bars", symbols=("FICTA",), timeframe="1Day",
                                                  start=datetime(2026, 12, 1, tzinfo=timezone.utc),
                                                  end=NOW + timedelta(hours=1)))
    with pytest.raises(NotVerifiedOhlcv, match="unfinished"):
        verified_ohlcv([future], "FICTA")
    # On a delayed feed the end must also be older than the declared delay.
    delayed = fetch(state, fake, MarketDataRequest(operation="bars", symbols=("FICTA",), timeframe="1Day",
                                                   start=datetime(2026, 12, 1, tzinfo=timezone.utc),
                                                   end=NOW - timedelta(minutes=5)),
                    settings=md(feed="delayed_sip"))
    with pytest.raises(NotVerifiedOhlcv, match="unfinished"):
        verified_ohlcv([delayed], "FICTA")


def test_not_entitled_does_not_claim_unread_pages(state):
    fake = FakeAlpaca({"/v2/stocks/bars": SIP_NOT_ENTITLED})
    result = fetch(state, fake, settings=md(feed="sip"))
    assert result.status == "not_entitled"
    assert "not_reached_symbols" not in result.manifest


def _rewrite_manifest(capture_dir: Path, change) -> None:
    path = capture_dir / "manifest.json"
    data = json.loads(path.read_text())
    change(data)
    path.chmod(0o600)
    path.write_text(json.dumps(data))


@pytest.mark.parametrize(
    "change, needle",
    [
        (lambda m: m.update(feed="sip"), "feed"),
        (lambda m: m.update(adjustment="raw"), "adjustment"),
        (lambda m: m["files"][0].update(path="../other/bars-001.json"), "plain file name"),
        (lambda m: m["files"][0].update(request_path="/v2/positions"), "request path"),
        (lambda m: m.update(pages=5), "page"),
        (lambda m: m["files"][0].pop("sha256"), "hash"),
        (lambda m: m.pop("provider"), "provider"),
        (lambda m: m.update(timeframe="1Hour"), "timeframe"),
        (lambda m: m.update(start="2026-11-01T00:00:00Z"), "start"),
        (lambda m: m.update(end="2026-12-04T00:00:00Z"), "end"),
        (lambda m: m.update(symbols=["FICTB"]), "symbols"),
    ],
)
def test_reload_cross_checks_the_manifest(state, change, needle):
    result = _bars(state, "iex")
    _rewrite_manifest(result.capture_dir, change)
    with pytest.raises(NotVerifiedOhlcv, match=needle):
        load_market_data_capture(result.capture_dir)


def test_reload_wraps_unreadable_pages(state):
    result = _bars(state, "iex")
    page = result.capture_dir / result.manifest["files"][0]["path"]
    page.unlink()
    with pytest.raises(NotVerifiedOhlcv, match="cannot read back"):
        load_market_data_capture(result.capture_dir)


def test_manifest_is_valid_json_with_private_modes(state):
    result = _bars(state, "iex")
    manifest = json.loads((result.capture_dir / "manifest.json").read_text())
    assert manifest["capture_id"] == result.manifest["capture_id"]
    assert (result.capture_dir.stat().st_mode & 0o777) == 0o700
    assert result.capture_dir.parent.name == "market-data"
