# Web app: Monty Trading Research

**日本語版:** [13-web-app.ja.md](13-web-app.ja.md)

A phone-friendly web app that runs on your own Mac or Linux machine, next to Hermes. You talk to a research agent
in a chat; it checks the market, runs claude-trading-skills, draws charts and diagrams, and saves reports. What you
talk about becomes a daily diary and a weekly summary, and the agent uses them, and your earlier reports, in later
conversations.

It is a research assistant. It cannot place orders, and no broker key is ever given to the agent.

[![Watch the 1-minute demo](media/web-app-demo-poster.png)](media/web-app-demo.mp4)

## What it does

| Tab | What you see |
|---|---|
| Chat | Ask in plain words, in Japanese or English. The agent answers with numbers from its tools, with their dates, and can show charts and diagrams. Ask for a report and it is saved to the library. Ask to run a skill ("run the VCP screener") and it runs it; long runs continue in the background and the result is posted to the chat. |
| Today | The market environment (phase, follow-through days, distribution days, breadth), today's market, economic data and earnings dates, and news. |
| Review | A diary written from the chat each day after 6 pm New York time, and a weekly summary written on Saturday at 6 am New York time: what you thought about, the decisions and their reasons, doubts that came back, and questions for next week. Nothing to fill in. |
| Library | Reports, skill results, diagrams and charts made in the chat, with PDF and Markdown downloads. |

On desktop, press Enter to send or Shift+Enter for a new line. On touch-first devices, Return adds a new line. Tap the send arrow to send. Ctrl+Enter and Command+Enter also send.

The agent sees the latest weekly summary and an index of your recent reports at the start of each conversation, so
it can say "your 12/16 report said ..." and ask whether last week's questions were answered. Old numbers are quoted
with their date, not as today's.

## Requirements

- macOS or Linux, git, curl and openssl, and `python3` on your PATH at version 3.11 or later (`python3 --version`;
  the one that comes with macOS is often older).
- Hermes, as a source checkout with its virtualenv in `venv/` inside it. The default place is `~/.hermes/hermes-agent`,
  which the Hermes installer creates (see the [Quick Start](../README.md#quick-start-5-minutes)); set `HERMES_SRC` if
  yours is elsewhere. The app is used with Hermes 0.17.0. The app runs its own Hermes process with its own folder
  (`~/.trading-app/hermes`) and never changes `~/.hermes`. The only thing it reads there is `TAVILY_API_KEY` in
  `~/.hermes/.env`, when the key is not set in the environment.
- A key for the chat model. The app is set up for `glm-5.3` through OpenCode: set `OPENCODE_API_KEY`, or sign in to
  OpenCode once on the machine. To use another OpenAI-compatible provider, edit `model` and `custom_providers` in
  `app/hermes/config.yaml`.
- Optional keys:

| Key | Used for | Without it |
|---|---|---|
| `FMP_API_KEY` | Prices, company data, earnings; skills that need FMP | Fewer numbers; those skills report the missing key |
| `TAVILY_API_KEY` | News search, reading links you paste | No news search and no reading of links |
| `FINVIZ_API_KEY` | Skills that use FinViz Elite | Those skills run without it where they can |

Broker keys (Alpaca) are not used. Skills that need one report what is missing instead of reading an account.

## Start it

```bash
git clone https://github.com/tradermonty/hermes-trading-agent.git
cd hermes-trading-agent
export OPENCODE_API_KEY=...      # or sign in to OpenCode once
export FMP_API_KEY=...           # optional
export TAVILY_API_KEY=...        # optional
app/run.sh                  # http://127.0.0.1:8766
```

`run.sh` does everything else:

- creates a Python environment in `~/.trading-app/venv` and installs the app and the `hermes-trading` runtime from
  this checkout, on every start, so the app always runs the code you see;
- on the first start, downloads every skill of
  [claude-trading-skills](https://github.com/tradermonty/claude-trading-skills) into
  `~/.trading-app/claude-trading-skills` and the libraries they need into `~/.trading-app/skills-venv`. This takes
  a few minutes once. The copy is refreshed once a week;
- starts Hermes' API server on `127.0.0.1:8653` and the web app on `127.0.0.1:8766`. Ctrl-C stops both.

All data stays in `~/.trading-app`: the chat, diaries and summaries, reports, attachments and skill runs. Set
`TRADING_APP_HOME` to use another folder.

## Open it on your phone

The app only answers the machine it runs on, and with `--tailscale`, your own devices on
[Tailscale](https://tailscale.com/). It has no user accounts, so do not expose it to the internet.

```bash
app/run.sh --tailscale      # also on http://<this machine's Tailscale IP>:8766
```

Notifications on an iPhone need HTTPS and the app added to the home screen. Tailscale can give the app an HTTPS
address inside your tailnet:

```bash
tailscale serve --bg --https=8443 http://127.0.0.1:8766
export PUBLIC_ORIGIN=https://<machine>.<tailnet>.ts.net:8443
app/run.sh --tailscale
```

MagicDNS and HTTPS certificates must be on for your tailnet (Tailscale admin console > DNS). `tailscale serve status`
shows the address. Set `PUBLIC_ORIGIN` to exactly that address, or the app refuses requests that come through it.
Then open the address in Safari, Share > Add to Home Screen, open the app from the home screen and turn on
notifications with the button in the app. To add a passphrase as well, set `APP_PASS`.

## Keep it running (macOS)

Run `app/run.sh` once by hand first, so `~/.trading-app` and the first skills download are in place. Then put
the keys and settings in a start script, and let launchd start it at login and restart it if it stops.

`~/.trading-app/secrets.env` (mode 600), one `KEY=value` per line:

```bash
OPENCODE_API_KEY=...
FMP_API_KEY=...
TAVILY_API_KEY=...
```

`~/.trading-app/start.sh` (mode 700). Change the path to where you cloned this repository:

```bash
#!/bin/bash
set -euo pipefail
set -a; . "$HOME/.trading-app/secrets.env"; set +a
export PUBLIC_ORIGIN=https://<machine>.<tailnet>.ts.net:8443
exec "$HOME/hermes-trading-agent/app/run.sh" --tailscale
```

`~/Library/LaunchAgents/com.example.trading-app.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.example.trading-app</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>/Users/YOU/.trading-app/start.sh</string></array>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>LANG</key><string>en_US.UTF-8</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>/Users/YOU/.trading-app/server.log</string>
  <key>StandardErrorPath</key><string>/Users/YOU/.trading-app/server.log</string>
</dict></plist>
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.trading-app.plist
launchctl kickstart -k gui/$(id -u)/com.example.trading-app     # restart after an update
```

`PATH` must include the folder of `tailscale`; launchd does not read your shell profile. On Linux, a systemd user
service that runs the same start script does the same job (not tested yet).

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `TRADING_APP_HOME` | `~/.trading-app` | Where all data lives |
| `HERMES_SRC` | `~/.hermes/hermes-agent` | The Hermes checkout to run |
| `PORT`, `HERMES_PORT` | `8766`, `8653` | Ports of the web app and of its Hermes. A second copy needs both changed and its own `TRADING_APP_HOME` |
| `PUBLIC_ORIGIN` | none | The HTTPS address the phone uses, for notifications |
| `APP_PASS` | none | A passphrase in front of the app |
| `APP_SCHEDULER` | off | `1`: on weekdays the agent posts a pre-market note and an after-close note, when the market notes of the 9 am and 6 pm New York slots are first written (within those 3-hour slots) |
| `APP_VISION_MODEL` | `glm-5.3-flash` | The model, through OpenCode, that reads attached images |
| `CHAT` | `1` | `0`: start without the chat (no Hermes, no model calls) |
| `APP_CHECKS` | off | `1`: show Review > Checks (concentration and Lab results) on a built-in example week with fictional SYN- symbols, not your portfolio. Still being tried out |

## Skills in the chat

The agent finds the skill, reads its SKILL.md and runs its script. A skill can only run its own scripts, in a fresh
folder under `~/.trading-app/skill-runs`, with the FMP and FinViz keys only. Skills that start another AI agent are
left out. A run that takes longer than about 15 seconds continues in the background and its result is posted to the chat; runs stop after 30 minutes.
To update the skills now: `app/update_skills.sh`.

## Run ten Failed Rally backtests

1. In Chat, type **Backtest Failed Rally** or tap **Failed Rally**. Check the universe size, dates,
   price source and costs. Only the displayed settings apply. The app waits for **Run 10 backtests**
   before fetching data. A request to run the screener alone still returns a watchlist.
2. Keep chatting while the batch runs. Open its chat card or choose from the latest 50 batches.
   You can stop a batch. Completed variants remain available after an interruption.
3. In **Compare**, select up to four variants. Move over the charts to read equity and drawdown on
   the same date. Select a legend entry for its trades, drawdown dates and downloadable HTML report.
   Drag the divider on wide displays or switch between results and chat on a phone.
4. While the input shows a batch reference, chat questions include the selected variants' settings
   and measured summaries for the configured model. Tap **×** to detach them. Daily series, trade
   logs and inputs stay on the server in `market.db` and `rally-runs/` under `TRADING_APP_HOME`.

Both sources require the external `failed-rally-screener` skill and its Python environment
(`app/update_skills.sh`). FMP uses `FMP_API_KEY` and may incur charges. The ten variants share one
scan, which can make multiple requests per symbol. For offline tests, put a UTF-8 file at
`~/.trading-app/failed-rally-prices.csv` (or under your custom `TRADING_APP_HOME`). The batch does
not read chat attachments. Include `symbol,date,open,high,low,close`, ISO dates and consistently
split- and dividend-adjusted prices. Include SPY with at least 140 sessions before the start and
continuous coverage through the final session. Review exclusions in the report.

The hypothesis is that declines continue after a failed rebound. FR-01 through FR-05 use released
daily signals with the heat filter, FR-06 through FR-10 use weekly signals, each for 3, 5, 10, 15
and 20 sessions in order. Simulated shorts enter at the next open after release and exit at the open
after the holding period or the final close if truncated. Each variant starts with $100,000, sizes
each entry at 10% of prior closing equity, holds up to eight names and breaks ties alphabetically.
Default costs are 5 bp per side and 3% annual borrow on entry value, using actual days divided by 365.
Daily equity includes unrealized P&L. Reconsider the hypothesis if average net trade return is nonpositive.

The skill's fixed example universe and exclusions based on data through the cutoff can bias results.
Borrow availability and margin calls are omitted. Review on held-out data before drawing conclusions.
This feature has no order path.

## Update

```bash
git pull
app/run.sh            # or: launchctl kickstart -k gui/$(id -u)/com.example.trading-app
```

Your data in `~/.trading-app` is kept.

## When something is wrong

- The web app's log is the terminal, or `~/.trading-app/server.log` with launchd. Hermes' log is
  `~/.trading-app/hermes.log`.
- If the skills download fails, `run.sh` says so and starts anyway, without skills or with the previous copy. Run
  `app/update_skills.sh` to try again.

## Limits

- One person per installation. There are no user accounts, and everyone who can open the page shares one chat and
  one history. A hosted version for several people would need accounts and per-user data first.
- The agent can be wrong. Numbers come from tools with their dates; check what matters before you act on it.
- Model, FMP and Tavily calls are billed to your keys.
