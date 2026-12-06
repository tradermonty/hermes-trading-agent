"""Broker settings: which environment, what access, whether execution exists.

``environment`` (paper / live) and ``access`` (read / execute) are validated
separately. With no settings file the defaults are alpaca / paper / read and
execution disabled. A settings file must state provider, environment and
access explicitly; unknown keys and unknown values are errors, never guesses.

The legacy ``ALPACA_PAPER`` flag is read strictly (``true`` / ``false``, any
case) and only to migrate: it maps to ``environment`` and is refused when it
contradicts the settings file.

Settings never hold secret values. Credentials stay with the broker adapter
(``broker.credentials_file``, owned by another OS user); see ``boundary``.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from .paths import PathConfigError, expand_path

CONFIG_ENV = "HERMES_TRADING_CONFIG"
DEFAULT_CONFIG = "${HOME}/trading-research/config.yaml"
LEGACY_PAPER_ENV = "ALPACA_PAPER"

PROVIDERS = ("alpaca",)
ENVIRONMENTS = ("paper", "live")
ACCESS_LEVELS = ("read", "execute")
EXPECTED_TRADING_ENDPOINTS = {
    "paper": "https://paper-api.alpaca.markets",
    "live": "https://api.alpaca.markets",
}
# Environment variables Alpaca SDKs and older setups use to point at a
# trading endpoint. Any of them that disagrees with the settings is refused.
ENDPOINT_ENV_NAMES = ("APCA_API_BASE_URL", "ALPACA_BASE_URL", "ALPACA_ENDPOINT")

_TOP_KEYS = {"broker", "execution"}
_BROKER_KEYS = {"provider", "environment", "access", "account_alias", "endpoint", "credentials_file"}
_EXECUTION_KEYS = {"enabled"}


class BrokerConfigError(ValueError):
    """The broker settings are invalid or contradict each other."""


@dataclass(frozen=True)
class BrokerSettings:
    provider: str
    environment: str
    access: str
    execution_enabled: bool
    account_alias: str | None
    endpoint: str
    credentials_file: Path | None
    source: str
    warnings: tuple[str, ...] = ()

    def summary(self) -> str:
        execution = "enabled" if self.execution_enabled else "disabled"
        alias = f", account {self.account_alias}" if self.account_alias else ""
        return f"{self.provider} {self.environment}/{self.access}, execution {execution}{alias}"


def _choice(section: Mapping, key: str, allowed: tuple[str, ...], where: str) -> str:
    if key not in section:
        raise BrokerConfigError(f"{where}.{key} is required (one of {', '.join(allowed)})")
    value = section[key]
    if not isinstance(value, str) or value not in allowed:
        raise BrokerConfigError(
            f"{where}.{key}={value!r} is not one of {', '.join(allowed)} (exact, lowercase)"
        )
    return value


def _mapping(value: object, where: str) -> Mapping:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise BrokerConfigError(f"{where} must be a mapping, got {type(value).__name__}")
    return value


def _reject_unknown(section: Mapping, allowed: set[str], where: str) -> None:
    unknown = sorted(str(k) for k in section if k not in allowed)
    if unknown:
        raise BrokerConfigError(
            f"{where}: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}"
        )


def _normalise_endpoint(value: object, environment: str, where: str) -> str:
    expected = EXPECTED_TRADING_ENDPOINTS[environment]
    if not isinstance(value, str) or value.rstrip("/") != expected:
        raise BrokerConfigError(
            f"{where}={value!r} is not the {environment} trading endpoint {expected}"
        )
    return expected


def _legacy_environment(env: Mapping[str, str]) -> str | None:
    raw = env.get(LEGACY_PAPER_ENV)
    if raw is None or raw == "":
        return None
    lowered = raw.lower()
    if raw != raw.strip() or lowered not in ("true", "false"):
        raise BrokerConfigError(
            f"{LEGACY_PAPER_ENV}={raw!r} is not true or false; "
            "set broker.environment in the runtime config instead"
        )
    return "paper" if lowered == "true" else "live"


def _config_path(env: Mapping[str, str]) -> tuple[Path | None, bool]:
    """(path, explicit). A missing default file means "use defaults"."""
    raw = (env.get(CONFIG_ENV) or "").strip()
    try:
        if raw:
            return expand_path(raw, env, CONFIG_ENV), True
        if not env.get("HOME"):
            return None, False
        return expand_path(DEFAULT_CONFIG, env, CONFIG_ENV), False
    except PathConfigError as exc:
        raise BrokerConfigError(str(exc)) from exc


def _read_file(path: Path) -> Mapping:
    try:
        data = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        raise BrokerConfigError(f"{path}: not valid YAML ({exc.__class__.__name__})") from exc
    except OSError as exc:
        raise BrokerConfigError(f"{path}: cannot read ({exc.strerror})") from exc
    return _mapping(data, str(path))


def load_broker_settings(env: Mapping[str, str]) -> BrokerSettings:
    path, explicit = _config_path(env)
    legacy = _legacy_environment(env)
    warnings: list[str] = []

    if path is not None and path.is_file():
        data = _read_file(path)
        _reject_unknown(data, _TOP_KEYS, str(path))
        broker = _mapping(data.get("broker"), "broker")
        if "broker" not in data:
            raise BrokerConfigError(f"{path}: broker section is required")
        _reject_unknown(broker, _BROKER_KEYS, "broker")
        execution = _mapping(data.get("execution"), "execution")
        _reject_unknown(execution, _EXECUTION_KEYS, "execution")
        provider = _choice(broker, "provider", PROVIDERS, "broker")
        environment = _choice(broker, "environment", ENVIRONMENTS, "broker")
        access = _choice(broker, "access", ACCESS_LEVELS, "broker")
        enabled = execution.get("enabled", False)
        if not isinstance(enabled, bool):
            raise BrokerConfigError(f"execution.enabled={enabled!r} must be true or false (YAML boolean)")
        alias = broker.get("account_alias")
        if alias is not None and (not isinstance(alias, str) or not alias.strip()):
            raise BrokerConfigError(f"broker.account_alias={alias!r} must be a non-empty string")
        endpoint = (
            _normalise_endpoint(broker["endpoint"], environment, "broker.endpoint")
            if "endpoint" in broker
            else EXPECTED_TRADING_ENDPOINTS[environment]
        )
        credentials_file = None
        if broker.get("credentials_file") is not None:
            raw_cred = broker["credentials_file"]
            if not isinstance(raw_cred, str):
                raise BrokerConfigError("broker.credentials_file must be a string path")
            try:
                credentials_file = expand_path(raw_cred, env, "broker.credentials_file")
            except PathConfigError as exc:
                raise BrokerConfigError(str(exc)) from exc
        source = f"file:{path}"
        if legacy is not None:
            if legacy != environment:
                raise BrokerConfigError(
                    f"{LEGACY_PAPER_ENV}={env[LEGACY_PAPER_ENV]} ({legacy}) contradicts "
                    f"broker.environment={environment} in {path}; remove {LEGACY_PAPER_ENV}"
                )
            warnings.append(f"{LEGACY_PAPER_ENV} agrees with {path}; remove {LEGACY_PAPER_ENV}")
    elif explicit:
        raise BrokerConfigError(f"{CONFIG_ENV}={path} does not exist")
    else:
        provider, access, enabled, alias, credentials_file = "alpaca", "read", False, None, None
        if legacy is not None:
            environment = legacy
            source = f"legacy:{LEGACY_PAPER_ENV}"
            warnings.append(
                f"{LEGACY_PAPER_ENV} is deprecated; write broker.environment: {legacy} "
                f"in {path or DEFAULT_CONFIG} and remove {LEGACY_PAPER_ENV}"
            )
        else:
            environment, source = "paper", "default"
        endpoint = EXPECTED_TRADING_ENDPOINTS[environment]

    for name in ENDPOINT_ENV_NAMES:
        value = env.get(name)
        if value:
            _normalise_endpoint(value, environment, name)

    if access == "execute" and not enabled:
        raise BrokerConfigError("broker.access=execute contradicts execution.enabled=false")
    if enabled:
        raise BrokerConfigError(
            "execution.enabled=true: order execution is not available in this runtime "
            "(planned as a separate component, HERMES-09)"
        )

    return BrokerSettings(
        provider=provider,
        environment=environment,
        access=access,
        execution_enabled=enabled,
        account_alias=alias,
        endpoint=endpoint,
        credentials_file=credentials_file,
        source=source,
        warnings=tuple(warnings),
    )
