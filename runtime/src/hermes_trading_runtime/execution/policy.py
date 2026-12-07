"""The execution policy: the only switch that turns Paper execution on.

``<HERMES_EXECUTION_DIR>/policy.yaml`` (default
``${HOME}/trading-research/execution/policy.yaml``). Without the file, or
with ``enabled: false``, execution is disabled. The research runtime config
(``execution.enabled``) stays refused by ``broker_config``: the research
side never turns execution on.

The file holds no secrets. Every risk limit is required; a missing or null
limit is an error and is never estimated from the account. Scope is fixed
for this stage: ``environment: paper``, one account, one strategy,
``instruments: us_equity_long``.
"""
from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, fields
from decimal import Decimal, InvalidOperation
from pathlib import Path

import yaml

from ..broker_config import BrokerConfigError, _StrictLoader
from ..paths import PathConfigError, expand_path, protected_roots, resolve_paths

EXECUTION_DIR_ENV = "HERMES_EXECUTION_DIR"
DEFAULT_EXECUTION_DIR = "${HOME}/trading-research/execution"
POLICY_FILE = "policy.yaml"
POLICY_VERSION = 1

ENVIRONMENTS = ("paper",)
INSTRUMENTS = ("us_equity_long",)

# max_daily_loss and max_gross_exposure (HERMES-09c) are mechanical limits on
# broker figures (last_equity - equity, and the market value of positions plus
# reserved entries). They are separate from the CTS circuit breaker, which
# reads the realized-P&L journal.
DECIMAL_LIMITS = ("max_order_notional", "max_reserved_notional", "min_equity", "max_daily_loss", "max_gross_exposure")
INT_LIMITS = (
    "max_quantity",
    "max_open_positions",
    "max_new_entries_per_day",
    "max_account_age_seconds",
    "max_reconciliation_age_seconds",
    "max_quote_age_seconds",
    "max_limit_above_ask_bps",
    "max_gate_report_age_minutes",
    "authorization_ttl_minutes",
    # HERMES-09c: the mechanical protective stop below the average entry price,
    # and how far below the bid an exit limit may be.
    "protective_stop_bps",
    "max_limit_below_bid_bps",
)
REQUIRED_LIMITS = DECIMAL_LIMITS + INT_LIMITS

_TOP_KEYS = {"version", "enabled", "environment", "account", "strategy", "instruments", "authorized_operators", "limits"}
_ACCOUNT_KEYS = {"provider", "account_id", "account_alias"}


class _PolicyLoader(_StrictLoader):
    """Strict loader where only true/false (any case) are booleans; yes/no/on/off stay strings."""


_PolicyLoader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:bool"]
    for first, resolvers in _StrictLoader.yaml_implicit_resolvers.items()
}
_PolicyLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF")
)


class ExecutionPolicyError(ValueError):
    """The execution policy is missing something or contradicts this stage."""


@dataclass(frozen=True)
class Limits:
    max_order_notional: Decimal
    max_reserved_notional: Decimal
    min_equity: Decimal
    max_daily_loss: Decimal
    max_gross_exposure: Decimal
    max_quantity: int
    max_open_positions: int
    max_new_entries_per_day: int
    max_account_age_seconds: int
    max_reconciliation_age_seconds: int
    max_quote_age_seconds: int
    max_limit_above_ask_bps: int
    max_gate_report_age_minutes: int
    authorization_ttl_minutes: int
    protective_stop_bps: int
    max_limit_below_bid_bps: int

    def as_text(self) -> dict[str, str]:
        return {f.name: str(getattr(self, f.name)) for f in fields(self)}


@dataclass(frozen=True)
class ExecutionPolicy:
    path: Path
    sha256: str
    environment: str
    provider: str
    account_id: str
    account_alias: str | None
    strategy: str
    instruments: str
    authorized_operators: tuple[str, ...]
    limits: Limits


@dataclass(frozen=True)
class PolicyState:
    enabled: bool
    policy: ExecutionPolicy | None
    reason: str
    directory: Path


def execution_dir(env: Mapping[str, str]) -> Path:
    """The execution directory, refused when it overlaps research data or Hermes."""
    raw = (env.get(EXECUTION_DIR_ENV) or "").strip()
    try:
        if raw:
            directory = expand_path(raw, env, EXECUTION_DIR_ENV)
        elif env.get("HOME"):
            directory = expand_path(DEFAULT_EXECUTION_DIR, env, EXECUTION_DIR_ENV)
        else:
            raise ExecutionPolicyError(f"{EXECUTION_DIR_ENV} is unset and HOME is not set")
        research = resolve_paths(env)
        guarded = [
            ("the research state dir", research.state_dir),
            ("the research ticket dir", research.ticket_dir),
            *[("the Hermes home or profile", root) for root in protected_roots(env, None)],
        ]
    except PathConfigError as exc:
        raise ExecutionPolicyError(str(exc)) from exc
    real = Path(os.path.realpath(directory))
    for label, root in guarded:
        real_root = Path(os.path.realpath(root))
        if real == real_root or real_root in real.parents or real in real_root.parents:
            raise ExecutionPolicyError(
                f"{EXECUTION_DIR_ENV}={directory} overlaps {label} ({root}); "
                "keep the execution ledger apart from research data"
            )
    return directory


def _decimal_limit(name: str, value: object) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (str, int)):
        raise ExecutionPolicyError(f"limits.{name}={value!r} must be a decimal string or an integer")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ExecutionPolicyError(f"limits.{name}={value!r} is not a decimal") from None
    if not number.is_finite() or number <= 0:
        raise ExecutionPolicyError(f"limits.{name}={value!r} must be greater than 0")
    return number


def _int_limit(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ExecutionPolicyError(f"limits.{name}={value!r} must be a positive integer")
    return value


_YAML11_BOOL_WORDS = {"y", "yes", "n", "no", "on", "off", "true", "false"}


def _string(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ExecutionPolicyError(f"{where}={value!r} must be a non-empty string without surrounding spaces")
    if value.lower() in _YAML11_BOOL_WORDS:
        raise ExecutionPolicyError(f"{where}={value!r} reads as a boolean in YAML 1.1; use another name")
    return value


def _mapping(value: object, where: str) -> Mapping:
    if not isinstance(value, Mapping):
        raise ExecutionPolicyError(f"{where} must be a mapping")
    return value


def _reject_unknown(section: Mapping, allowed: set[str], where: str) -> None:
    unknown = sorted(str(k) for k in section if k not in allowed)
    if unknown:
        raise ExecutionPolicyError(f"{where}: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}")


def _parse(path: Path, raw: bytes) -> ExecutionPolicy | None:
    try:
        data = yaml.load(raw.decode("utf-8"), Loader=_PolicyLoader)  # noqa: S506 - SafeLoader subclass
    except BrokerConfigError as exc:
        raise ExecutionPolicyError(f"{path}: {exc}") from exc
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ExecutionPolicyError(f"{path}: not valid YAML ({exc.__class__.__name__})") from exc
    data = _mapping(data, str(path))
    _reject_unknown(data, _TOP_KEYS, str(path))

    enabled = data.get("enabled")
    if not isinstance(enabled, bool):
        raise ExecutionPolicyError(f"{path}: enabled must be true or false")
    if not enabled:
        return None

    missing_top = sorted(_TOP_KEYS - set(data))
    if missing_top:
        raise ExecutionPolicyError(f"{path}: required key(s) missing: {', '.join(missing_top)}")
    if type(data["version"]) is not int or data["version"] != POLICY_VERSION:
        raise ExecutionPolicyError(f"version={data['version']!r}: this runtime reads policy version {POLICY_VERSION}")
    environment = data["environment"]
    if environment not in ENVIRONMENTS:
        raise ExecutionPolicyError(
            f"environment={environment!r}: only paper is accepted; live needs a separate, explicit change "
            "(see docs/12 Live migration conditions)"
        )
    account = _mapping(data["account"], "account")
    _reject_unknown(account, _ACCOUNT_KEYS, "account")
    if account.get("provider") != "alpaca":
        raise ExecutionPolicyError(f"account.provider={account.get('provider')!r} must be alpaca")
    if "account_id" not in account:
        raise ExecutionPolicyError("account.account_id is required: the ledger is bound to one broker account")
    account_id = _string(account["account_id"], "account.account_id")
    alias = account.get("account_alias")
    if alias is not None:
        alias = _string(alias, "account.account_alias")
    strategy = _string(data["strategy"], "strategy")
    if data["instruments"] not in INSTRUMENTS:
        raise ExecutionPolicyError(f"instruments={data['instruments']!r}: only us_equity_long is accepted at this stage")
    operators = data["authorized_operators"]
    if not isinstance(operators, list) or not operators:
        raise ExecutionPolicyError("authorized_operators must list at least one operator")
    operators = tuple(_string(o, "authorized_operators[]") for o in operators)

    limits = _mapping(data["limits"], "limits")
    _reject_unknown(limits, set(REQUIRED_LIMITS), "limits")
    missing = [name for name in REQUIRED_LIMITS if limits.get(name) is None]
    if missing:
        raise ExecutionPolicyError(
            f"limits not set: {', '.join(missing)}. The execution component does not estimate risk limits; "
            "set each one explicitly"
        )
    parsed = {name: _decimal_limit(name, limits[name]) for name in DECIMAL_LIMITS}
    parsed |= {name: _int_limit(name, limits[name]) for name in INT_LIMITS}

    return ExecutionPolicy(
        path=path,
        sha256=hashlib.sha256(raw).hexdigest(),
        environment=environment,
        provider="alpaca",
        account_id=account_id,
        account_alias=alias,
        strategy=strategy,
        instruments=data["instruments"],
        authorized_operators=operators,
        limits=Limits(**parsed),
    )


def _check_owner_mode(path: Path, info: os.stat_result, hint: str) -> None:
    if info.st_uid != os.geteuid():
        raise ExecutionPolicyError(f"{path} is owned by uid {info.st_uid}, not the user running execution")
    if info.st_mode & 0o022:
        raise ExecutionPolicyError(f"{path} is writable by group or others; {hint}")


def _check_private(path: Path, label: str, *, missing_ok: bool) -> None:
    """The execution dir must be the execution user's, a real directory, not writable by others."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        if missing_ok:
            return
        raise ExecutionPolicyError(f"{label} {path} does not exist") from None
    if not stat.S_ISDIR(info.st_mode):
        raise ExecutionPolicyError(f"{label} {path} is not a directory (symlinks are refused)")
    _check_owner_mode(path, info, "chmod 700 it")


def load_execution_policy(env: Mapping[str, str]) -> PolicyState:
    directory = execution_dir(env)
    path = directory / POLICY_FILE
    _check_private(directory, "execution dir", missing_ok=True)
    # One descriptor for the checks and the read: no swap between them, no symlink followed.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return PolicyState(False, None, f"no execution policy at {path}; execution is disabled", directory)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ExecutionPolicyError(f"{path} is not a regular file (symlinks are refused)") from exc
        raise ExecutionPolicyError(f"{path}: cannot read ({exc.strerror})") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ExecutionPolicyError(f"{path} is not a regular file (symlinks are refused)")
        _check_owner_mode(path, info, "chmod 600 it")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read()
    finally:
        if fd >= 0:
            os.close(fd)
    policy = _parse(path, raw)
    if policy is None:
        return PolicyState(False, None, f"{path} says enabled: false; execution is disabled", directory)
    return PolicyState(True, policy, f"enabled by {path}", directory)
