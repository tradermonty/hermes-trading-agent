# Getting started: one path from a key-free install to Alpaca observation (HERMES-08)

This page is the single entry path. Each step works without the next one, and
each later step adds one capability. Nothing on this path places orders: the
current release is stage 1 of the README table ("Research and review").

1. [Synthetic example](#1-synthetic-example-no-keys) — no keys, no broker, no market data
2. [doctor](#2-doctor-what-is-available-and-what-is-not) — what is available, not set up, waiting upstream or not yet checked
3. [Alpaca observation](#3-alpaca-observation-read-only) — read-only account captures, optional
4. [Records and reviews](#4-records-and-reviews) — decision records, tickets, fills, memory lifecycle
5. [VCP shadow monitoring](#5-vcp-shadow-monitoring-optional) — optional, off until upstream ships the judge

Design details for every step are in
[docs/10-runtime-integration.md](10-runtime-integration.md). Settings
examples are in [docs/examples/](examples/).

## 0. Install

Install the Hermes profile as in the README Quick Start, then the runtime
into its own virtual environment, outside the profile and outside any source
checkout:

```bash
PROFILE=~/.hermes/profiles/trading-research-assistant
python3.11 -m venv ~/trading-research/venv
~/trading-research/venv/bin/pip install "$PROFILE/runtime"
```

The runtime keeps its state in `HERMES_TRADING_STATE_DIR` (default
`~/trading-research/state`) and reads `HERMES_TRADING_CONFIG` (default
`~/trading-research/config.yaml`). Both are outside the profile, so
`hermes profile update` never touches them.

Reinstall the runtime after every `hermes profile update`. The update
replaces the files under `$PROFILE/runtime` but not the installed package:

```bash
~/trading-research/venv/bin/pip install --force-reinstall "$PROFILE/runtime"
```

The commands below are written as `hermes-trading`; put
`~/trading-research/venv/bin` on your `PATH` or use the full path.

## 1. Synthetic example (no keys)

```bash
~/trading-research/venv/bin/hermes-trading example
```

It prints a fictional journal summary from a bundled fixture. The output says
`SYNTHETIC EXAMPLE` and names no market data. Use it to confirm the install
runs from any directory.

### First-week walkthrough (`example week`)

```bash
~/trading-research/venv/bin/hermes-trading example week                 # temporary directory, removed afterwards
~/trading-research/venv/bin/hermes-trading example week --workdir ~/hermes-week-demo   # keep the files
```

It runs the public CLI over one synthetic week (Mon 2026-12-07 to Fri
2026-12-11) and prints each command with its exit code and key result:

1. Monday 06:00 PT, morning preparation: `market session` on a bundled synthetic calendar says the brief is pre-open and the last completed session was Friday.
2. `state init`, then journaling with `review record`: a swing entry in SYN-A, a pass in SYN-C with its skip reason, and a long-term add in SYN-A. (`review quick` asks the same fields interactively.)
3. Goals: `goal link` puts the two SYN-A records under different goals (swing and long-term core); `goal list` shows the counts.
4. Friday after the close, `portfolio check` flags SYN-A above a 30% cap and shows the weight behind the flag.
5. The weekly review in all three modes: `--mode trade --goal swing`, `--mode investment --goal core` (a quiet long-term portfolio: no material change) and `--mode both`.
6. `review followup import` carries the week's questions, and `review followup list --on 2026-12-18` shows them due next Friday.

It needs no API key, network, model or brokerage account. While it runs, the state dir, runtime config and HOME point inside the working directory, so your normal state directory is never read or written; the environment is restored afterwards. `--workdir` must be an empty or new folder, or one an earlier `example week` made; it may not be or contain your state directory. Running it again there adds no records, links or questions. `make example-week` runs it from a checkout, and CI compares the result with `runtime/tests/fixtures/example_week_expected.json`.

#### 日本語での手順

`hermes-trading example week` は、合成した1週間 (2026-12-07 月〜12-11 金) を公開 CLI で順に実行し、各コマンドと終了コード、主な結果を表示します。月曜朝のセッション確認、見送りを含む判断の記録、同じ銘柄を長期とスイングの目的に分ける操作、金曜の集中度チェックによる警告とその根拠、動きのない長期ポートフォリオ、trade・investment・both の3つのモードの週次レビュー、翌週に持ち越す質問までを扱います。API キー、ネットワーク、モデル、証券口座は使いません。実行中は状態ディレクトリ、設定、HOME を作業ディレクトリの中に向けるため、普段の状態ディレクトリには触れません。終わると環境は元に戻ります。`--workdir` を付けるとファイルを残せます。同じ作業ディレクトリで再実行しても、記録や質問は増えません。

## 2. doctor: what is available and what is not

```bash
~/trading-research/venv/bin/hermes-trading doctor --profile-root "$PROFILE"
```

doctor reads local files only. It never reads broker keys and never contacts
Alpaca: the `--network` option exists, but this release registers no
connection check, so it reports `network` as `NOT_CONFIGURED`. A passing
doctor does not authorize order execution.

### Capability states

Every capability is in one of four states. Only a capability that is not
available is stopped; the others keep working.

| State | doctor shows | Meaning | What to do |
|---|---|---|---|
| Available | `OK` | Works with what is installed and configured; for a capability that needs no connection, this is the whole check | Nothing |
| Not configured | `NOT_CONFIGURED` | Optional and not set up yet | Set it up only if you need it |
| Upstream pending | `UPSTREAM_PENDING` | claude-trading-skills (CTS) at the pinned revision does not ship the skill it needs | Wait for CTS; the rest keeps working |
| Connection not verified | `OK` on `capability:alpaca_observe` | The settings and the credential boundary are valid, but doctor cannot show that the connection works | Run one `hermes-trading alpaca capture`; it is verified when the capture ends with status `complete` |

For Alpaca, `capability:alpaca_observe OK` means "configured", not
"connected". The first `complete` capture is the evidence of a working
connection; for market data, `hermes-trading alpaca market-data check`
followed by `market_data_entitlement OK`.

Three more doctor states need attention. `ERROR` is a local problem, such as
an invalid config file. `CONNECTION_FAILED` is reserved for connection
checks, which this release does not run. `WARN` means it works but something
differs from the tested setup or needs a look: a CTS revision other than the
pin, a deprecated setting such as `ALPACA_PAPER`, or a credential boundary
that is not confirmed.

### Capabilities in this release

| Capability | doctor line | Needs | State with no keys and no CTS |
|---|---|---|---|
| Synthetic example | `capability:synthetic_example` | nothing | Available |
| Manual decision review (`review template/record/run/summary`) | none; built in | nothing | Available |
| Trade memory lifecycle | `capability:trade_memory` | CTS `trader-memory-core` | Not configured |
| Performance review | `capability:performance_review` | CTS `trade-performance-coach` | Not configured |
| Alpaca account observation | `capability:alpaca_observe` | `[alpaca]` extra and `broker.credentials_file` | Not configured |
| Market calendar | `market_calendar` | `market.calendar.provider` | Not configured (sessions reported as degraded) |
| Market data bars | `market_data` | `market_data.feed` | Not configured |
| VCP shadow monitoring | `capability:vcp_intraday` | CTS `vcp-intraday-entry`, a feed, `strategies.vcp_intraday.enabled` | Not configured; Upstream pending once CTS is set |
| Order execution | `broker_config` | the separate execution component and its own policy file ([docs/12](12-paper-execution.md)); no broker sender in this release | Refused (`execution.enabled: true` is an error) |

The capability names above come from the runtime (`CAPABILITIES` in
`runtime/src/hermes_trading_runtime/doctor.py`). A test,
`runtime/tests/test_docs_consistency.py`, fails if the doctor statuses, the
capability names, the settings names or the commands on this page drift from
the implementation.

## 3. Alpaca observation (read-only)

Optional. It needs the `[alpaca]` extra and Alpaca keys in a credentials file
owned by a separate broker user, never in the profile `.env`.

1. Install the extra: `~/trading-research/venv/bin/pip install "$PROFILE/runtime[alpaca]"`.
2. Write the runtime config from
   [examples/runtime-config.minimal.yaml](examples/runtime-config.minimal.yaml).
   Add `broker.credentials_file` and `broker.account_alias`. The alias binds
   the first captured account and is required to hand positions to CTS
   (`alpaca normalize`); without it the binding is `unaliased`.
3. Set up the broker user and the credentials file:
   [docs/10 "Credential boundary"](10-runtime-integration.md#credential-boundary).
   `capture` runs as the broker user and resolves the config and state
   directory for that user, so point that user's `HERMES_TRADING_CONFIG` at
   the same settings.
4. `hermes-trading doctor --profile-root "$PROFILE"` as the research user:
   `credential_boundary` and `capability:alpaca_observe` should be `OK`.
5. As the broker user: `hermes-trading alpaca capture`. The connection is
   verified when it ends with status `complete`. Then, with
   `CLAUDE_TRADING_SKILLS_REPO` set,
   `hermes-trading alpaca normalize --capture <id>`.

Until step 5 gives a `complete` capture, the capability is "Connection not
verified". A capture reads the account, positions, orders, activities,
calendar and clock. It cannot place, change or cancel orders. Capture files
are private to the broker user; whoever runs `store ingest-capture` in step 4
must be able to read the capture directory (see
[docs/10 "Open items"](10-runtime-integration.md#open-items)).

## 4. Records and reviews

Without keys:

```bash
hermes-trading review quick                      # answer questions; saves one record after you confirm
# or write the record yourself:
hermes-trading review template > decision.yaml   # a blank decision record
# fill in decision.yaml (decision, rationale, ...) before recording it
hermes-trading review record --file decision.yaml
hermes-trading review run --help                 # root cause, lesson, when it applies
hermes-trading review summary
```

The full manual-review steps are in
[docs/10 "Manual review without API keys"](10-runtime-integration.md#manual-review-without-api-keys-hermes-06a).

With CTS set (`CLAUDE_TRADING_SKILLS_REPO`) and Alpaca captures in the store:

- `hermes-trading store ingest-capture <capture_dir>` and `store ticket add` keep runs,
  tickets and broker IDs together.
- `hermes-trading memory plan` / `memory apply` pass settled fills to the CTS
  memory lifecycle.
- `hermes-trading review link` and `review broker-summary` show each decision
  next to its fills.

An `APPROVED` ticket is a research review state. It never becomes an order.

## 5. VCP shadow monitoring (optional)

Off by default. It turns on only when all of these hold: the pinned CTS
revision ships `vcp-intraday-entry`, `market_data.feed` is set, and
`strategies.vcp_intraday.enabled: true`. With the current pin, doctor shows
`UPSTREAM_PENDING` on `capability:vcp_intraday` and the rest of the path is
unaffected. `hermes-trading vcp status` shows the state and creates nothing.
Shadow mode writes alerts to a local outbox and never places orders.

## Minimal settings

| Setting | Where | Default |
|---|---|---|
| `HERMES_TRADING_CONFIG` | environment | `~/trading-research/config.yaml` |
| `HERMES_TRADING_STATE_DIR` | environment | `~/trading-research/state` |
| `HERMES_TRADE_TICKET_DIR` | environment | `~/trading-research/tickets` |
| `HERMES_TRADING_PROFILE_ROOT` | environment | none; same as `doctor --profile-root` |
| `HERMES_TRADER_MEMORY_DIR` | environment | none; same as `memory --memory-dir`, the trader-memory-core thesis directory |
| `CLAUDE_TRADING_SKILLS_REPO` | environment | none; CTS capabilities are Not configured |
| `broker.*`, `execution.*`, `market.*`, `display.*`, `market_data.*`, `strategies.*`, `delivery.*` | runtime config file | [examples/runtime-config.reference.yaml](examples/runtime-config.reference.yaml) |

`hermes-trading` reads these from its own environment. A shell does not load
the profile `.env`; the profile `.env` values reach the runtime only when
Hermes runs it and passes them through (`terminal.env_passthrough` in the
profile `config.yaml`, which profiles from before HERMES-02b need to edit by
hand; see docs/10 "Migration from 0.1.x").

Without a config file the runtime uses Alpaca, paper, read-only, execution
disabled. Once you write a file, `broker.provider`, `broker.environment` and
`broker.access` are required, and unknown keys are refused.

## Migration from 0.1.x

| You have | Move to | Details |
|---|---|---|
| `ALPACA_PAPER`, `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` in the profile `.env`, or the `your_alpaca_mcp_server` placeholder | `broker.environment` in the runtime config, keys in the broker user's credentials file; remove the Alpaca MCP entry and the `ALPACA_*` passthrough | [docs/10 "Migration from 0.1.x"](10-runtime-integration.md#migration-from-01x) |
| Tickets saved by hand under `HERMES_TRADE_TICKET_DIR` (`*.ticket.yaml`) | Keep the files; record each with `hermes-trading store ticket add <file>`. The ticket schema is unchanged | [docs/10 "Tickets"](10-runtime-integration.md#tickets) |
| Cron jobs registered before HERMES-03a | `bash cron-setup/create_cron_jobs.sh --dry-run`, then `--adopt-legacy` to take over the matching jobs (same id) | [cron-setup/README.md](../cron-setup/README.md) |
| No runtime | Install it (step 0); nothing in the profile depends on it | — |

Back up before you start: the profile `config.yaml`, `cron/jobs.json`,
`cron/output/`, and the profile `.env` **without** the broker keys (the
commands are in docs/10).

These steps are documented from the code and docs/10. An upgrade from the
v0.1.6 release with existing state has not been run yet; see the
verification record below.

## Rollback

The full procedure is in
[docs/10 "Upgrade and rollback"](10-runtime-integration.md#upgrade-and-rollback).

| Part | How | State |
|---|---|---|
| Runtime | `pip install --force-reinstall "<previous profile>/runtime"` | The state directory, tickets and the config file stay. A runtime older than the store schema refuses to open `runs/store.sqlite3` instead of writing to it |
| Profile | Installed from a local directory: check out the previous tag there, then `hermes profile update`. Installed from GitHub: install a checkout of the tag with `hermes profile install <dir> --name trading-research-assistant --force` | `--force` replaces the profile `config.yaml`; save it first. A release before HERMES-03a deletes `cron/jobs.json` and `cron/output/`; restore them from the backup |
| Cron jobs | Restore `cron/jobs.json` from the backup. Do not run the older release's `cron/create_cron_jobs.sh`: it creates jobs without checking what exists | When you roll forward again, run `bash cron-setup/create_cron_jobs.sh --dry-run` first |
| Broker settings | Restore the profile `config.yaml` and `.env` from the backup | Re-adding keys to the profile `.env` lets the research agent read them; keep the credentials file instead |

## What is verified, and how

[docs/verification/2026-12-06-hermes-08-install-acceptance.md](verification/2026-12-06-hermes-08-install-acceptance.md)
records which steps were checked with offline fixtures, which with a clean
install, and which are not run yet (real Alpaca GET, model execution,
delivery, Paper orders). Do not read an offline fixture result as evidence of
a real connection.
