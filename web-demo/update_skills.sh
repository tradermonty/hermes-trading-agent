#!/bin/bash
# Update the claude-trading-skills checkout the chat runs skills from, and the libraries those skills need.
# run.sh runs it at start when the copy is missing or a week old, and the web server once a week; safe by hand.
set -euo pipefail
RUN="${TRADING_DEMO_HOME:-$HOME/.trading-demo}"
# Its own copy, not a checkout you develop in: the update only fast-forwards it.
SKILLS="${SKILLS_REPO:-$RUN/claude-trading-skills}"
VENV="${SKILLS_VENV:-$RUN/skills-venv}"
echo "== $(date '+%F %T %Z') update"
[ -d "$SKILLS/.git" ] || git clone -q https://github.com/tradermonty/claude-trading-skills.git "$SKILLS"
before="$(git -C "$SKILLS" rev-parse --short HEAD)"
# Fast-forward only: a local change or a rewritten history stops the update instead of being overwritten.
git -C "$SKILLS" pull -q --ff-only
after="$(git -C "$SKILLS" rev-parse --short HEAD)"
echo "skills: $before -> $after ($(ls "$SKILLS/skills" | wc -l | tr -d ' ') skills)"
[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
# Every package any skill lists, names only: one skill's pin must not block the rest.
pkgs="$(find "$SKILLS/skills" -maxdepth 3 -name requirements.txt -exec sh -c 'for f; do cat "$f"; echo; done' _ {} + \
  | { grep -vE '^\s*(#|-|$)' || true; } | sed -E 's/[<>=~!;[ ].*//' | tr 'A-Z' 'a-z' | sort -u)"
"$VENV/bin/python" -m pip install -q --upgrade pip certifi pyyaml packaging jsonschema >/dev/null
if ! "$VENV/bin/python" -m pip install -q --upgrade $pkgs >/dev/null 2>&1; then
  for p in $pkgs; do "$VENV/bin/python" -m pip install -q --upgrade "$p" >/dev/null 2>&1 || echo "could not install: $p"; done
fi
date +%s > "$RUN/skills-updated"
echo "== done"
