"""HERMES-04b: market_data settings, doctor, CLI, and holdings review without a feed."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hermes_trading_runtime.broker_config import load_broker_settings
from hermes_trading_runtime.cli import main
from hermes_trading_runtime.doctor import Status, run_doctor
from hermes_trading_runtime.market_data_settings import (
    DEFAULT_STALE_AFTER_SECONDS,
    MarketDataConfigError,
    load_market_data_settings,
    parse_market_data,
)

BROKER = "broker:\n  provider: alpaca\n  environment: paper\n  access: read\n"


def _config(env: dict, tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(body)
    env["HERMES_TRADING_CONFIG"] = str(path)
    return path


def _by_name(report):
    return {c.name: c for c in report.checks}


# -- parsing -----------------------------------------------------------------


def test_defaults_choose_no_feed_and_no_adjustment():
    s = parse_market_data(None)
    assert s.feed is None and s.adjustment is None and s.provider == "alpaca"
    assert s.stale_after_seconds == DEFAULT_STALE_AFTER_SECONDS
    assert s.configured is False


@pytest.mark.parametrize("feed", ["iex", "sip", "delayed_sip"])
def test_known_feeds_are_accepted(feed):
    s = parse_market_data({"feed": feed, "adjustment": "split"})
    assert s.feed == feed and s.adjustment == "split" and s.configured


@pytest.mark.parametrize(
    "section, needle",
    [
        ({"feed": "IEX"}, "feed"),            # exact, lowercase
        ({"feed": "boats"}, "feed"),          # not described here yet
        ({"feed": "auto"}, "feed"),
        ({"adjustment": "splits"}, "adjustment"),
        ({"require_explicit_feed": False}, "require_explicit_feed"),
        ({"allow_silent_feed_fallback": True}, "allow_silent_feed_fallback"),
        ({"stale_after_seconds": 0}, "stale_after_seconds"),
        ({"stale_after_seconds": True}, "stale_after_seconds"),
        ({"fallback_feed": "iex"}, "unknown key"),
        ({"provider": "polygon"}, "provider"),
    ],
)
def test_invalid_settings_are_refused(section, needle):
    with pytest.raises(MarketDataConfigError, match=needle):
        parse_market_data(section)


def test_work_order_example_section_loads(env, tmp_path):
    _config(env, tmp_path, BROKER + "market_data:\n  feed: null\n  require_explicit_feed: true\n"
                                    "  allow_silent_feed_fallback: false\n")
    s = load_market_data_settings(env)
    assert s.feed is None and s.source.startswith("file:")


# -- holdings review does not depend on market data --------------------------


@pytest.mark.parametrize("section", ["market_data:\n  feed: null\n", "market_data:\n  feed: nonsense\n"])
def test_broker_settings_load_whatever_market_data_says(env, tmp_path, section):
    _config(env, tmp_path, BROKER + section)
    settings = load_broker_settings(env)
    assert settings.access == "read" and settings.environment == "paper"


def test_account_capture_completes_without_a_feed(env, tmp_path):
    from conftest import require_alpaca

    require_alpaca()
    from alpaca_fakes import CREDS, FakeAlpaca

    from hermes_trading_runtime.adapters.alpaca import MARKET_DATA_PATHS, run_capture

    _config(env, tmp_path, BROKER + "market_data:\n  feed: null\n")
    assert load_market_data_settings(env).feed is None
    fake = FakeAlpaca()
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    result = run_capture(load_broker_settings(env), CREDS, state, transport=fake, sleep=lambda s: None)
    assert result.status == "complete"
    assert result.manifest["operations"]["positions"]["records"] == 2
    assert not [p for p in fake.paths() if p in MARKET_DATA_PATHS]


def test_account_capture_completes_when_the_feed_is_not_entitled(env, tmp_path):
    """A configured feed without a data subscription stops market data only."""
    from conftest import require_alpaca

    require_alpaca()
    from alpaca_fakes import CREDS, SIP_NOT_ENTITLED, FakeAlpaca

    from hermes_trading_runtime.adapters.alpaca import MarketDataRequest, run_capture, run_market_data_capture

    _config(env, tmp_path, BROKER + "market_data:\n  feed: sip\n  adjustment: split\n")
    fake = FakeAlpaca({"/v2/stocks/quotes/latest": SIP_NOT_ENTITLED, "/v2/stocks/bars": SIP_NOT_ENTITLED})
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    md = run_market_data_capture(load_market_data_settings(env), CREDS, state,
                                 MarketDataRequest(operation="latest_quote", symbols=("FICTA",)),
                                 transport=fake, sleep=lambda s: None)
    assert md.status == "not_entitled"
    account = run_capture(load_broker_settings(env), CREDS, state, transport=fake, sleep=lambda s: None)
    assert account.status == "complete"
    assert account.manifest["operations"]["positions"]["records"] == 2


def test_positions_normalize_through_cts_without_a_feed(env, tmp_path):
    """The holdings review path (capture -> CTS normalizer) runs with market_data unset."""
    from conftest import require_alpaca

    require_alpaca()
    from alpaca_fakes import CREDS, FakeAlpaca

    from hermes_trading_runtime.adapters.alpaca import run_capture
    from hermes_trading_runtime.adapters.alpaca.cts_bridge import normalize_positions

    cts_raw = os.environ.get("CLAUDE_TRADING_SKILLS_REPO", "")
    cts = Path(cts_raw) if cts_raw else None
    if cts is None or not (cts / "skills/portfolio-manager/scripts/normalize_alpaca_positions.py").is_file():
        if os.environ.get("HERMES_REQUIRE_UPSTREAM") == "1":
            pytest.fail("HERMES_REQUIRE_UPSTREAM=1 but CLAUDE_TRADING_SKILLS_REPO has no portfolio-manager scripts")
        pytest.skip("CLAUDE_TRADING_SKILLS_REPO not set (CTS contract tests)")
    _config(env, tmp_path, BROKER + "  account_alias: paper_main\nmarket_data:\n  feed: null\n")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    result = run_capture(load_broker_settings(env), CREDS, state, transport=FakeAlpaca(), sleep=lambda s: None)
    normalized, _ = normalize_positions(result.capture_dir, cts)
    assert json.loads(normalized.read_text())["complete"] is True


# -- doctor ------------------------------------------------------------------


def test_doctor_without_feed_is_not_configured_and_passes(env):
    report = run_doctor(env)
    checks = _by_name(report)
    assert checks["market_data"].status is Status.NOT_CONFIGURED
    assert "holdings review" in checks["market_data"].detail
    assert checks["market_data_entitlement"].status is Status.NOT_CONFIGURED
    assert report.exit_code == 0


def test_doctor_invalid_market_data_is_an_error_but_broker_is_fine(env, tmp_path):
    _config(env, tmp_path, BROKER + "market_data:\n  allow_silent_feed_fallback: true\n")
    checks = _by_name(run_doctor(env))
    assert checks["market_data"].status is Status.ERROR
    assert checks["broker_config"].status is Status.OK


def _with_feed(env, tmp_path, feed="iex", adjustment="split"):
    adj = f"  adjustment: {adjustment}\n" if adjustment else ""
    _config(env, tmp_path, BROKER + f"market_data:\n  feed: {feed}\n" + adj)
    state = tmp_path / "state"
    env["HERMES_TRADING_STATE_DIR"] = str(state)
    return state / "raw" / "alpaca" / "market-data" / "entitlement.json"


def _save(path: Path, **fields) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    when = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    path.write_text(json.dumps({"feed": "iex", "outcome": "entitled", "checked_at": when,
                                "credentials_environment": "paper", **fields}))


def test_doctor_feed_set_but_not_checked(env, tmp_path):
    _with_feed(env, tmp_path, adjustment=None)
    checks = _by_name(run_doctor(env))
    assert checks["market_data"].status is Status.OK
    assert "IEX exchange only" in checks["market_data"].detail
    assert "market_data.adjustment" in checks["market_data"].detail
    assert checks["market_data_entitlement"].status is Status.NOT_CONFIGURED
    assert "market-data check" in checks["market_data_entitlement"].detail


def test_doctor_reports_saved_entitlement(env, tmp_path):
    path = _with_feed(env, tmp_path)
    _save(path)
    check = _by_name(run_doctor(env))["market_data_entitlement"]
    assert check.status is Status.OK and "entitled" in check.detail
    assert "not proof of real-time SIP" in check.detail


def test_doctor_not_entitled_is_a_warning_not_a_failure(env, tmp_path):
    path = _with_feed(env, tmp_path, feed="sip")
    _save(path, feed="sip", outcome="not_entitled")
    report = run_doctor(env)
    check = _by_name(report)["market_data_entitlement"]
    assert check.status is Status.WARN and "NOT entitled" in check.detail
    assert "falls back" in check.detail


def test_doctor_entitlement_for_another_feed_or_old_is_a_warning(env, tmp_path):
    path = _with_feed(env, tmp_path, feed="sip")
    _save(path, feed="iex")
    assert _by_name(run_doctor(env))["market_data_entitlement"].status is Status.WARN
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    _save(path, feed="sip", checked_at=old)
    check = _by_name(run_doctor(env))["market_data_entitlement"]
    assert check.status is Status.WARN and "older than" in check.detail


@pytest.mark.parametrize("checked_at", ["2026-12-05T10:00:00", "2030-01-01T00:00:00Z", "soon", None, 5])
def test_doctor_survives_a_bad_check_time(env, tmp_path, checked_at):
    path = _with_feed(env, tmp_path)
    _save(path, checked_at=checked_at)
    report = run_doctor(env)  # must not raise
    assert _by_name(report)["market_data_entitlement"].status is Status.WARN


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_doctor_explains_an_unreadable_result(env, tmp_path):
    path = _with_feed(env, tmp_path)
    _save(path)
    path.chmod(0o000)
    try:
        check = _by_name(run_doctor(env))["market_data_entitlement"]
    finally:
        path.chmod(0o600)
    assert check.status is Status.WARN and "owned by this user but not readable" in check.detail


@pytest.mark.skipif(os.geteuid() == 0, reason="root traverses any directory")
def test_doctor_says_when_a_directory_on_the_way_is_closed(env, tmp_path):
    path = _with_feed(env, tmp_path)
    _save(path)
    path.parent.chmod(0o000)
    try:
        check = _by_name(run_doctor(env))["market_data_entitlement"]
    finally:
        path.parent.chmod(0o700)
    assert check.status is Status.WARN and "directory on the way" in check.detail


# -- CLI ---------------------------------------------------------------------


def _cli_env(monkeypatch, tmp_path: Path, config: str) -> Path:
    for key in list(os.environ):
        if key.startswith(("HERMES_", "ALPACA_", "APCA_")) or key == "CLAUDE_TRADING_SKILLS_REPO":
            monkeypatch.delenv(key, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_TRADING_STATE_DIR", str(tmp_path / "state"))
    path = tmp_path / "config.yaml"
    path.write_text(config)
    monkeypatch.setenv("HERMES_TRADING_CONFIG", str(path))
    return tmp_path / "state"


def test_cli_market_data_without_feed_requests_nothing(monkeypatch, tmp_path, capsys):
    from conftest import require_alpaca

    require_alpaca()
    state = _cli_env(monkeypatch, tmp_path, BROKER)
    assert main(["alpaca", "market-data", "latest", "--kind", "quote", "--symbols", "FICTA"]) == 1
    out = capsys.readouterr().out
    assert "status: not_configured" in out and "market_data.feed" in out
    assert not list(state.rglob("manifest.json"))


def test_cli_market_data_without_credentials_file(monkeypatch, tmp_path, capsys):
    from conftest import require_alpaca

    require_alpaca()
    _cli_env(monkeypatch, tmp_path, BROKER + "market_data:\n  feed: iex\n")
    assert main(["alpaca", "market-data", "check", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "not_configured" and "credentials_file" in data["detail"]


def test_cli_bars_rejects_bad_input(monkeypatch, tmp_path, capsys):
    from conftest import require_alpaca

    require_alpaca()
    _cli_env(monkeypatch, tmp_path, BROKER + "market_data:\n  feed: iex\n  adjustment: raw\n")
    assert main(["alpaca", "market-data", "bars", "--symbols", "FICTA", "--timeframe", "3Days",
                 "--start", "2026-12-01"]) == 2
    assert "timeframe" in capsys.readouterr().err
