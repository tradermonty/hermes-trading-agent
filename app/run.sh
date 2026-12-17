#!/bin/bash
# Start the web app: Hermes' chat API only (8653) and the web front (8766).
# Ctrl-C stops both.
#   app/run.sh               this machine only (http://127.0.0.1:8766)
#   app/run.sh --tailscale   also on this machine's Tailscale address (Tailscale devices only)
#   CHAT=0 app/run.sh        without the chat (no Hermes, no model calls)
set -euo pipefail
cd "$(dirname "$0")"
APP="$PWD"
REPO="$(cd .. && pwd)"
RUN="${TRADING_APP_HOME:-$HOME/.trading-app}"  # runtime files live outside the repo
# Installs from before the rename keep their folder: a Python environment cannot be moved.
if [ -z "${TRADING_APP_HOME:-}" ] && [ ! -e "$RUN" ] && [ -d "$HOME/.trading-demo" ]; then RUN="$HOME/.trading-demo"; fi
PY="$RUN/venv/bin/python"
HERMES_SRC="${HERMES_SRC:-$HOME/.hermes/hermes-agent}"
umask 077
mkdir -p "$RUN"
if [ ! -x "$PY" ]; then
  python3 -m venv "$RUN/venv"
  "$PY" -m pip install -q --upgrade pip
fi
# Always reinstall the runtime from this checkout, so the app runs the code you see.
"$PY" -m pip install -q "aiohttp>=3.10" "mcp>=1.10,<2" certifi "pywebpush>=2,<3" "pypdf>=5,<7" "pillow>=11" "reportlab>=4,<5" "$REPO/runtime"
export HERMES_TRADING_BIN="$RUN/venv/bin/hermes-trading" TRADING_APP_HOME="$RUN"
# claude-trading-skills: download all skills and their libraries on first start, and refresh a week-old copy.
stamp="$(cat "$RUN/skills-updated" 2>/dev/null || true)"
case "$stamp" in ''|*[!0-9]*) stamp=0 ;; esac
if [ ! -d "$RUN/claude-trading-skills/skills" ] || [ $(( $(date +%s) - stamp )) -gt 604800 ]; then
  echo "claude-trading-skills を準備しています（初回は数分かかります）"
  bash "$APP/update_skills.sh" || echo "スキルの更新に失敗しました。前の版のまま起動します。"
fi
[ -s "$RUN/key" ] || openssl rand -hex 24 > "$RUN/key"
APP_KEY="$(cat "$RUN/key")"
API_SERVER_KEY="$APP_KEY"
HERMES_PORT="${HERMES_PORT:-8653}"  # set both ports to run a second copy beside the first
export APP_KEY API_SERVER_KEY CHAT="${CHAT:-1}" HERMES_URL="http://127.0.0.1:$HERMES_PORT"

if [ "$CHAT" = "1" ]; then
  mkdir -p "$RUN/hermes"
  sed -e "s#__PY__#$PY#" -e "s#__APP__#$APP#" -e "s#__RUN__#$RUN#" hermes/config.yaml > "$RUN/hermes/config.yaml"
  cp "$REPO/SOUL.md" "$RUN/hermes/SOUL.md"
  # The model key comes from the environment or OpenCode's own sign-in; it is never written to disk here.
  if [ -z "${OPENCODE_API_KEY:-}" ]; then
    OPENCODE_API_KEY="$(python3 -c 'import json, pathlib; print(json.loads((pathlib.Path.home() / ".local/share/opencode/auth.json").read_text())["opencode"]["key"])' 2>/dev/null || true)"
  fi
  [ -n "$OPENCODE_API_KEY" ] || { echo "OPENCODE_API_KEY が見つかりません。CHAT=0 で会話なしに起動できます。"; exit 1; }
  # Optional: news search and the economic calendar. Read from the environment or the user's own Hermes settings.
  if [ -z "${TAVILY_API_KEY:-}" ] && [ -f "$HOME/.hermes/.env" ]; then
    TAVILY_API_KEY="$(sed -nE 's/^(export )?TAVILY_API_KEY=["'"'"']?([^"'"'"' #]+).*/\2/p' "$HOME/.hermes/.env" | tail -1)"
  fi
  export TAVILY_API_KEY="${TAVILY_API_KEY:-}"
  # Optional: Financial Modeling Prep, from the environment only.
  export FMP_API_KEY="${FMP_API_KEY:-}" FINVIZ_API_KEY="${FINVIZ_API_KEY:-}"
  env -i HOME="$HOME" PATH="$PATH" LANG="${LANG:-en_US.UTF-8}" HERMES_HOME="$RUN/hermes" \
    OPENCODE_API_KEY="$OPENCODE_API_KEY" TAVILY_API_KEY="$TAVILY_API_KEY" FMP_API_KEY="$FMP_API_KEY" FINVIZ_API_KEY="$FINVIZ_API_KEY" API_SERVER_ENABLED=true API_SERVER_HOST=127.0.0.1 \
    API_SERVER_PORT="$HERMES_PORT" API_SERVER_KEY="$API_SERVER_KEY" \
    PYTHONPATH="$HERMES_SRC" "$HERMES_SRC/venv/bin/python" hermes_api.py > "$RUN/hermes.log" 2>&1 &
  HPID=$!
  trap 'kill $HPID 2>/dev/null || true' EXIT
  ok=
  for _ in $(seq 60); do
    kill -0 $HPID 2>/dev/null || { tail -20 "$RUN/hermes.log"; exit 1; }
    curl -fs "http://127.0.0.1:$HERMES_PORT/health" >/dev/null && { ok=1; break; }
    sleep 1
  done
  [ -n "$ok" ] || { echo "Hermes が起動しません"; tail -20 "$RUN/hermes.log"; exit 1; }
fi

HOSTS=127.0.0.1
if [ "${1:-}" = "--tailscale" ]; then
  TS="$(tailscale ip -4 2>/dev/null | head -1)"
  [ -n "$TS" ] || { echo "Tailscale のアドレスが取れません。Tailscale が動いているか確認してください。"; exit 1; }
  HOSTS="127.0.0.1,$TS"
fi
# No passphrase by default: the server only answers this machine and Tailscale devices.
# Set APP_PASS to add one.
export APP_PASS="${APP_PASS:-}" HOSTS PORT="${PORT:-8766}"
[ -n "$APP_PASS" ] && echo "合言葉を設定しました（表示はしません）"
"$PY" server.py
