"""Time and market calendar settings, doctor checks and the CLI (HERMES-03b)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from hermes_trading_runtime import cli
from hermes_trading_runtime.broker_config import CONFIG_ENV
from hermes_trading_runtime.doctor import Status, run_doctor
from hermes_trading_runtime.market_settings import (
    DEFAULT_DISPLAY_TIMEZONE,
    MARKET_TIMEZONE,
    MarketConfigError,
    build_calendar_provider,
    load_market_settings,
)

FIXTURE = Path(__file__).parent / "fixtures" / "us_equity_calendar_2026.yaml"
BROKER = {"provider": "alpaca", "environment": "paper", "access": "read"}


def _config(env, tmp_path, **sections) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"broker": BROKER, **sections}))
    env[CONFIG_ENV] = str(path)
    return path


def _by_name(report):
    return {c.name: c for c in report.checks}


@pytest.fixture(autouse=True)
def _host_in_tokyo(env):
    """A fixed host zone, so the host fallback never matches by accident."""
    env["TZ"] = "Asia/Tokyo"


# --- settings ---------------------------------------------------------------


def test_defaults_without_a_file(env):
    s = load_market_settings(env)
    assert s.market_timezone == MARKET_TIMEZONE == "America/New_York"
    assert s.display_timezone == DEFAULT_DISPLAY_TIMEZONE == "America/Los_Angeles"
    assert s.calendar_provider == "none"
    assert build_calendar_provider(s) == (None, "market calendar not configured (market.calendar.provider)")


def test_display_timezone_is_independent_of_market(env, tmp_path):
    _config(env, tmp_path, display={"timezone": "Asia/Tokyo"})
    s = load_market_settings(env)
    assert s.display_timezone == "Asia/Tokyo"
    assert s.market_timezone == "America/New_York"


@pytest.mark.parametrize(
    "sections, message",
    [
        ({"market": {"timezone": "America/Chicago"}}, "America/New_York"),
        ({"display": {"timezone": "Mars/Base"}}, "IANA"),
        ({"display": {"timezone": "America/Los_Angeles", "format": "24h"}}, "unknown"),
        ({"market": {"calendar": {"provider": "nyse-website"}}}, "provider"),
        ({"market": {"calendar": {"provider": "fixture"}}}, "fixture"),
        ({"market": {"calendar": "alpaca"}}, "mapping"),
        ({"market": {"session_rules": "weekday"}}, "unknown"),
    ],
)
def test_invalid_settings_are_errors(env, tmp_path, sections, message):
    _config(env, tmp_path, **sections)
    with pytest.raises(MarketConfigError, match=message):
        load_market_settings(env)


def test_fixture_provider_from_settings(env, tmp_path):
    _config(env, tmp_path, market={"calendar": {"provider": "fixture", "fixture": str(FIXTURE)}})
    provider, reason = build_calendar_provider(load_market_settings(env))
    assert provider is not None and reason == ""
    assert provider.name == "fixture:test-fixture:nyse-2026"


def test_alpaca_calendar_is_not_available_before_the_adapter(env, tmp_path):
    _config(env, tmp_path, market={"calendar": {"provider": "alpaca"}})
    provider, reason = build_calendar_provider(load_market_settings(env))
    assert provider is None
    assert "HERMES-04a" in reason


# --- doctor -----------------------------------------------------------------


def test_doctor_reports_unconfigured_calendar_as_degraded(env):
    checks = _by_name(run_doctor(env))
    assert checks["market_calendar"].status is Status.NOT_CONFIGURED
    assert "degraded" in checks["market_calendar"].detail
    assert checks["time_zones"].status is Status.OK
    assert "display America/Los_Angeles" in checks["time_zones"].detail
    assert "market America/New_York" in checks["time_zones"].detail


def test_doctor_marks_a_fixture_calendar_as_not_live(env, tmp_path):
    _config(env, tmp_path, market={"calendar": {"provider": "fixture", "fixture": str(FIXTURE)}})
    check = _by_name(run_doctor(env))["market_calendar"]
    assert check.status is Status.WARN
    assert "not a live calendar" in check.detail
    assert "2026-01-01..2027-01-08" in check.detail


def test_doctor_reports_a_broken_fixture_as_error(env, tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("source: x\n")
    _config(env, tmp_path, market={"calendar": {"provider": "fixture", "fixture": str(bad)}})
    report = run_doctor(env)
    assert _by_name(report)["market_calendar"].status is Status.ERROR
    assert report.exit_code == 1


def test_doctor_reports_invalid_time_settings(env, tmp_path):
    _config(env, tmp_path, market={"timezone": "Europe/London"})
    checks = _by_name(run_doctor(env))
    assert checks["time_zones"].status is Status.ERROR


def _profile_with(
    tmp_path, profile_factory, config_text: str | None, schedule_tz: str = "America/Los_Angeles", name: str = "profile"
):
    root = profile_factory(name)
    (root / "data" / "schedule-presets.yaml").write_text(
        yaml.safe_dump({"schedule_timezone": schedule_tz, "display_timezone": "America/Los_Angeles", "presets": {}})
    )
    if config_text is not None:
        (root / "config.yaml").write_text(config_text)
    return root


def test_doctor_schedule_zone_matches_profile(env, tmp_path, profile_factory):
    root = _profile_with(tmp_path, profile_factory, "timezone: America/Los_Angeles\n")
    check = _by_name(run_doctor(env, profile_root=root))["schedule_timezone"]
    assert check.status is Status.OK


def test_doctor_warns_when_profile_does_not_pin_the_scheduler_zone(env, tmp_path, profile_factory):
    root = _profile_with(tmp_path, profile_factory, "skills: {}\n")
    check = _by_name(run_doctor(env, profile_root=root))["schedule_timezone"]
    assert check.status is Status.WARN
    assert "host" in check.detail
    assert "config set timezone America/Los_Angeles" in check.detail


def test_doctor_warns_on_a_different_scheduler_zone(env, tmp_path, profile_factory):
    root = _profile_with(tmp_path, profile_factory, "timezone: Asia/Tokyo\n")
    check = _by_name(run_doctor(env, profile_root=root))["schedule_timezone"]
    assert check.status is Status.WARN
    assert "Asia/Tokyo" in check.detail


def test_doctor_hermes_timezone_env_overrides_profile(env, tmp_path, profile_factory):
    root = _profile_with(tmp_path, profile_factory, "timezone: America/Los_Angeles\n")
    env["HERMES_TIMEZONE"] = "UTC"
    check = _by_name(run_doctor(env, profile_root=root))["schedule_timezone"]
    assert check.status is Status.WARN
    assert "HERMES_TIMEZONE" in check.detail


def test_doctor_schedule_check_without_profile_root(env):
    assert _by_name(run_doctor(env))["schedule_timezone"].status is Status.NOT_CONFIGURED


# --- CLI --------------------------------------------------------------------


def test_cli_session_without_calendar_is_degraded(env, monkeypatch, capsys):
    monkeypatch.setattr("os.environ", env)
    code = cli.main(["market", "session", "--at", "2026-03-09T06:00:00-08:00", "--target", "before-open", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert out["session"]["status"] == "degraded"
    assert out["target"]["status"] == "degraded"
    assert out["display_timezone"] == "America/Los_Angeles"


def test_cli_session_with_fixture(env, tmp_path, monkeypatch, capsys):
    _config(env, tmp_path, market={"calendar": {"provider": "fixture", "fixture": str(FIXTURE)}})
    monkeypatch.setattr("os.environ", env)
    code = cli.main(["market", "session", "--at", "2026-11-26T06:00:00-08:00", "--target", "before-open", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert out["session"]["phase"] == "closed_day"
    assert out["target"]["processing_session"] == "2026-11-27"
    assert out["target"]["posture_basis"] == "2026-11-25"
    assert out["at_display"].startswith("2026-11-26T06:00:00-08:00")


def test_cli_text_output_shows_display_zone(env, tmp_path, monkeypatch, capsys):
    _config(
        env,
        tmp_path,
        market={"calendar": {"provider": "fixture", "fixture": str(FIXTURE)}},
        display={"timezone": "Asia/Tokyo"},
    )
    monkeypatch.setattr("os.environ", env)
    assert cli.main(["market", "session", "--at", "2026-11-27T13:15:00-08:00", "--target", "after-close"]) == 0
    text = capsys.readouterr().out
    assert "2026-11-28 06:15 JST" in text
    assert "early close" in text


def test_cli_refuses_a_time_without_offset(env, monkeypatch, capsys):
    monkeypatch.setattr("os.environ", env)
    assert cli.main(["market", "session", "--at", "2026-03-09T06:00:00"]) == 2
    assert "offset" in capsys.readouterr().err


def test_cli_reports_a_settings_error(env, tmp_path, monkeypatch, capsys):
    _config(env, tmp_path, market={"timezone": "UTC"})
    monkeypatch.setattr("os.environ", env)
    assert cli.main(["market", "session"]) == 2
    assert "America/New_York" in capsys.readouterr().err


# --- review round 1 regressions ---------------------------------------------


def test_doctor_reports_an_undecodable_fixture_as_error(env, tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_bytes(b"\xff\xfe\x00bad")
    _config(env, tmp_path, market={"calendar": {"provider": "fixture", "fixture": str(bad)}})
    check = _by_name(run_doctor(env))["market_calendar"]
    assert check.status is Status.ERROR


def test_cli_with_an_undecodable_fixture_is_degraded(env, tmp_path, monkeypatch, capsys):
    bad = tmp_path / "bad.yaml"
    bad.write_bytes(b"\xff\xfe\x00bad")
    _config(env, tmp_path, market={"calendar": {"provider": "fixture", "fixture": str(bad)}})
    monkeypatch.setattr("os.environ", env)
    assert cli.main(["market", "session", "--at", "2026-03-09T06:00:00-08:00", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["session"]["status"] == "degraded"


def test_doctor_profile_env_hermes_timezone_wins(env, tmp_path, profile_factory):
    root = _profile_with(tmp_path, profile_factory, "timezone: America/Los_Angeles\n")
    (root / ".env").write_text("HERMES_TIMEZONE=Asia/Tokyo\n")
    env["HERMES_TIMEZONE"] = "America/Los_Angeles"  # the gateway loads .env over this
    check = _by_name(run_doctor(env, profile_root=root))["schedule_timezone"]
    assert check.status is Status.WARN
    assert "Asia/Tokyo" in check.detail and ".env" in check.detail


@pytest.mark.parametrize("config_text, env_tz", [("timezone: Mars/Base\n", ""), ("timezone: America/Los_Angeles\n", "Mars/Base")])
def test_doctor_unknown_zone_means_host_zone(env, tmp_path, profile_factory, config_text, env_tz):
    root = _profile_with(tmp_path, profile_factory, config_text)
    if env_tz:
        env["HERMES_TIMEZONE"] = env_tz
    check = _by_name(run_doctor(env, profile_root=root))["schedule_timezone"]
    assert check.status is Status.WARN
    assert "host zone" in check.detail


def test_doctor_invalid_schedule_timezone_is_flagged(env, tmp_path, profile_factory):
    root = _profile_with(tmp_path, profile_factory, "timezone: Mars/Base\n", schedule_tz="Mars/Base")
    check = _by_name(run_doctor(env, profile_root=root))["schedule_timezone"]
    assert check.status is Status.WARN


def test_schedule_zone_advice_mentions_gateway_restart(env, tmp_path, profile_factory):
    root = _profile_with(tmp_path, profile_factory, "skills: {}\n")
    assert "restart the gateway" in _by_name(run_doctor(env, profile_root=root))["schedule_timezone"].detail
    ok_root = _profile_with(tmp_path, profile_factory, "timezone: America/Los_Angeles\n", name="ok")
    assert "restarted" in _by_name(run_doctor(env, profile_root=ok_root))["schedule_timezone"].detail


# --- review round 2: gateway vs CLI precedence, dotenv parsing ---------------

from hermes_trading_runtime.market_settings import dotenv_value, hermes_zones  # noqa: E402


def test_gateway_uses_config_over_env_the_cli_the_reverse():
    gateway, cli = hermes_zones("Asia/Tokyo", None, "America/Los_Angeles")
    assert gateway[0] == "America/Los_Angeles"
    assert cli[0] == "Asia/Tokyo"
    gateway, cli = hermes_zones(None, "UTC", "")
    assert gateway[0] == cli[0] == "UTC"
    # An empty .env value still overrides the shell value.
    gateway, cli = hermes_zones("", "UTC", None)
    assert gateway[0] == cli[0] == ""


def test_config_that_differs_is_flagged_even_if_env_matches(env, tmp_path, profile_factory):
    root = _profile_with(tmp_path, profile_factory, "timezone: Asia/Tokyo\n")
    (root / ".env").write_text("HERMES_TIMEZONE=America/Los_Angeles\n")
    check = _by_name(run_doctor(env, profile_root=root))["schedule_timezone"]
    assert check.status is Status.WARN
    assert "gateway fires jobs in Asia/Tokyo" in check.detail


def test_env_that_differs_is_flagged_for_cron_create(env, tmp_path, profile_factory):
    root = _profile_with(tmp_path, profile_factory, "timezone: America/Los_Angeles\n")
    (root / ".env").write_text("HERMES_TIMEZONE=Asia/Tokyo\n")
    detail = _by_name(run_doctor(env, profile_root=root))["schedule_timezone"].detail
    assert "gateway fires" not in detail
    assert "store the next run in Asia/Tokyo" in detail


def test_host_zone_equal_to_the_presets_is_ok_but_says_so(env, tmp_path, profile_factory):
    env["TZ"] = "America/Los_Angeles"
    root = _profile_with(tmp_path, profile_factory, "skills: {}\n")
    check = _by_name(run_doctor(env, profile_root=root))["schedule_timezone"]
    assert check.status is Status.OK
    assert "host zone" in check.detail


def test_unparsable_profile_config_is_reported(env, tmp_path, profile_factory):
    root = _profile_with(tmp_path, profile_factory, "timezone: [broken\n")
    check = _by_name(run_doctor(env, profile_root=root))["schedule_timezone"]
    assert check.status is Status.WARN
    assert "does not parse" in check.detail


def test_unparsable_config_with_matching_env_does_not_claim_host_fallback(env, tmp_path, profile_factory):
    root = _profile_with(tmp_path, profile_factory, "timezone: [broken\n")
    (root / ".env").write_text("HERMES_TIMEZONE=America/Los_Angeles\n")
    check = _by_name(run_doctor(env, profile_root=root))["schedule_timezone"]
    assert "does not parse" in check.detail
    assert "(America/Los_Angeles) matches" in check.detail


@pytest.mark.parametrize("text", ["", "# only a comment\n"])
def test_empty_profile_config_is_not_an_error(env, tmp_path, profile_factory, text):
    env["TZ"] = "America/Los_Angeles"
    root = _profile_with(tmp_path, profile_factory, text)
    check = _by_name(run_doctor(env, profile_root=root))["schedule_timezone"]
    assert check.status is Status.OK
    assert "does not parse" not in check.detail


@pytest.mark.parametrize(
    "text, value",
    [
        ("HERMES_TIMEZONE=America/Los_Angeles # pin\n", "America/Los_Angeles"),
        ('HERMES_TIMEZONE="America/Los_Angeles" # pin\n', "America/Los_Angeles"),
        ("export HERMES_TIMEZONE=UTC\n", "UTC"),
        ("HERMES_TIMEZONE=UTC\nHERMES_TIMEZONE=Asia/Tokyo\n", "Asia/Tokyo"),
        ("HERMES_TIMEZONE=\n", ""),
        ("OTHER=1\n", None),
    ],
)
def test_dotenv_value_reads_like_python_dotenv(tmp_path, text, value):
    path = tmp_path / ".env"
    path.write_text(text)
    assert dotenv_value(path, "HERMES_TIMEZONE") == value


def test_doctor_reports_alpaca_calendar_as_warn(env, tmp_path):
    _config(env, tmp_path, market={"calendar": {"provider": "alpaca"}})
    check = _by_name(run_doctor(env))["market_calendar"]
    assert check.status is Status.WARN
    assert "HERMES-04a" in check.detail


@pytest.mark.parametrize("at", ["9999-12-31T23:00:00+00:00", "0001-01-01T01:00:00+00:00"])
def test_cli_extreme_times_are_a_usage_error(env, tmp_path, monkeypatch, capsys, at):
    _config(env, tmp_path, market={"calendar": {"provider": "fixture", "fixture": str(FIXTURE)}})
    monkeypatch.setattr("os.environ", env)
    assert cli.main(["market", "session", "--at", at, "--json"]) == 2
    assert "supported years" in capsys.readouterr().err


def test_market_session_far_future_is_degraded_not_a_crash():
    from datetime import datetime, timezone as tz

    from hermes_trading_runtime import market_calendar as mc

    view = mc.market_session(datetime(9999, 12, 31, 23, 0, tzinfo=tz.utc), mc.FixtureCalendarProvider(FIXTURE))
    assert view.status == "degraded"
