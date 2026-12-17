# Monty Trading Research (web app)

A phone-friendly web app: chat with a Hermes research agent, a market desk, a decision journal and a daily journal.
Research only: nothing here can place an order, and no broker key is ever given to the agent.

## Setup

Needs macOS or Linux with Python 3.11+, git, and Hermes installed (`~/.hermes/hermes-agent`, or set `HERMES_SRC`).

```bash
git clone https://github.com/tradermonty/hermes-trading-agent.git
cd hermes-trading-agent
export OPENCODE_API_KEY=...      # chat model; or sign in to OpenCode once
export FMP_API_KEY=...           # optional: prices, earnings, and the skills that need FMP
export TAVILY_API_KEY=...        # optional: news search and reading pasted links
web-demo/run.sh                  # http://127.0.0.1:8766
web-demo/run.sh --tailscale      # also on this machine's Tailscale address
```

The first start downloads every skill of
[claude-trading-skills](https://github.com/tradermonty/claude-trading-skills) into `~/.trading-demo/claude-trading-skills`
and installs the libraries they need into `~/.trading-demo/skills-venv`. This takes a few minutes once.

## Skills in the chat

Ask in plain words ("run the VCP screener on the S&P 500", 「配当株をスクリーニングして」). The agent finds the skill,
reads its SKILL.md and runs its script. A run that takes longer than about 100 seconds carries on in the background,
and the result is posted to the chat a few minutes later. Runs stop after 30 minutes.

Limits: a skill can only run its own scripts, in a fresh folder under `~/.trading-demo/skill-runs`, with the FMP and
FinViz keys only. Skills that start another AI agent are left out. Skills that need a broker key (Alpaca) run
without it, so they report what is missing instead of reading an account.

## Weekly skill updates

claude-trading-skills changes often. The app fast-forwards its copy and refreshes the libraries once a week while it
runs, and `run.sh` does the same at start when the copy is more than a week old. The log is in the server output
(`skills update`). To update now: `web-demo/update_skills.sh`.

## Features still being tried out

Review > Checks (the concentration check and the Lab results check) is hidden unless the server starts with
`DEMO_CHECKS=1`. It is not ready for general use yet.
