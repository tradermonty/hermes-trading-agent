"""VCP shadow settings: ``strategies.vcp_intraday`` and ``delivery`` (HERMES-07).

Read from the runtime config file (``HERMES_TRADING_CONFIG``)::

    strategies:
      vcp_intraday:
        enabled: false     # default; true only takes effect when the pinned CTS ships the judge
        mode: shadow       # the only mode: monitor and notify, never order
    delivery:
      default: local       # the only channel: files under <state>/outbox/vcp/

Anything else is refused rather than guessed.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from ..broker_config import BrokerConfigError, _config_path, _read_file

MODES = ("shadow",)
DELIVERY_CHANNELS = ("local",)
_VCP_KEYS = {"enabled", "mode"}
_STRATEGY_KEYS = {"vcp_intraday"}
_DELIVERY_KEYS = {"default"}


class VcpConfigError(ValueError):
    """The VCP shadow settings are invalid."""


@dataclass(frozen=True)
class VcpSettings:
    enabled: bool
    mode: str
    delivery: str
    source: str


def _mapping(value: object, where: str) -> Mapping:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise VcpConfigError(f"{where} must be a mapping, got {type(value).__name__}")
    return value


def _reject_unknown(section: Mapping, allowed: set[str], where: str) -> None:
    unknown = sorted(str(k) for k in section if k not in allowed)
    if unknown:
        raise VcpConfigError(f"{where}: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}")


def parse_vcp(strategies: object, delivery: object, source: str = "test") -> VcpSettings:
    strategies = _mapping(strategies, "strategies")
    _reject_unknown(strategies, _STRATEGY_KEYS, "strategies")
    section = _mapping(strategies.get("vcp_intraday"), "strategies.vcp_intraday")
    _reject_unknown(section, _VCP_KEYS, "strategies.vcp_intraday")
    enabled = section.get("enabled", False)
    if not isinstance(enabled, bool):
        raise VcpConfigError(f"strategies.vcp_intraday.enabled={enabled!r} must be true or false")
    mode = section.get("mode", "shadow")
    if mode not in MODES:
        raise VcpConfigError(
            f"strategies.vcp_intraday.mode={mode!r} is not supported; the only mode is shadow (no orders)"
        )
    delivery = _mapping(delivery, "delivery")
    _reject_unknown(delivery, _DELIVERY_KEYS, "delivery")
    channel = delivery.get("default", "local")
    if channel not in DELIVERY_CHANNELS:
        raise VcpConfigError(f"delivery.default={channel!r} is not supported; the only channel is local")
    return VcpSettings(enabled=enabled, mode=mode, delivery=channel, source=source)


def load_vcp_settings(env: Mapping[str, str]) -> VcpSettings:
    """The VCP settings from the config file, or the defaults (disabled) when absent."""
    try:
        path, explicit = _config_path(env)
        if path is not None and path.is_file():
            data = _read_file(path)
            return parse_vcp(data.get("strategies"), data.get("delivery"), f"file:{path}")
    except BrokerConfigError as exc:
        raise VcpConfigError(str(exc)) from exc
    if explicit:
        raise VcpConfigError(f"{path} does not exist")
    return parse_vcp(None, None, "default")
