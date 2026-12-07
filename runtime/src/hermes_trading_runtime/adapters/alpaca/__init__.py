"""Alpaca account observation (HERMES-04a) and market data (HERMES-04b): read-only.

Public surface: the read operations in ``OBSERVE_OPERATIONS`` (through
``AlpacaObserver``), ``run_capture`` to save raw responses with a capture
manifest, the CTS hand-off in ``cts_bridge``, and stock market data with an
explicit feed (``AlpacaMarketData``, ``run_market_data_capture``,
``verified_ohlcv``, ``check_entitlement``). Nothing here exposes order
placement, cancels, liquidation, account configuration, watchlists, the SDK
client, its session or arbitrary HTTP.
"""
from .capture import CaptureOptions, CaptureResult, run_capture
from .client import (
    OBSERVE_OPERATIONS,
    AdapterUnavailable,
    AlpacaCredentials,
    AlpacaObserver,
    CredentialsError,
    FetchError,
    load_credentials,
)
from .market_data import (
    MARKET_DATA_ENDPOINT,
    MARKET_DATA_OPERATIONS,
    MARKET_DATA_PATHS,
    AlpacaMarketData,
    MarketDataMismatch,
    MarketDataRequest,
    MarketDataResult,
    NotVerifiedOhlcv,
    check_entitlement,
    entitlement_path,
    load_market_data_capture,
    run_market_data_capture,
    verified_ohlcv,
)
from .transport import ALLOWED_GET_PATHS, MutationRefused

__all__ = [
    "ALLOWED_GET_PATHS",
    "MARKET_DATA_ENDPOINT",
    "MARKET_DATA_OPERATIONS",
    "MARKET_DATA_PATHS",
    "OBSERVE_OPERATIONS",
    "AdapterUnavailable",
    "AlpacaCredentials",
    "AlpacaMarketData",
    "AlpacaObserver",
    "CaptureOptions",
    "CaptureResult",
    "CredentialsError",
    "FetchError",
    "MarketDataMismatch",
    "MarketDataRequest",
    "MarketDataResult",
    "MutationRefused",
    "NotVerifiedOhlcv",
    "check_entitlement",
    "entitlement_path",
    "load_credentials",
    "load_market_data_capture",
    "run_capture",
    "run_market_data_capture",
    "verified_ohlcv",
]
