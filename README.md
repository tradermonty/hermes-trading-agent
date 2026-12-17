# TradeMonty Trading Agent for Hermes

A personal trading agent powered by Claude Trading Skills.

*Empower the traders, solo traders growing together.*

`tradermonty/claude-trading-skills` holds the shared trading knowledge, decision rules and learning loops. This repository is the agent that runs them every day on Hermes: scheduled briefs, research presets, records and reviews for a human US-equity trader.

**Landing page:** https://tradermonty.github.io/hermes-trading-agent/

**日本語版:** [README.ja.md](README.ja.md)

> This repository was renamed from `hermes-trading-research-agent-work-package` on 2026-12-06. GitHub redirects the old repository URL, but the old landing-page URL no longer works. Existing clones keep working; to update the remote, run `git remote set-url origin https://github.com/tradermonty/hermes-trading-agent.git`. The Hermes profile name `trading-research-assistant` is unchanged.

## Two ways to use it

| | What you get | Start here |
|---|---|---|
| **Web app** | Monty Trading Research: a phone-friendly app with a research chat, today's market, a library of reports and skill results, and weekly summaries written from your chat. Runs on your own Mac or Linux next to Hermes. | [docs/13-web-app.md](docs/13-web-app.md) |
| **Hermes profile** | The `trading-research-assistant` profile: slash-command bundles and scheduled briefs in Hermes' own chat, plus the `hermes-trading` runtime for records, reviews and read-only account observation. | [Quick Start](#quick-start-5-minutes) below |

[![Watch the 1-minute demo of the web app](docs/media/web-app-demo-poster.png)](docs/media/web-app-demo.mp4)

The web app is for one person on their own machine: it has no user accounts, so keep it on your machine and your
Tailscale devices. Neither the app nor the profile places orders.

## What it does today, and where it is going

The name covers the whole path the project is growing toward. What you can use is decided by the current stage, not by the name.

| Stage | Role | Status |
|---|---|---|
| 1. Research and review | Market research, candidate screening, planning, trade records and reviews | **Current release** |
| 2. Monitoring and order drafts | Watch pre-planned conditions, flag entry / pass / exit review points, and draft order details for the human to review and place | Planned |
| 3. Optional execution | Paper orders within explicitly configured permissions and limits, run by a separate, controlled execution component, not by this research profile; live only for verified scope, as a separate explicit step | Planned |

**The current release does not place orders.** It is a research, journaling, and risk-review assistant. The human reviewer makes all entry and exit decisions. There is no order placement, no signal service, and no hidden scheduled jobs. Brokerage access stays paper/read-only. Later stages will be added step by step, each behind its own settings and its own review of `SOUL.md` and the safety tests, and this section will say when one ships.

- Target Hermes alias: `trading-research-assistant`
- Hermes version verified: **v0.14.0** (2026.5.16); the cron sync (`cron-setup/`) is verified on **v0.17.0** and refuses to write on other versions unless told to
- Default schedule and display timezone: `America/Los_Angeles`; market sessions in `America/New_York` (see [Timezone semantics](#timezone-semantics-important))

### One path from a key-free install to account observation

Follow these in order; each step works without the next one. First install the runtime ([Runtime package](#runtime-package-optional-python-311)). The full walkthrough, minimal settings, migration from 0.1.x and rollback are in [docs/11-getting-started.md](docs/11-getting-started.md).

1. **Synthetic example**: `hermes-trading example`. No keys, no broker, no market data. Then `hermes-trading example week` walks one synthetic week through the real commands (morning session, journaling a pass, a concentration flag, a quiet long-term portfolio, the weekly review in trade, investment and both modes, and a question for next week) in a temporary directory; see [docs/11](docs/11-getting-started.md#first-week-walkthrough-example-week).
2. **doctor**: `hermes-trading doctor --profile-root <profile>`. Reads local files only and shows what is available.
3. **Alpaca observation** (optional): read-only captures with `hermes-trading alpaca capture`, keys kept by a separate broker user.
4. **Records and reviews**: `hermes-trading review` commands work without keys. With CTS and captures, tickets, fills and the memory lifecycle are tied together.
5. **VCP shadow monitoring** (optional): off until the pinned claude-trading-skills ships `vcp-intraday-entry`. It never places orders.

doctor reports each capability in one of these states. Only a capability that is not available is stopped; the rest keep working.

| State | doctor shows | Meaning |
|---|---|---|
| Available | `OK` | Works with what is installed and configured |
| Not configured | `NOT_CONFIGURED` | Optional and not set up yet |
| Upstream pending | `UPSTREAM_PENDING` | The pinned claude-trading-skills revision does not ship the skill it needs |
| Connection not verified | `OK` on `capability:alpaca_observe` | Settings and the credential boundary are valid, but doctor never contacts Alpaca; the first `alpaca capture` with status `complete` verifies the connection |

`WARN` means it works but something differs from the tested setup or needs a look. `ERROR` needs fixing. `CONNECTION_FAILED` is reserved for connection checks, which this release does not run. What has been verified, and with which kind of evidence (offline fixture, clean install, real GET, model run, delivery, Paper order), is recorded in [docs/verification/](docs/verification/).

---

## Quick Start (5 minutes)

### Easiest path: ask Hermes to install it

If you already trust Hermes to run terminal commands for setup, install Hermes first and then let the agent do the repository work:

```bash
curl -fsSL https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.sh | bash
hermes setup
hermes
```

Paste this into the Hermes chat:

```text
Please install the TradeMonty Trading Agent for Hermes profile from
https://github.com/tradermonty/hermes-trading-agent
using the upstream skills repo
https://github.com/tradermonty/claude-trading-skills

Use the alias trading-research-assistant, keep brokerage access paper/read-only,
and show me how to run /pre-market-routine when installation is complete.
```

### Manual path

```bash
# 1. Clone this repo and the upstream skills repo.
git clone https://github.com/tradermonty/hermes-trading-agent.git
git clone https://github.com/tradermonty/claude-trading-skills.git
cd hermes-trading-agent

# 2. Tell this profile where the upstream skills live.
export CLAUDE_TRADING_SKILLS_REPO="$(realpath ../claude-trading-skills)"

# 3. Validate skeleton (Phase 1 of the implementation plan).
make validate          # python3 scripts/validate_package.py
make test              # 87 tests pass

# 4. Validate that every referenced skill exists upstream.
python3 scripts/validate_upstream_index.py \
  --source "$CLAUDE_TRADING_SKILLS_REPO" --profile-root .

# 5. Install the profile (or install from GitHub directly).
hermes profile install "$(pwd)" --name trading-research-assistant --alias -y
# Or:
#   hermes profile install github.com/tradermonty/hermes-trading-agent \
#     --name trading-research-assistant --alias -y

# Configure model + provider. Pick whichever your Hermes setup supports:
trading-research-assistant config set model    claude-opus-4-7
trading-research-assistant config set provider anthropic
# Examples for other providers:
#   trading-research-assistant config set provider     openai-codex
#   trading-research-assistant config set model        gpt-5.5
#   trading-research-assistant config set model.base_url https://chatgpt.com/backend-api/codex
# (Dotted keys like `model.default` / `model.provider` also work.)

# 6. Configure API keys (copy and edit).
cp ~/.hermes/profiles/trading-research-assistant/.env.EXAMPLE \
   ~/.hermes/profiles/trading-research-assistant/.env
# (open the .env in your editor and fill in keys)

# 6b. Install runtime Python deps that some skills / scripts import directly.
#     - `trader-memory-core` (upstream) imports `jsonschema`.
#     - `cron-setup/create_cron_jobs.py` imports `pyyaml` to read schedule presets.
python3 -m pip install jsonschema pyyaml
# (or: uv pip install jsonschema pyyaml)

# 7. Use it.
trading-research-assistant chat
# Then in the chat session:
#   /pre-market-routine
#   /after-close-review
#   /trade-journal
```

---

Morning and evening briefs show each input’s source/skill revision, observation date, expected date and missing/stale/empty status. No local API key does not imply fresh upstream data. See [input provenance and Finviz transition verification](docs/04-skill-integration-strategy.md#morningevening-input-provenance-issue-1).

## Prerequisites

| Requirement | Notes |
|---|---|
| Hermes Agent CLI v0.12.0+ (verified on v0.14.0); v0.17.0 for the cron sync in `cron-setup/` | https://hermes-agent.nousresearch.com/ |
| Python 3.11+ | For validators and tests. |
| `tradermonty/claude-trading-skills` repo, cloned locally | External-linked mode references it via `CLAUDE_TRADING_SKILLS_REPO`. |

### API keys

Every key is **optional** at install time (`distribution.yaml` marks them `required: false`). If a key is missing, the relevant skill enters **degraded mode** and the output marks the affected section.

- **Recommended** — without these, several skill outputs are degraded:
  - `FMP_API_KEY` — Financial Modeling Prep. Powers earnings / economics / fundamentals / OHLCV-backed skills.
  - `FINVIZ_API_KEY` — FINVIZ Elite. Powers screener skills.
- **One of these** is needed for the chat / cron LLM calls themselves:
  - `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `OPENROUTER_API_KEY` (matched with `provider` setting above).
- **Optional**:
  - Alpaca — paper / read-only by default. Alpaca keys do **not** go in the profile `.env`: every Alpaca key can place orders, so they live in the broker adapter's credentials file, owned by a separate OS user. The mode is `broker.environment` / `broker.access` in `HERMES_TRADING_CONFIG` (replaces `ALPACA_PAPER`). See [docs/10-runtime-integration.md](docs/10-runtime-integration.md#broker-settings-and-the-credential-boundary-hermes-02b) for setup and migration.
  - Read-only Alpaca captures (runtime `[alpaca]` extra): `hermes-trading alpaca capture`, run as the broker adapter's user, saves account, positions, orders, activities, calendar and clock with a capture manifest; the adapter can only send allowlisted GETs. Not yet checked against a real Paper account. See [docs/10-runtime-integration.md](docs/10-runtime-integration.md#alpaca-account-observation-hermes-04a).

---

## Slash command bundles

| Slash command | Default cron | Purpose |
|---|---|---|
| `/pre-market-routine` | Weekdays 06:00 PT | Macro calendar, market regime, earnings movers, breadth, watchlist candidates, risk gate. |
| `/after-close-review` | Weekdays 13:15 PT | What changed, sector rotation, open-trade review, journal prompts, tomorrow prep. |
| `/market-regime-daily` | Manual / on-demand | 15-minute regime check: breadth, uptrend participation, exposure ceiling. |
| `/swing-opportunity-daily` | Manual when risk gate allows | Disciplined swing candidates: thesis, invalidation, position-sizing assumptions. |
| `/earnings-movers-triage` | Event-driven | Classifies gap-up / gap-down earnings names and PEAD candidates. |
| `/portfolio-risk-check` | Manual | Exposure, concentration, portfolio heat, open-thesis validity. Position weights against your cap come from `hermes-trading portfolio check` on a saved snapshot. |
| `/trade-journal` | Manual | Structures trade notes into journal entries with thesis / invalidation / risk record. |
| `/trade-ticket` | Manual | Captures a candidate as a JSON-Schema-validated trade ticket with an explicit human approval gate (`DRAFT` / `REVIEW_READY` / `APPROVED` / `REJECTED` / `EXPIRED`). Ticket output only — **never executes orders**. Persistence is operator-confirmed (`HERMES_TRADE_TICKET_DIR`, suggested save basename `<ticket_id>.ticket.yaml`); optional `journal_bridge` block hands off APPROVED tickets to `trader-memory-core`. See `schemas/trade-ticket.schema.json` and `docs/04-skill-integration-strategy.md` "Trade ticket primitive" / "Ticket persistence and journal bridge". |
| `/weekly-trade-review` | Manual | Weekly decisions (including passes), fills and closed-trade outcomes kept apart; win rate and mean R only from closed trades with a recorded R. Reads `hermes-trading review weekly --mode trade`. |
| `/weekly-portfolio-review` | Saturday 09:00 PT | Long-term holdings, dividends, allocation drift, forced-review triggers. With a local portfolio file it reads `hermes-trading review weekly --mode investment` (or `--mode both` for one report with trading and long-term sections); a quiet week can end with no action. |
| `/portfolio-holdings-review` | Manual | Offline allocation review of a local holdings CSV or a saved Alpaca positions JSON; no credentials. You supply the source timestamp. |
| `/monthly-performance-review` | First of month 09:00 PT | Process review, signal postmortem, next-month operating rules. |

Each bundle's instruction enforces that the output include **data freshness**, **source provenance**, **thesis**, **invalidation**, **risk considerations**, and a **human decision gate**. See `tests/test_required_sections.py`.

---

## Enabling scheduled jobs

> **Required step.** `hermes profile install` / `hermes profile update`
> does not create the four cron jobs. `bash cron-setup/create_cron_jobs.sh`
> below is what registers them. If you skip it, the profile is
> installed but no scheduled jobs will fire. See
> `docs/03-hermes-compatibility-notes.md → Profile install does not
> register cron presets` for the v0.1.6 observation.

```bash
export HERMES_PROFILE_CMD=trading-research-assistant
export HERMES_CRON_DELIVER=local   # for new jobs: or telegram / discord / slack / origin
bash cron-setup/create_cron_jobs.sh --dry-run   # plan only
bash cron-setup/create_cron_jobs.sh
trading-research-assistant cron list --all
```

`data/schedule-presets.yaml` is the **single source of truth** for the four cron jobs (version + schedule + name + skills + prompt file + market session kind, plus the schedule and display timezones). The shell script is a thin wrapper around `cron-setup/create_cron_jobs.py`, which reads the YAML and the jobs already registered, and runs only the needed `cron create` / `cron edit` calls (HERMES-03a diff sync). Re-running it is safe: nothing is duplicated, your own jobs are not touched, and paused jobs and delivery targets are kept. Jobs registered by older versions are taken over only with `--adopt-legacy` and only when they can be identified uniquely; see `cron-setup/README.md`. It also **emits a WARNING on stderr** when the zone Hermes will evaluate the schedules in (`HERMES_TIMEZONE`, else the profile `timezone`, else the host zone) differs from `schedule_timezone` (IANA-name comparison, not just UTC offset — so e.g. `America/Phoenix` is flagged against `America/Los_Angeles` even when offsets coincide). `--dry-run` shows the plan and the commands without executing them.

Scheduled prompts also contain a `{{TIMEZONE}}` template token; the runtime expands it at cron-create time using **`HERMES_TRADING_TIMEZONE` from the shell env, then the profile `.env`, then the preset YAML `display_timezone`, then literal `America/Los_Angeles`**. This is a label-only override — it does not move the cron schedule. See `cron-setup/README.md` for the full priority stack.

Cron jobs register as `active` but **do not fire automatically until the Hermes gateway is running**. After `cron list` shows the four jobs, choose:

```bash
# Managed background service (recommended for prod use):
trading-research-assistant gateway install
trading-research-assistant gateway start

# Manual-only mode (no auto-fire, run each job by hand):
for jid in $(trading-research-assistant cron list | awk '/^  [a-f0-9]{12}/ {print $1}'); do
  trading-research-assistant cron pause "$jid"
done
```

To verify a job end-to-end without waiting for the schedule:

```bash
# `chat -q '/pre-market-routine'` only returns a session_id in v0.14.0,
# so use cron run + cron tick for dogfood instead:
trading-research-assistant cron run <pre_market_job_id> --accept-hooks
trading-research-assistant cron tick --accept-hooks
ls ~/.hermes/profiles/trading-research-assistant/cron/output/<pre_market_job_id>/
```

### Timezone semantics (IMPORTANT)

Three zones are kept apart (HERMES-03b):

- **Schedule**: the cron expressions in `data/schedule-presets.yaml` are written in `schedule_timezone` (`America/Los_Angeles`). Hermes v0.17.0 has no per-job `--tz` flag. The gateway, which fires the jobs, evaluates them in the top-level `timezone` of the profile `config.yaml`, else `HERMES_TIMEZONE`, else the host OS local timezone; `cron create` / `cron edit` store the next run using `HERMES_TIMEZONE` first. This profile ships `timezone: America/Los_Angeles`, so the presets fire at Los Angeles times on any host. The same setting is Hermes' clock for everything else too: the date the agent is told in chats and the cron output file names follow it. A profile installed before this change keeps its old `config.yaml` on update; run `trading-research-assistant config set timezone America/Los_Angeles` once and restart the gateway (Hermes reads the zone once per process).
- **Display**: report labels use `display_timezone` (default `America/Los_Angeles`). `HERMES_TRADING_TIMEZONE` overrides the label only; it does **not** affect when cron fires.
- **Market**: the runtime command `hermes-trading market session` decides sessions, holidays and half days in `America/New_York` from a market calendar. Without a calendar its result is degraded; it never takes a weekday as an open market. The scheduled prompts do not call it yet (the briefs still judge the session themselves); wiring them up, and a calendar provider that reads the Alpaca captures, come later.

`cron-setup/create_cron_jobs.sh` and `hermes-trading doctor --profile-root` warn when the zone the gateway fires in, or the zone `cron create` stores the next run in, differs from `schedule_timezone`. They read the settings, not the running gateway: after a change, restart it. See `cron-setup/README.md` and `docs/03-hermes-compatibility-notes.md`.

---

## Inspecting upstream skill updates

The skills come from your local `claude-trading-skills` checkout
(`$CLAUDE_TRADING_SKILLS_REPO`). When upstream ships new releases you update
that checkout with a plain `git pull` — but that same clone is also where
Hermes edits skills when you ask it to fix one during a session, so pulling
blindly can clobber local edits. Before you pull, inspect what is incoming
and whether you have local edits at risk:

```bash
make upstream-status
```

It fetches remote metadata only and prints the current branch, the resolved
upstream ref, your dirty files, incoming commits, the incoming `skills/` and
`workflows/` file changes, and a local-edit risk label (`NONE` / `LOW` /
`MEDIUM` / `HIGH`). It is **working-tree safe**: it never pulls, merges,
rebases, stashes, or touches a skill file — it only tells you what a pull
*would* bring and whether it is safe to run. A `HIGH` label means you have
local edits under `skills/` or `workflows/` (possibly Hermes-made fixes) that
a pull could overwrite; review them first. This complements the post-pull CI
drift guard (`make test`); see `docs/04-skill-integration-strategy.md` for the
relationship and for vendored mode, the longer-term ownership answer.

---

## Runtime package (optional, Python 3.11+)

`runtime/` is a separate Python package, `hermes-trading-runtime`, shipped
with the profile. It runs outside the source checkout and keeps its state in
`HERMES_TRADING_STATE_DIR` (default `${HOME}/trading-research/state`), outside
the Hermes profile. Nothing in it places orders.

```bash
PROFILE=~/.hermes/profiles/trading-research-assistant
python3.11 -m venv ~/trading-research/venv
~/trading-research/venv/bin/pip install "$PROFILE/runtime"
~/trading-research/venv/bin/hermes-trading doctor --profile-root "$PROFILE"   # no API keys needed
~/trading-research/venv/bin/hermes-trading example                            # synthetic example
```

To start reviewing your own decisions on day one, without API keys: `hermes-trading review quick` asks for one enter, wait or pass decision field by field and saves it after you confirm. `review template`, `review record`, `review run` and `review summary` save one decision record, review it, propose the next small experiment as a rule candidate, and recompute the denominators (candidates, assessable, passed, data issues and more). A rule candidate changes state (`proposed`, `trial`, `adopted`, `rejected`) only when you run `review rules set --decided-by <you>`. See [docs/10-runtime-integration.md](docs/10-runtime-integration.md#manual-review-without-api-keys-hermes-06a).

Once Alpaca captures are in the store, `review link` ties a decision record to its broker order, fill or ticket, and `review broker-summary` shows each decision next to its fills: every fill counted once, passes and expired records kept in the denominators, and broker trades with no record listed separately. `review handoffs` writes input files for the CTS coach, decision replay and rule experiment without running them, and `review share-export` writes de-identified cases to a local file for you to check before sharing. See [docs/10-runtime-integration.md](docs/10-runtime-integration.md#decision-records-with-broker-fills-hermes-06b).

Reinstall the runtime after every `hermes profile update`. When the
profile pins a different runtime version, `doctor --profile-root` reports
`ERROR` on `profile_lock` until you do. Since HERMES-03a, `profile update`
keeps Hermes' registered jobs (`cron/jobs.json`) and run output
(`cron/output/`). Rolling back to an older release still deletes them, so
back them up first; see [docs/10-runtime-integration.md](docs/10-runtime-integration.md).

## Versioning and reproducible installs

Hermes Profile Distribution install (`hermes profile install github.com/<owner>/<repo>`) currently tracks the repository's **default branch**, not a specific tag. GitHub Releases exist for changelog and reference (latest: see https://github.com/tradermonty/hermes-trading-agent/releases), but `github.com/...#<tag>` ref pinning is not (yet) supported by Hermes' installer.

For a reproducible install of a specific release — pinned, no surprise updates — clone locally, check out the tag, and install from the directory:

```bash
git clone https://github.com/tradermonty/hermes-trading-agent.git
cd hermes-trading-agent
git checkout v0.1.6   # or any tag from `git tag -l`
hermes profile install "$(pwd)" --name trading-research-assistant --alias -y
```

When Hermes adds Git-ref pinning to its installer, this section will be replaced with the direct GitHub-ref-pinned form.

## MCP servers

`mcp.json` ships **empty by default** and should stay empty unless a future Hermes release documents it as an active MCP config source. In Hermes v0.14.0, the verified MCP CLI path is `hermes mcp add ...`, which writes profile `config.yaml` under `mcp_servers:`. The example file `mcp.example.json` remains a placeholder/reference file only; package names, command invocations, and permissions all need to be checked against the actual MCP server you intend to run before enabling.

Recommended: leave `mcp.json` empty, add real servers with `hermes mcp add ...` or explicit `config.yaml:mcp_servers`, then use `hermes tools enable/disable --platform cron ...` if you want to narrow cron-visible tool surfaces.

## Repository layout

```text
.
├── AGENTS.md                  Coding-agent work order
├── distribution.yaml          Hermes Profile Distribution manifest
├── SOUL.md                    Persistent personality / operating policy
├── config.yaml                Profile config (external skills path, timezone label)
├── mcp.json                   Safe empty MCP config
├── mcp.example.json           MCP server examples to adapt
├── .env.EXAMPLE               Required / optional keys and toggles
├── skill-bundles/             Hermes bundle YAMLs (11 slash commands)
├── skills/                    Profile-local adapter/orchestrator skills
├── cron-setup/                Cron sync script and notes (Hermes owns `cron/` in a profile)
├── prompts/                   Self-contained prompts used by scheduled routines
├── data/                      Skill / workflow mappings and guardrails
├── docs/                      Architecture, implementation, testing, release notes
├── scripts/                   Validators and upstream-sync helpers
├── runtime/                   hermes-trading-runtime package (doctor, state, CLI)
├── schemas/                   JSON schemas for outputs and configs
└── tests/                     pytest suite (structure, output safety, required concepts)
```

---

## Non-goals

- No automatic brokerage order placement in the current release.
- No promise of profitability.
- No signal-service UX.
- No broker credentials on the research side. Alpaca keys, when used, stay with the broker adapter under a separate OS user; the research agent cannot read them.
- No hidden cron jobs. Every schedule is declared in `data/schedule-presets.yaml` and only created when you explicitly run `cron-setup/create_cron_jobs.sh` (a thin wrapper around `cron-setup/create_cron_jobs.py`).

---

## Most important acceptance criterion

A new user should be able to install the profile, configure `.env`, and run:

```text
/pre-market-routine
```

The assistant produces a structured research brief built from the right Claude Trading Skills — without the user having to know which individual skill to invoke — and every output section ends with a clear human decision gate.

---

## Further reading

- `docs/01-architecture.md` — system layout and responsibility split.
- `docs/03-hermes-compatibility-notes.md` — Hermes v0.14.0 verification results, including the `deception_hide` threat-scanner workaround and timezone semantics.
- `docs/04-skill-integration-strategy.md` — degraded-mode rules and bundle naming.
- `docs/07-testing-acceptance-criteria.md` — what each test layer guarantees.
- `docs/08-release-playbook.md` — pre-release checklist.
- `CHANGELOG.md` — version history.
- `README.ja.md` — 日本語版。
