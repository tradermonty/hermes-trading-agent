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
      HERMES_TRADING_PROFILE_ROOT ALPACA_API_KEY ALPACA_SECRET_KEY PYTHONPATH || true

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
say "doctor (no keys) and synthetic example passed outside the checkout"

# 4. Upgrade / rollback: state and profile user files survive reinstall + uninstall.
say "reinstall / uninstall / reinstall"
STATE="$HOME/trading-research/state"
TICKETS="$HOME/trading-research/tickets"
mkdir -p "$TICKETS"
printf 'SQLite format 3\0runs' > "$STATE/runs/runs.db"
printf '{"jobs":["user-job"]}' > "$STATE/jobs/registry.json"
printf 'ticket_id: T-1\n' > "$TICKETS/T-1.ticket.yaml"
printf 'ALPACA_API_KEY=user\n' > "$PROFILE/.env"
printf '{"user":"auth"}' > "$PROFILE/auth.json"
mkdir -p "$PROFILE/memories" && printf 'memory\n' > "$PROFILE/memories/MEMORY.md"

snapshot() {
  ( cd "$HOME" && find trading-research -type f -print0 | sort -z | xargs -0 shasum -a 256 )
  ( cd "$PROFILE" && shasum -a 256 .env auth.json memories/MEMORY.md )
}
snapshot > "$WORK/before.sha"

"$VPY" -m pip install -q --force-reinstall --no-deps "$WHEEL"
"$WORK/venv/bin/hermes-trading" state init >/dev/null
"$VPY" -m pip uninstall -q -y hermes-trading-runtime
"$VPY" -c 'import importlib.util,sys; sys.exit(importlib.util.find_spec("hermes_trading_runtime") is not None)' \
  || fail "package still importable after uninstall"
"$VPY" -m pip install -q --no-deps "$WHEEL"
"$WORK/venv/bin/hermes-trading" state init >/dev/null

snapshot > "$WORK/after.sha"
diff -u "$WORK/before.sha" "$WORK/after.sha" || fail "state or profile user files changed across reinstall"
say "state, tickets, .env, auth.json and memories unchanged across reinstall/uninstall"
echo "OK: runtime wheel check passed"
