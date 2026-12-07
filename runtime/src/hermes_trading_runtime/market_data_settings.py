"""Market data settings (HERMES-04b): which feed and which price adjustment.

Read from the ``market_data`` section of the runtime config file
(``HERMES_TRADING_CONFIG``, default ~/trading-research/config.yaml)::

    market_data:
      provider: alpaca               # the only provider
      feed: null                     # null | iex | sip | delayed_sip
      adjustment: null               # null | raw | split | dividend | all (bars only)
      require_explicit_feed: true    # must stay true
      allow_silent_feed_fallback: false  # must stay false
      stale_after_seconds: 300

Rules:

* The feed is never chosen for the user. With ``feed: null`` market data is
  ``not_configured`` and nothing is requested; holdings, orders and account
  captures (HERMES-04a) do not read this section and keep working.
* A request always names the feed, so Alpaca cannot pick one on its own
  (it defaults to the best feed the key is entitled to). A feed the key is
  not entitled to is reported as such; there is no fallback to another feed.
* Bars always name the adjustment. With ``adjustment: null`` bars are
  ``not_configured`` unless the caller passes one explicitly.
* ``stale_after_seconds`` only labels a latest quote or bar as ``stale``; it
  is a runtime default, not a market rule.

This module has no network code and imports neither ``requests`` nor
``alpaca-py``, so doctor can use it in key-free mode.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from .broker_config import BrokerConfigError, _config_path, _read_file

PROVIDERS = ("alpaca",)
# Stock feeds this runtime can describe. Alpaca has more (boats, overnight,
# otc); they are refused until their delay and coverage are documented here.
FEEDS = ("iex", "sip", "delayed_sip")
ADJUSTMENTS = ("raw", "split", "dividend", "all")
DEFAULT_STALE_AFTER_SECONDS = 300

# What each feed is, as Alpaca documents it. ``declared_delay_seconds`` is
# the delay the feed itself has; observed age is measured separately.
FEED_PROFILES: dict[str, dict[str, object]] = {
    "iex": {
        "coverage": "single_venue_iex",
        "declared_delay_seconds": 0,
        "note": "real time, IEX exchange only: not the consolidated tape (prices and volume differ from SIP)",
    },
    "sip": {
        "coverage": "consolidated_sip",
        "declared_delay_seconds": 0,
        "note": "real time consolidated tape; recent data needs a paid subscription",
    },
    "delayed_sip": {
        "coverage": "consolidated_sip",
        "declared_delay_seconds": 900,
        "note": "consolidated tape delayed 15 minutes; not for intraday entry decisions",
    },
}

_KEYS = {
    "provider",
    "feed",
    "adjustment",
    "require_explicit_feed",
    "allow_silent_feed_fallback",
    "stale_after_seconds",
}


class MarketDataConfigError(ValueError):
    """The market_data settings are invalid."""


@dataclass(frozen=True)
class MarketDataSettings:
    provider: str
    feed: str | None
    adjustment: str | None
    stale_after_seconds: int
    source: str

    @property
    def configured(self) -> bool:
        return self.feed is not None

    def summary(self) -> str:
        feed = self.feed or "not set"
        adjustment = self.adjustment or "not set"
        return f"{self.provider} feed {feed}, bar adjustment {adjustment}"


def _choice(section: Mapping, key: str, allowed: tuple[str, ...]) -> str | None:
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or value not in allowed:
        raise MarketDataConfigError(
            f"market_data.{key}={value!r} is not one of {', '.join(allowed)} (exact, lowercase), or null"
        )
    return value


def parse_market_data(section: object, source: str = "test") -> MarketDataSettings:
    if section is None:
        section = {}
    if not isinstance(section, Mapping):
        raise MarketDataConfigError(f"market_data must be a mapping, got {type(section).__name__}")
    unknown = sorted(str(k) for k in section if k not in _KEYS)
    if unknown:
        raise MarketDataConfigError(
            f"market_data: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(_KEYS))}"
        )
    provider = section.get("provider", "alpaca")
    if provider not in PROVIDERS:
        raise MarketDataConfigError(f"market_data.provider={provider!r} is not one of {', '.join(PROVIDERS)}")
    if section.get("require_explicit_feed", True) is not True:
        raise MarketDataConfigError(
            "market_data.require_explicit_feed must be true: every request names its feed"
        )
    if section.get("allow_silent_feed_fallback", False) is not False:
        raise MarketDataConfigError(
            "market_data.allow_silent_feed_fallback must be false: IEX and SIP are never swapped silently"
        )
    stale = section.get("stale_after_seconds", DEFAULT_STALE_AFTER_SECONDS)
    if isinstance(stale, bool) or not isinstance(stale, int) or stale < 1:
        raise MarketDataConfigError(f"market_data.stale_after_seconds={stale!r} must be a positive integer")
    return MarketDataSettings(
        provider=provider,
        feed=_choice(section, "feed", FEEDS),
        adjustment=_choice(section, "adjustment", ADJUSTMENTS),
        stale_after_seconds=stale,
        source=source,
    )


def load_market_data_settings(env: Mapping[str, str]) -> MarketDataSettings:
    """The ``market_data`` section, or the defaults (no feed) when absent."""
    try:
        path, explicit = _config_path(env)
        if path is not None and path.is_file():
            data = _read_file(path)
            return parse_market_data(data.get("market_data"), f"file:{path}")
    except BrokerConfigError as exc:
        raise MarketDataConfigError(str(exc)) from exc
    if explicit:
        raise MarketDataConfigError(f"{path} does not exist")
    return parse_market_data(None, "default")
