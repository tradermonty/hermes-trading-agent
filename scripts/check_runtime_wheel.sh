#!/usr/bin/env bash
# Build the runtime wheel from a distributed copy of the profile, install it
# into a throwaway venv, and run it from a directory outside any checkout.
# Then reinstall, uninstall and reinstall again and prove that state and
# profile user files were not touched.
#
# Usage: scripts/check_runtime_wheel.sh [PYTHON]   (default: python3)
# Needs: git, the given Python >= 3.11 with venv. No network beyond pip
# fetching the build backend and PyYAML. Never touches $HOME: everything
# runs under a temp dir that is removed on exit.
set -euo pipefail
export PIP_DISABLE_PIP_VERSION_CHECK=1

PY="${1:-python3}"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/hermes-runtime-wheel.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

say() { printf '== %s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

# 1. Distribute: the tracked tree as a profile install would receive it
#    (working-tree copy of tracked files, so uncommitted edits are tested too).
say "distribute tracked files to a temp profile"
PROFILE="$WORK/profile"
mkdir -p "$PROFILE"
# Via a file, not a pipe: bsdtar reports a write error when the reader stops
# before the archive's trailing padding.
(cd "$REPO" && git ls-files -z | tar --null -T - -cf "$WORK/tree.tar")
tar -xf "$WORK/tree.tar" -C "$PROFILE"
[ -f "$PROFILE/runtime/pyproject.toml" ] || fail "runtime/ missing from the distributed tree"

# 2. Build the wheel from the distributed copy, not the source checkout.
say "build wheel"
"$PY" -m venv "$WORK/build-venv"
"$WORK/build-venv/bin/python" -m pip install -q --upgrade pip build
"$WORK/build-venv/bin/python" -m build --wheel --outdir "$WORK/dist" "$PROFILE/runtime" >/dev/null
WHEEL="$(ls "$WORK"/dist/hermes_trading_runtime-*.whl)"
say "built $(basename "$WHEEL")"

# 3. Install into a clean venv and run from outside any checkout.
say "install into a clean venv"
"$PY" -m venv "$WORK/venv"
VPY="$WORK/venv/bin/python"
"$VPY" -m pip install -q "$WHEEL"

OUTSIDE="$WORK/elsewhere"
mkdir -p "$OUTSIDE"
export HOME="$WORK/home"
mkdir -p "$HOME"
unset CLAUDE_TRADING_SKILLS_REPO HERMES_TRADING_STATE_DIR HERMES_TRADE_TICKET_DIR \
      HERMES_TRADING_PROFILE_ROOT HERMES_TRADING_CONFIG HERMES_HOME \
      ALPACA_API_KEY ALPACA_SECRET_KEY ALPACA_PAPER APCA_API_KEY_ID APCA_API_SECRET_KEY \
      APCA_API_BASE_URL ALPACA_BASE_URL PYTHONPATH || true

cd "$OUTSIDE"
"$VPY" -c 'import hermes_trading_runtime as m, sys; p = m.__file__; assert "site-packages" in p, p; print("import ok:", p)'
"$WORK/venv/bin/hermes-trading" version
"$WORK/venv/bin/hermes-trading" doctor --profile-root "$PROFILE"
"$WORK/venv/bin/hermes-trading" doctor --profile-root "$PROFILE" --json > "$WORK/doctor.json" \
  || fail "doctor exited non-zero"
"$VPY" - "$WORK/doctor.json" <<'PYEOF'
import json, sys
data = json.load(open(sys.argv[1]))
status = {c["name"]: c["status"] for c in data["checks"]}
for name in ("python", "install", "profile_lock", "state_dir", "capability:synthetic_example"):
    assert status[name] == "OK", (name, status[name])
assert data["exit_code"] == 0
print("doctor ok:", ", ".join(f"{k}={v}" for k, v in status.items()))
PYEOF
"$WORK/venv/bin/hermes-trading" example --save --json > "$WORK/example.json"
"$VPY" -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["label"].startswith("SYNTHETIC"); print("example ok:", d["saved_to"])' "$WORK/example.json"
# lab-check imports jsonschema: it must come with the plain install.
"$WORK/venv/bin/hermes-trading" review lab-check --file "$PROFILE/runtime/tests/fixtures/lab/handoff_en.json" --json \
  > "$WORK/lab.json" || fail "review lab-check exited non-zero on the bundled fixture"
"$VPY" -c 'import json,sys; d=json.load(open(sys.argv[1])); assert d["valid"] is True, d; print("lab-check ok")' "$WORK/lab.json"
say "doctor (no keys), synthetic example and lab-check passed outside the checkout"

# The key-free wheel has no [alpaca] extra: the alpaca commands must say so
# (exit 2) instead of crashing, and nothing is requested.
set +e
"$WORK/venv/bin/hermes-trading" alpaca capture > "$WORK/alpaca.out" 2>&1
code=$?
set -e
[ "$code" -eq 2 ] || { cat "$WORK/alpaca.out"; fail "alpaca capture without the extra exited $code, expected 2"; }
grep -q "\[alpaca\] extra" "$WORK/alpaca.out" || { cat "$WORK/alpaca.out"; fail "alpaca capture did not name the [alpaca] extra"; }
say "alpaca capture without the extra: refused with exit 2"

# 4. Upgrade / downgrade / uninstall: state and tickets survive byte-for-byte.
#    A second wheel with a higher version is built from a copy of runtime/.
#    This covers the pip side only; what `hermes profile update` does to the
#    profile directory is documented in docs/10-runtime-integration.md.
say "build a higher-version wheel for the upgrade/downgrade check"
CUR_VERSION="$("$VPY" -c 'import hermes_trading_runtime as m; print(m.__version__)')"
NEXT_VERSION="${CUR_VERSION}.post9999"
cp -R "$PROFILE/runtime" "$WORK/runtime-next"
"$WORK/build-venv/bin/python" - "$WORK/runtime-next" "$CUR_VERSION" "$NEXT_VERSION" <<'PYEOF'
import pathlib, sys
root, cur, nxt = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
for rel, old, new in (
    ("pyproject.toml", f'version = "{cur}"', f'version = "{nxt}"'),
    ("src/hermes_trading_runtime/__init__.py", f'__version__ = "{cur}"', f'__version__ = "{nxt}"'),
):
    path = root / rel
    text = path.read_text()
    assert text.count(old) == 1, (rel, old)
    path.write_text(text.replace(old, new))
PYEOF
"$WORK/build-venv/bin/python" -m build --wheel --outdir "$WORK/dist-next" "$WORK/runtime-next" >/dev/null
NEXT_WHEEL="$(ls "$WORK"/dist-next/hermes_trading_runtime-*.whl)"

STATE="$HOME/trading-research/state"
TICKETS="$HOME/trading-research/tickets"
mkdir -p "$TICKETS"
printf 'SQLite format 3\0runs' > "$STATE/runs/runs.db"
printf '{"jobs":["user-job"]}' > "$STATE/jobs/registry.json"
printf 'ticket_id: T-1\n' > "$TICKETS/T-1.ticket.yaml"

snapshot() {
  ( cd "$HOME" && find trading-research -type f -print0 | sort -z | xargs -0 shasum -a 256 )
}
snapshot > "$WORK/before.sha"
HT="$WORK/venv/bin/hermes-trading"

say "upgrade $CUR_VERSION -> $NEXT_VERSION"
"$VPY" -m pip install -q --no-deps "$NEXT_WHEEL"
"$HT" version | grep -qF "$NEXT_VERSION" || fail "upgrade did not take"
"$HT" state init >/dev/null
# The profile still pins $CUR_VERSION, so doctor must flag the mismatch.
if "$HT" doctor --profile-root "$PROFILE" --json > "$WORK/doctor-next.json"; then
  fail "doctor passed although the runtime differs from the profile lock"
fi
grep -q '"name": "profile_lock"' "$WORK/doctor-next.json" || fail "no profile_lock check"

say "downgrade $NEXT_VERSION -> $CUR_VERSION (rollback)"
"$VPY" -m pip install -q --no-deps --force-reinstall "$WHEEL"
"$HT" version | grep -qF "$CUR_VERSION " || fail "downgrade did not take"
"$HT" state init >/dev/null
"$HT" doctor --profile-root "$PROFILE" --json >/dev/null || fail "doctor failed after rollback"

say "uninstall and reinstall"
"$VPY" -m pip uninstall -q -y hermes-trading-runtime
"$VPY" -c 'import importlib.util,sys; sys.exit(importlib.util.find_spec("hermes_trading_runtime") is not None)' \
  || fail "package still importable after uninstall"
"$VPY" -m pip install -q --no-deps "$WHEEL"
"$HT" state init >/dev/null

snapshot > "$WORK/after.sha"
diff -u "$WORK/before.sha" "$WORK/after.sha" || fail "state or tickets changed across upgrade/downgrade/reinstall"
say "run DB, job registry, example output and tickets unchanged across upgrade, downgrade and reinstall"
echo "OK: runtime wheel check passed"
