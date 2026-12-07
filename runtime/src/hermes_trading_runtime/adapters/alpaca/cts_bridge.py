"""Hand a captured positions list to the CTS portfolio-manager scripts.

Normalization and reconciliation are CTS's: this module runs the pinned
``normalize_alpaca_positions.py`` and ``reconcile_positions.py`` as
subprocesses and adds nothing to their schema. What CTS treats as operator
assertions (completeness, account attribution, capture instant) is supplied
from the capture manifest, and only when the manifest supports it:

- the positions operation read every page (``complete``),
- the account alias is bound to the observed account id and the account did
  not change between the first and the last account read,
- ``as_of`` is the moment the positions response arrived.

Provenance (capture id, raw file hash, CTS revision) goes to a sidecar next
to the normalized file, never into the CTS snapshot itself.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ...cts import git_revision

SCRIPTS = Path("skills") / "portfolio-manager" / "scripts"
NORMALIZER = "normalize_alpaca_positions.py"
RECONCILER = "reconcile_positions.py"
NORMALIZED_NAME = "positions.cts-normalized.json"
PROVENANCE_NAME = "positions.cts-normalized.provenance.json"
_ALIAS = re.compile(r"[A-Za-z0-9_-]{1,40}")  # CTS account_scope contract


class CtsBridgeError(RuntimeError):
    """The capture cannot be handed to CTS, or CTS refused it."""


@dataclass
class ReconcileOutcome:
    exit_code: int
    report: dict
    output_dir: Path | None


def _script(cts_root: Path, name: str) -> Path:
    path = cts_root / SCRIPTS / name
    if not path.is_file():
        raise CtsBridgeError(f"{path} not found; CTS checkout lacks portfolio-manager/{name}")
    return path


def _manifest(capture_dir: Path) -> dict:
    try:
        return json.loads((capture_dir / "manifest.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CtsBridgeError(f"{capture_dir} has no manifest.json; not a finished capture") from None


def _positions_basis(manifest: dict) -> tuple[str, str, str]:
    """(alias, as_of, raw file name) or CtsBridgeError explaining why not."""
    if manifest.get("status") == "account_mismatch":
        raise CtsBridgeError("capture status is account_mismatch; positions are not attributable to an account")
    op = (manifest.get("operations") or {}).get("positions")
    if not op or op.get("status") != "complete" or op.get("complete") is not True:
        state = op.get("status") if op else "not requested"
        raise CtsBridgeError(f"positions were not read completely (status {state}); CTS needs a complete list")
    account = manifest.get("account") or {}
    alias = account.get("alias")
    if not alias or not _ALIAS.fullmatch(alias):
        raise CtsBridgeError(
            "broker.account_alias is not set or is not a CTS account_scope ([A-Za-z0-9_-]{1,40}); "
            "set it and capture again"
        )
    if account.get("binding") not in ("new", "verified"):
        raise CtsBridgeError(f"account binding is {account.get('binding')!r}; the alias is not bound to the observed account")
    recheck = account.get("recheck") or {}
    if recheck.get("account_id") != account.get("account_id"):
        raise CtsBridgeError("the account was not re-read after the capture; cannot confirm it did not change")
    files = [f for f in manifest.get("files") or [] if f.get("operation") == "positions"]
    if len(files) != 1:
        raise CtsBridgeError(f"expected one positions file in the manifest, found {len(files)}")
    return alias, files[0]["received_at"], files[0]["path"]


def normalize_positions(capture_dir: Path, cts_root: Path, *, python: str = sys.executable) -> tuple[Path, dict]:
    """Run the CTS normalizer on a capture. Returns (normalized file, provenance)."""
    manifest = _manifest(capture_dir)
    alias, as_of, raw_name = _positions_basis(manifest)
    raw = capture_dir / raw_name
    entry = next(f for f in manifest["files"] if f["path"] == raw_name)
    digest = hashlib.sha256(raw.read_bytes()).hexdigest()
    if digest != entry["sha256"]:
        raise CtsBridgeError(f"{raw} does not match the hash in the manifest; it was changed after capture")
    output = capture_dir / NORMALIZED_NAME
    if output.exists():
        raise CtsBridgeError(f"{output} already exists; captures are normalized once")
    script = _script(cts_root, NORMALIZER)
    proc = subprocess.run(
        [python, str(script), "--positions-json", str(raw), "--account-scope", alias,
         "--as-of", as_of, "--confirm-complete", "--output", str(output)],
        capture_output=True, text=True, check=False, timeout=60, cwd=str(script.parent),
    )
    if proc.returncode != 0:
        raise CtsBridgeError(f"CTS {NORMALIZER} refused the capture: {proc.stderr.strip() or proc.stdout.strip()}")
    provenance = {
        "schema_version": 1,
        "capture_id": manifest["capture_id"],
        "provider": manifest["provider"],
        "environment": manifest["environment"],
        "account_id": manifest["account"]["account_id"],
        "account_scope": alias,
        "as_of": as_of,
        "as_of_basis": "time the positions response was received",
        "complete_basis": "positions read in full; alias bound to the observed account; account re-read unchanged",
        "source_file": raw_name,
        "source_sha256": digest,
        "normalized_file": NORMALIZED_NAME,
        "normalized_sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
        "cts": {"script": str(SCRIPTS / NORMALIZER), "revision": git_revision(cts_root)},
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    sidecar = capture_dir / PROVENANCE_NAME
    sidecar.write_text(json.dumps(provenance, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    sidecar.chmod(0o600)
    return output, provenance


def reconcile_positions(
    normalized: Path, memory_snapshot: Path, cts_root: Path, *, output_dir: Path | None = None,
    python: str = sys.executable,
) -> ReconcileOutcome:
    """Run the CTS comparator. Its report is returned unchanged."""
    script = _script(cts_root, RECONCILER)
    cmd = [python, str(script), "--broker", str(normalized), "--memory", str(memory_snapshot)]
    if output_dir is not None:
        cmd += ["--output-dir", str(output_dir)]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60, cwd=str(script.parent))
    try:
        report = json.loads(proc.stdout)
    except ValueError:
        raise CtsBridgeError(f"CTS {RECONCILER} gave no report: {proc.stderr.strip()}") from None
    return ReconcileOutcome(proc.returncode, report, output_dir)
