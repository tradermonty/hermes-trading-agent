"""HERMES-04a: captured positions go through the pinned CTS normalizer and comparator.

Needs a claude-trading-skills checkout in CLAUDE_TRADING_SKILLS_REPO. Without
one the tests skip, unless HERMES_REQUIRE_UPSTREAM=1 (CI), where a missing
checkout fails the run instead of passing silently.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from conftest import require_alpaca  # noqa: E402

require_alpaca()

from alpaca_fakes import ACCOUNT_ID, FakeAlpaca  # noqa: E402
from test_alpaca_observe import capture, settings  # noqa: E402

from hermes_trading_runtime.adapters.alpaca.cts_bridge import (  # noqa: E402
    NORMALIZED_NAME,
    CtsBridgeError,
    normalize_positions,
    reconcile_positions,
)


def _cts_root() -> Path:
    raw = os.environ.get("CLAUDE_TRADING_SKILLS_REPO", "")
    root = Path(raw) if raw else None
    if root is None or not (root / "skills" / "portfolio-manager" / "scripts" / "normalize_alpaca_positions.py").is_file():
        if os.environ.get("HERMES_REQUIRE_UPSTREAM") == "1":
            pytest.fail("HERMES_REQUIRE_UPSTREAM=1 but CLAUDE_TRADING_SKILLS_REPO has no portfolio-manager scripts")
        pytest.skip("CLAUDE_TRADING_SKILLS_REPO not set (CTS contract tests)")
    return root


@pytest.fixture
def cts() -> Path:
    return _cts_root()


@pytest.fixture
def state(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir(mode=0o700)
    return path


def memory_snapshot(path: Path, as_of: str, positions: list[dict], scope: str = "paper_main") -> Path:
    path.write_text(json.dumps({"schema_version": 1, "account_scope": scope, "as_of": as_of,
                                "complete": True, "positions": positions}))
    return path


def test_cts_fictional_positions_normalize_and_match(state, cts, tmp_path):
    fictional = json.loads((cts / "skills/portfolio-manager/assets/fictional_alpaca_positions.json").read_text())
    result = capture(state, FakeAlpaca({"/v2/positions": fictional}))
    assert result.status == "complete"
    normalized, provenance = normalize_positions(result.capture_dir, cts)
    snapshot = json.loads(normalized.read_text())
    assert snapshot["complete"] is True
    assert snapshot["account_scope"] == "paper_main"
    # No Hermes fields in the CTS snapshot; provenance is a sidecar.
    assert set(snapshot) == {"schema_version", "account_scope", "as_of", "complete", "positions"}
    assert provenance["account_id"] == ACCOUNT_ID
    assert provenance["source_sha256"] == next(
        f["sha256"] for f in result.manifest["files"] if f["operation"] == "positions"
    )
    assert provenance["cts"]["script"].endswith("normalize_alpaca_positions.py")
    # The CTS fixture holds a long and a short; signs follow Alpaca's side field.
    assert {p["symbol"]: (p["direction"], p["quantity"]) for p in snapshot["positions"]} == {
        "FICTA": ("LONG", "2.5"), "FICTB": ("SHORT", "1"),
    }
    # trader-memory is long-only, so the short can never match: CTS asks for review.
    longs = [p for p in snapshot["positions"] if p["direction"] == "LONG"]
    memory = memory_snapshot(tmp_path / "memory.json", snapshot["as_of"], longs)
    outcome = reconcile_positions(normalized, memory, cts, output_dir=tmp_path / "reports")
    assert outcome.report["status"] == "REVIEW_REQUIRED"
    assert {i["symbol"]: i["status"] for i in outcome.report["items"]} == {"FICTA": "MATCH", "FICTB": "BROKER_ONLY"}
    assert (tmp_path / "reports" / "reconciliation_report.md").is_file()
    # Long-only capture against the same memory: MATCH, and CTS lets manual review continue.
    only_long = capture(state, FakeAlpaca({"/v2/positions": [fictional[0]]}))
    normalized2, _ = normalize_positions(only_long.capture_dir, cts)
    snap2 = json.loads(normalized2.read_text())
    memory2 = memory_snapshot(tmp_path / "memory2.json", snap2["as_of"], snap2["positions"])
    outcome2 = reconcile_positions(normalized2, memory2, cts)
    assert outcome2.exit_code == 0
    assert outcome2.report["status"] == "MATCH" and outcome2.report["can_continue"] is True


def test_fractional_and_mismatch_go_to_review(state, cts, tmp_path):
    result = capture(state, FakeAlpaca())
    normalized, _ = normalize_positions(result.capture_dir, cts)
    snapshot = json.loads(normalized.read_text())
    assert {p["symbol"]: p["quantity"] for p in snapshot["positions"]} == {"FICTA": "10", "FICTB": "0.125"}
    memory = memory_snapshot(
        tmp_path / "memory.json", snapshot["as_of"],
        [{"symbol": "FICTA", "asset_type": "equity", "direction": "LONG", "quantity": "10"}],
    )
    outcome = reconcile_positions(normalized, memory, cts)
    assert outcome.exit_code == 1
    assert outcome.report["status"] == "REVIEW_REQUIRED"
    assert outcome.report["can_continue"] is False
    statuses = {i["symbol"]: i["status"] for i in outcome.report["items"]}
    assert statuses == {"FICTA": "MATCH", "FICTB": "BROKER_ONLY"}


def test_empty_positions_are_a_verified_empty_account(state, cts):
    result = capture(state, FakeAlpaca({"/v2/positions": []}))
    normalized, _ = normalize_positions(result.capture_dir, cts)
    assert json.loads(normalized.read_text())["positions"] == []


def test_incomplete_or_unbound_captures_are_not_normalized(state, cts):
    failed = capture(state, FakeAlpaca({"/v2/positions": (503, {"message": "down"})}), max_attempts=1)
    with pytest.raises(CtsBridgeError, match="not read completely"):
        normalize_positions(failed.capture_dir, cts)
    unaliased = capture(state, FakeAlpaca(), s=settings(alias=None))
    with pytest.raises(CtsBridgeError, match="account_alias"):
        normalize_positions(unaliased.capture_dir, cts)
    assert not (failed.capture_dir / NORMALIZED_NAME).exists()


def test_raw_file_changed_after_capture_is_refused(state, cts):
    result = capture(state, FakeAlpaca())
    raw = result.capture_dir / "positions-001.json"
    raw.write_text("[]")
    with pytest.raises(CtsBridgeError, match="hash"):
        normalize_positions(result.capture_dir, cts)


def test_unsupported_instrument_is_refused_by_cts(state, cts):
    crypto = [{"symbol": "BTCUSD", "asset_class": "crypto", "side": "long", "qty": "0.01"}]
    result = capture(state, FakeAlpaca({"/v2/positions": crypto}))
    with pytest.raises(CtsBridgeError, match="us_equity"):
        normalize_positions(result.capture_dir, cts)
