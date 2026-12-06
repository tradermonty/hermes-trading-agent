"""Alpaca account observation (HERMES-04a): read-only, Personal Trading API.

Public surface: the read operations in ``OBSERVE_OPERATIONS`` (through
``AlpacaObserver``), ``run_capture`` to save raw responses with a capture
manifest, and the CTS hand-off in ``cts_bridge``. Nothing here exposes order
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
from .transport import ALLOWED_GET_PATHS, MutationRefused

__all__ = [
    "ALLOWED_GET_PATHS",
    "OBSERVE_OPERATIONS",
    "AdapterUnavailable",
    "AlpacaCredentials",
    "AlpacaObserver",
    "CaptureOptions",
    "CaptureResult",
    "CredentialsError",
    "FetchError",
    "MutationRefused",
    "load_credentials",
    "run_capture",
]
