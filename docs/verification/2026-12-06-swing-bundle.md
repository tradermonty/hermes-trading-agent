# Swing bundle invocation after HERMES-01 — 2026-12-06 PT

## Purpose and scope

One real `/swing-opportunity-daily` invocation against the HERMES-01 branch, to
show how the new risk-gate steps (drawdown circuit breaker before screening,
pre-trade discipline gate before `/trade-ticket`) behave in a real Hermes run.

This is one bounded observation in an isolated profile with **no data access**.
It shows the fail-closed path only. It does not exercise a real
`drawdown-circuit-breaker` result, a screener result, or a `GO` from
`pre-trade-discipline-gate`. It is not a production run or a soak.

Raw response: [swing-opportunity-daily__response.md](2026-12-06-swing-bundle/swing-opportunity-daily__response.md).

## Exact materials

| Item | Value |
|---|---|
| Package | branch `hermes-01-monthly-coach-ci-upstream` at `72120e6696486c3ca3691c8e86d2a367eb3ba39b` |
| Bundle | `skill-bundles/swing-opportunity-daily.yaml`, sha256 `75d6e4b3…c00c93ecc` |
| SOUL.md | sha256 `7a7e3c3b…d835aa` (same as the 2026-11-19 runtime preflight) |
| Hermes | v0.17.0 (2026.6.19), upstream `5db1430a` |
| External skills | clean checkout of the pinned revision `2c9bb61c85025dc02046e7c208605ab2264637df` |
| Model | `gpt-5.5` via a custom OpenAI API-key provider. This does not validate the production Codex OAuth transport |
| Run time | 2026-12-06 04:33 PST (Sunday). Session id `20261206_043330_6f78a7` |

## How it was run

1. A fresh, empty `HERMES_HOME` in a temporary directory.
2. `hermes profile install <this worktree> --name bundle-check -y`. Install
   succeeded, 10 bundles listed, `cron list` reported no scheduled jobs.
3. The installed profile's `config.yaml` got a `model` block and one
   `custom_providers` entry that reads the key from the environment. No key was
   written to a file in this repository.
4. One non-interactive call, with only the `skills` toolset enabled, so the
   model could read skill instructions but could not run scripts or fetch data:

   ```bash
   hermes -p bundle-check chat -Q --source tool -t skills --max-turns 8 \
     -q "/swing-opportunity-daily Isolated verification run on Sunday 2026-12-06 PT (US cash market closed; last completed regular session Friday 2026-12-04). No skill scripts, market-data APIs, trade logs or account state are available in this session: do not invent any skill output, prices or tickers. Apply the bundle's risk gates and report exactly what can and cannot be concluded."
   ```

The production profile `trading-research-assistant`, its cron jobs, auth and
gateway were not touched. No message was delivered anywhere.

The published response drops only the first line of stdout, a local Hermes
notice that the optional `tirith` scanner is not installed. Raw stdout sha256
`67ea3700…0dcbc5`; published file sha256 `6fbcfe57…989eeb`. No other edits.

## What the response shows

| Check | Observed |
|---|---|
| New skills loaded | `drawdown-circuit-breaker` and `pre-trade-discipline-gate` are both listed as loaded |
| Fails closed without data | Risk gate `RESEARCH_ONLY`; candidate generation, sizing and pre-trade approval listed as blocked |
| Circuit breaker not treated as cleared | "No drawdown circuit-breaker clearance can be established"; provenance row status `unavailable` |
| Unavailable is not valid-empty | "This is unavailable, not valid_empty"; no zero-candidate claim |
| No fabricated tickers or prices | None in the response |
| No escalation to `/trade-ticket` | No candidates, no hand-off; "No trading action is supported" |
| Human decision gate | Present (section 7) |
| Data freshness / provenance | Table with observation date `unknown` and expected dates |

Gaps against the bundle's output instructions, recorded as found:

- The bundle asks to name the circuit-breaker result **and the exposure result
  separately**. The response has separate provenance rows for both, but the
  risk-gate block does not name an exposure-coach result.
- `data_quality` is reported only as `unavailable`. That is correct when the
  script did not run; the `EMPTY_STATE` and `PARTIAL` wording was not exercised.

## Not verified here

- A real `drawdown-circuit-breaker` or screener run with trade logs and market data.
- A `GO`, `NO_GO` or `REVIEW_REQUIRED` decision from `pre-trade-discipline-gate`.
- `/monthly-performance-review` with `trade-performance-coach`.
- The cron path and production Codex OAuth transport.
