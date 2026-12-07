# Optional Paper execution (HERMES-09)

This page describes the optional execution component. It is not part of the
research and review release, and nothing in this release sends an order.

| Stage | Scope | State |
|---|---|---|
| 09a | Execution policy, authorization, intents, single-writer ledger, account binding, reservations, entry checks | This change. No broker sender ships |
| 09b | Alpaca Paper sender, order status, partial fills, cancels, REST reconciliation after a disconnect | Not started |
| 09c | Exits with the CTS evaluation, mechanical protection, partial holdings, recovery, stop modes | Not started |

## What stays true

- The research runtime (`hermes-trading`, the Hermes profile, bundles, cron)
  never executes orders. `execution.enabled: true` in the research runtime
  config is still an error. No research module imports the execution
  package, and `hermes-trading` has no order command.
- A research trade ticket's `APPROVED` is a review state, not an order. The
  execution request carries only the ticket id, for reference. An order needs
  an execution authorization from an operator listed in the execution
  policy, covering exactly that order (request id, symbol, side, quantity,
  limit price) and not older than `authorization_ttl_minutes`.
- Paper only. `environment: live` in the execution policy is refused.
- Credentials are never in the policy file. 09b reads them through the broker
  credential boundary in [docs/10](10-runtime-integration.md).

## Execution directory and policy

The component keeps everything under `HERMES_EXECUTION_DIR` (default
`~/trading-research/execution`). That directory must not be, contain, or sit
inside the research state dir, the ticket dir, or the Hermes home; the
runtime refuses an overlapping path. `HERMES_EXECUTION_DIR` belongs to the
execution process, not to the Hermes profile `.env`.

| File | Purpose |
|---|---|
| `policy.yaml` | The only switch. No file, or `enabled: false`, means execution is disabled |
| `ledger.sqlite3` | Intents, events and refusals (0600; directory 0700) |
| `writer.lock` | Held by the single writer for as long as it runs |

A policy for this stage, with every key required:

```yaml
version: 1
enabled: true
environment: paper            # live is refused
account:
  provider: alpaca
  account_id: "PA0000000000"  # the ledger is bound to this account
  account_alias: alpaca-paper-main
strategy: manual_swing        # exactly one strategy per ledger
instruments: us_equity_long   # US equity/ETF long only
authorized_operators: [operator-a]
limits:
  max_order_notional: "2000"
  max_reserved_notional: "5000"
  max_quantity: 500
  max_open_positions: 3
  max_new_entries_per_day: 2
  min_equity: "20000"            # broker equity floor (mechanical)
  max_account_age_seconds: 60
  max_reconciliation_age_seconds: 300
  max_quote_age_seconds: 15
  max_limit_above_ask_bps: 25
  max_gate_report_age_minutes: 60
  authorization_ttl_minutes: 30
```

The numbers above are an example, not a recommendation. A missing or `null`
limit is an error: the component does not estimate risk limits from the
account. Money limits are decimal strings or integers; floats are refused.
Unknown keys and duplicate keys are refused. Only `true` / `false` are
booleans: `enabled: yes` is refused, and names such as `on` or `no` are
refused because YAML 1.1 reads them as booleans. `version` must be the
integer `1`.
The policy file must be a regular file (not a symlink) owned by the user
running the execution component and not writable by group or others
(`chmod 600`).

`hermes-trading-execution status` prints whether execution is enabled, the
binding, every limit and the ledger's reservations. `hermes-trading-execution
intents` lists intents. Both are read-only: they do not create the ledger,
take the writer lock or contact a broker.

## Ledger

- **Single writer.** A writer takes an exclusive lock on `writer.lock`; a
  second writer is refused. Each change is one SQLite `BEGIN IMMEDIATE`
  transaction with `synchronous = FULL`.
- **Account binding.** The first writer records provider, environment,
  account id and strategy. A policy that names another account, environment
  or strategy is refused; use another `HERMES_EXECUTION_DIR`.
- **Append-only history.** An intent's terms (client order id, account,
  symbol, side, quantity, limit, authorization, policy hash) never change.
  Triggers refuse those updates, every delete, and any status move outside
  the transitions below. Every move and every refusal is a row.
- **Reservations.** PREPARED, SUBMITTING, SUBMITTED and SUBMIT_UNKNOWN
  reserve their notional; ABANDONED releases it. Releasing a submitted
  reservation from broker state is 09b.

```
PREPARED -> SUBMITTING -> SUBMITTED | SUBMIT_UNKNOWN
PREPARED -> ABANDONED
```

## Entry flow

1. `prepare_entry` runs every check, and in one transaction reserves the
   notional and commits the intent with a new `client_order_id`. It sends
   nothing. Reusing a `request_id` with the same terms returns the same
   intent; with other terms it is refused.
2. `send_prepared` re-runs every check with fresh inputs, refuses if the
   policy file changed since the intent was prepared, commits `SUBMITTING`,
   and then calls the sender once.
3. Any exception from the sender, or an answer without a broker order id,
   leaves the intent `SUBMIT_UNKNOWN`. It is never sent again, under the same
   or a new `client_order_id`, and its symbol stays blocked for new intents.
   A `client_order_id` alone does not make a send exactly-once; 09b resolves
   unknown intents from broker state.

## Checks before every entry (prepare and send)

| Check | Refused when |
|---|---|
| Authorization | missing, from an operator not listed, not covering this exact order, or expired |
| Account view | another account, not paper, not `ACTIVE`, trading blocked, older than `max_account_age_seconds` |
| Reconciliation | missing, for another account, older than `max_reconciliation_age_seconds`, not complete, or not attributed. Without complete, attributed reconciliation there is no new entry |
| Order shape | not the policy strategy, not a buy, ticker not US equity/ETF style, quantity not a positive whole number or above `max_quantity`, limit not a positive Decimal or with too many decimals |
| Quote | missing, another symbol, older than `max_quote_age_seconds`, crossed, or limit more than `max_limit_above_ask_bps` above the ask |
| Money | notional above `max_order_notional`; reserved plus notional above `max_reserved_notional`; buying power minus reservations below notional; broker equity below `min_equity` |
| Exposure | the account already holds the symbol, a broker open order or an active intent exists for it, `max_open_positions` reached, `max_new_entries_per_day` reached (New York date) |
| CTS reports | pre-trade-discipline-gate `overall_decision` and this symbol's actionable candidate are not both `GO`; drawdown-circuit-breaker `recommendation` is not `TRADING_ALLOWED`, or `data_quality` is not `OK` (`EMPTY_STATE` and `PARTIAL` are refused); either report stale, without a timezone-aware `generated_at`, or dated (`as_of`, `as_of_date`) for another New York day |
| Same day | at send time, the intent was prepared on an earlier New York date (orders are day orders) |

The CTS reports are read by their JSON status, never by exit code. The
circuit breaker reads the realized-P&L journal; the broker equity floor and
buying power are separate mechanical limits and are always checked. A
circuit breaker that found no theses (`data_quality: EMPTY_STATE`) is
refused: CTS reports the same for a missing or wrong state dir, and then its
loss limits did not run. Register the thesis in trader-memory-core before
the entry and rerun the breaker. A `TRADING_ALLOWED` breaker never waives
the broker equity floor or buying power.

Buying power is checked conservatively: earlier reservations are subtracted
even when the broker already counts their open orders.

## Limits of 09a

- **The authorization is not yet authenticated.** `ExecutionAuthorization`
  is a value the caller builds; any code that can call `prepare_entry` as the
  execution user can name a listed operator. In 09a this is a recorded
  decision, not a security boundary. 09b, which adds the only sender, must
  have the execution process accept authorizations from the operator only
  (for example an operator-entered confirmation the process checks) before
  any order can leave.
- **Process separation is by code, files and entry point so far.** The
  research runtime cannot reach the execution package, and the execution
  component has its own directory, policy, ledger and command. Running it
  as a separate OS user, like the broker credential boundary, comes with the
  09b sender.
- **The caller supplies `now` and the observations.** Freshness checks are
  only as good as the clock and the account view, reconciliation and quote
  the caller passes. 09b builds these from the broker adapter.
- **Reservations of submitted intents are not released in 09a.** Once
  `max_reserved_notional` is used, new entries stop until 09b settles them
  from broker state or the operator abandons PREPARED intents.
- **A crash after `SUBMITTING` is committed** leaves the intent SUBMITTING:
  reserved, its symbol blocked, never resent. 09b resolves it from the broker.

## Live migration conditions (design only)

Live stays off. Enabling it is a separate, explicit change to `AGENTS.md`,
`SOUL.md`, this policy loader and the safety tests, made together. Before
that change, at least:

- 09b and 09c are merged and their Paper order trials are recorded.
- Paper fills are not taken as evidence of live slippage, queue position or
  dividend handling.
- Reconciliation and account binding come from the complete memory export
  and account binding contract (CTS #493), not a stub.
- A written runbook covers stop modes, unknown submissions and recovery.

## Verification for 09a

Covered by unit tests with a fake sender only (`runtime/tests/test_execution_*.py`).
Not run: any Alpaca call, Paper or live; any order; any model run.
