# HERMES-08 install and update acceptance (2026-12-06)

What was checked for the key-free install path, the runtime outside the
source checkout, state across a profile update, and the CTS pin, and what was
not run. No credentials, account numbers or broker data appear in this record
or in the runs it describes.

## Versions

| Item | Value |
|---|---|
| Run at | 2026-12-06 23:36–23:40 America/Los_Angeles (2026-12-07 07:36–07:40 UTC) |
| Profile source | branch `hermes-08-install-release-docs` on top of `fa82ee6` (HERMES-07), working tree with the HERMES-08 changes |
| Profile `distribution.yaml` version | 0.1.6 |
| Runtime | `hermes-trading-runtime` 0.2.0, built as a wheel from `runtime/` |
| CTS | `2c9bb61c85025dc02046e7c208605ab2264637df`, the revision in `data/compatibility-lock.yaml` |
| Hermes | Hermes Agent v0.17.0 (2026.6.19), upstream `5db1430a` |
| Python | 3.11.15 (macOS, Darwin 25.5.0) |
| Settings mode | no runtime config file (defaults: alpaca, paper, read, execution disabled), and separately the two files in `docs/examples/` |

## Kinds of evidence

Each result below names one kind. A result of one kind is not evidence of
another: an offline fixture does not show a real connection, and a clean
install does not show that a scheduled job fires.

| Kind | Run in this record |
|---|---|
| Offline fixture / unit and contract tests | Yes |
| Clean install in an isolated HOME | Yes |
| Isolated Hermes profile install and update | Yes (no alias, no cron jobs, no model) |
| Alpaca real GET (Paper account) | **NOT_RUN** |
| Model execution (chat, `cron run`) | **NOT_RUN** |
| Delivery (Telegram, Slack and other targets) | **NOT_RUN** |
| Paper order | **NOT_RUN**; no execution component exists in this release |
| Production profile and registered cron jobs | Not touched |

## Results

### 1. Clean install, runtime outside the source checkout — PASS

Kind: clean install. A wheel built from `runtime/` was installed without
extras into a new virtual environment. Every command ran with
`env -i HOME=<temp> PATH=<venv>/bin:/usr/bin:/bin` from a directory outside
the repository.

| Command | Result |
|---|---|
| `hermes-trading version` | `hermes-trading-runtime 0.2.0 (Python 3.11.15)` |
| `hermes-trading example` | `SYNTHETIC EXAMPLE - fictional trades, not market data` |
| `hermes-trading doctor` | exit 0, `Result: PASS` |
| `hermes-trading doctor --profile-root <repo>` | `Result: PASS` |
| `hermes-trading state init` | created `runs, raw, jobs, outbox, examples, reviews, layout.json` |
| `hermes-trading review template` | exit 0 |
| `import hermes_trading_runtime` | loaded from the venv's `site-packages`, not from the checkout |

### 2. doctor without keys and with the pinned CTS — PASS

Kind: clean install. With `CLAUDE_TRADING_SKILLS_REPO` set to the pinned
checkout and `--profile-root` set to the repository:

| Check | Status |
|---|---|
| `profile_lock` | `OK`, runtime 0.2.0 matches `data/compatibility-lock.yaml` |
| `cts` | `OK`, 75 skills, revision `2c9bb61…` matches the tested pin |
| `capability:synthetic_example` | `OK` |
| `capability:trade_memory` | `OK` |
| `capability:performance_review` | `OK` |
| `capability:vcp_intraday` | `UPSTREAM_PENDING`: `vcp-intraday-entry` is not in the pinned CTS index |
| `capability:alpaca_observe` | `NOT_CONFIGURED`: no `broker.credentials_file` |
| `market_calendar`, `market_data` | `NOT_CONFIGURED` |
| `network` | `NOT_CONFIGURED`: not requested |
| Result | `PASS` |

The VCP capability waiting on upstream does not stop the other capabilities,
which is the intended result for the initial review release.

### 3. Settings examples — PASS

Kind: clean install. `doctor` with `HERMES_TRADING_CONFIG` set to
`docs/examples/runtime-config.minimal.yaml` and then to
`runtime-config.reference.yaml`: `broker_config OK` (paper/read, execution
disabled), no `WARN` or `ERROR`, `Result: PASS`.

### 4. State across a profile update — PASS

Kind: isolated Hermes profile install and update. With `HOME` and
`HERMES_HOME` in a temp directory:

1. `hermes profile install <copy of the worktree> --name h08-acceptance -y`
   (no `--alias`). The installed profile contains `runtime/`.
2. The runtime was installed from `<profile>/runtime`.
   `doctor --profile-root <profile>`: `profile_lock OK`,
   `schedule_timezone OK`, `PASS`.
3. `state init`, then `review record --file` with the
   `manual_review/pass_record.yaml` test fixture: one decision record saved.
   A placeholder `cron/jobs.json` was written into the profile.
4. `hermes profile update h08-acceptance -y`: `Updated 'h08-acceptance' → v0.1.6`.
5. The runtime was reinstalled from `<profile>/runtime` (`--force-reinstall`).
6. The SHA-1 of every file under `~/trading-research/` was the same before
   and after (2 files). `cron/jobs.json` was still present. `review summary`
   still counted the record (`Candidates 1`, `passed 1`). `doctor` still `PASS`.

Limit: the update re-pulled the same source, so this shows that state and
`cron/jobs.json` survive an update, not an upgrade from an older release.

### 5. Automated tests — see the PR

Kind: offline fixture. The counts are in the pull request for this change.
`runtime/tests/test_docs_consistency.py` checks that the doctor statuses and
capability names, the CLI commands, the environment variable names and the
settings examples on `docs/11-getting-started.md` and the READMEs match the
runtime.

## Not run, and what would show it

| Item | Status | How to run it |
|---|---|---|
| Alpaca real GET | NOT_RUN | As the broker user with a Paper key: `doctor --network`, then `alpaca capture`; record the capture id and outcome, not the account number. See `docs/verification/HERMES-04a-paper-get-check.md` |
| Market data real GET | NOT_RUN | `docs/verification/HERMES-04b-market-data-check.md` |
| Scheduler fire and model run | NOT_RUN | `docs/verification/HERMES-03-scheduler-fire-check.md`; calls a paid model |
| Delivery to a chat target | NOT_RUN | Set `HERMES_CRON_DELIVER` in an isolated profile and fire one job |
| Upgrade from an older release (0.1.6 tag) with state | NOT_RUN | Install the tag in an isolated HOME, create state, update to this branch, compare hashes |
| Linux broker-user credential boundary | NOT_RUN here (CI covers the ownership checks) | `docs/10-runtime-integration.md` "Credential boundary" |
| VCP shadow monitoring | BLOCKED_UPSTREAM | Needs a CTS revision that ships `vcp-intraday-entry`, then a 20-session shadow observation counted from the start of operation |

The observation period for VCP is counted after operation starts. Finishing
a development PR does not stand in for it.
