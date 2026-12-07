# Optional Paper execution (HERMES-09)

This page describes the optional execution component. It is not part of the
research and review release. No command in this release sends or cancels an
order: the Alpaca Paper order client and the lifecycle functions are a
library for the execution process, exercised by tests against fakes only.

| Stage | Scope | State |
|---|---|---|
| 09a | Execution policy, authorization, intents, single-writer ledger, account binding, reservations, entry checks | Done (PR #23) |
| 09b | Alpaca Paper sender, order status, partial fills, cancels, REST reconciliation after a disconnect | This change. Library only; no command sends. Paper trial NOT_RUN |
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
- **Reservations.** PREPARED, SUBMITTING, SUBMITTED, SUBMIT_UNKNOWN,
  PARTIALLY_FILLED and CONFLICT reserve their whole notional (a partial fill
  keeps the whole reservation, which is conservative). FILLED, CANCELED,
  EXPIRED, REJECTED, NOT_FOUND, OPERATOR_CLOSED and ABANDONED release it.
- **Broker fields (schema 2).** `broker_order_id` is set once and a trigger
  refuses any change. `broker_status`, `filled_qty`, `filled_avg_price` and
  `broker_updated_at` follow the broker. The lifecycle never lowers
  `filled_qty`: a decrease reported by the broker is a CONFLICT, not an
  update (enforced in code, not by a trigger).

```
PREPARED         -> SUBMITTING | ABANDONED
SUBMITTING       -> SUBMITTED | SUBMIT_UNKNOWN | <broker state> | NOT_FOUND
SUBMIT_UNKNOWN   -> SUBMITTED | <broker state> | NOT_FOUND
SUBMITTED        -> <broker state>
PARTIALLY_FILLED -> FILLED | CANCELED | EXPIRED | CONFLICT
CONFLICT         -> FILLED | CANCELED | EXPIRED | REJECTED | OPERATOR_CLOSED   (resolve_conflict only)

<broker state> = PARTIALLY_FILLED | FILLED | CANCELED | EXPIRED | REJECTED | CONFLICT
```

The final states have no way out. A schema 1 ledger (09a) is
migrated to schema 2 by the first writer that opens it: the intents table is
rebuilt in one transaction with every row and event kept, and an older
runtime refuses a schema 2 ledger.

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
   A `client_order_id` alone does not make a send exactly-once; unknown
   intents are resolved from broker state (see "Order lifecycle"). The one
   exception is `OrderRejected`: the broker answered 401 or 403, so no order
   exists, and the intent becomes `REJECTED`.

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


## Order lifecycle (09b)

### The Alpaca Paper order client

`execution/alpaca_paper.py` (`AlpacaPaperBroker`) talks to
`https://paper-api.alpaca.markets` with plain `requests`. Its session is
sealed like the observe adapter's and has its own allowlist:

| Request | Use |
|---|---|
| `POST /v2/orders` | submit one limit day order with the intent's `client_order_id` |
| `GET /v2/orders/<uuid>` | order status by broker id |
| `GET /v2/orders:by_client_order_id` | order status by `client_order_id` |
| `GET /v2/orders` | list orders (all statuses) over a window, paged; incomplete listings raise |
| `DELETE /v2/orders/<uuid>` | cancel one order |

Everything else is refused before a byte leaves the process: the live host,
plain HTTP, cancel-all (`DELETE /v2/orders`), liquidation
(`DELETE /v2/positions`), replace (`PATCH`), account configuration, and any
other path. There is no setting that changes the host. Redirects are not
followed and proxy settings from the environment are ignored. Credentials
are an `AlpacaCredentials` value (for example from
`AlpacaPaperBroker.from_credentials_file`, the same dotenv format as the
broker credential boundary in [docs/10](10-runtime-integration.md)); they
never appear in the policy file.

| POST answer | Conclusion |
|---|---|
| 2xx with the same `client_order_id` | `SUBMITTED` with the broker order id |
| 401 or 403 | `REJECTED`: the broker created no order |
| timeout, connection error, 5xx, 429, 422, 409, 400, unreadable body, another `client_order_id` | `SUBMIT_UNKNOWN`: the order may exist |

A 422 is not read as a rejection because Alpaca also answers 422 when the
`client_order_id` is already used, which means the order exists. The POST
is made once; nothing here retries it.

### Reconciliation over REST

`lifecycle.reconcile_intents(ledger, broker, now=...)` is the recovery path
after a stream disconnect, a process restart or a lost answer. It does not
depend on a stream. For each intent in SUBMITTING, SUBMITTED,
SUBMIT_UNKNOWN or PARTIALLY_FILLED it looks the order up (by broker id when
the ledger has one, otherwise by `client_order_id`) and settles the intent:

| Broker answer | Ledger |
|---|---|
| `new`, `accepted`, `pending_new`, `held`, `done_for_day`, `pending_cancel` and other working states | SUBMITTED, or PARTIALLY_FILLED when `filled_qty > 0` |
| `partially_filled` | PARTIALLY_FILLED with `filled_qty` and `filled_avg_price` |
| `filled` (with `filled_qty` equal to the quantity) | FILLED |
| `canceled`, `expired` | CANCELED, EXPIRED (any partial fill is kept) |
| `rejected` | REJECTED |
| other terms than the intent (symbol, side, quantity, limit, type, time in force, client order id, broker id), a fill that goes down or above the quantity, `replaced` | CONFLICT (reservation kept, symbol blocked) |
| a status this component does not know | unchanged, recorded |
| 404 | unchanged, recorded as an observation |
| network error, 5xx, 401/403, unreadable body | unchanged, recorded |

It then lists the account's orders from five minutes before the earliest
unsettled intent, and always at least one day back, and reports, without
adopting them: orders with this component's `hte-` prefix that no intent
knows, open orders placed outside this component, and orders the broker
holds for ABANDONED intents. Every intent settled without a broker order id
after it may have reached the broker (REJECTED by a 401/403 at send,
NOT_FOUND) is also looked up by `client_order_id` on every reconcile,
however old it is, and any order found is reported as resurfaced. So a 403
that came from a gateway after the broker took the order is caught by the
next reconcile. A failed lookup of this kind is listed in `recheck_errors`. `ReconcileReport.orders_clean` is true only when every
lookup answered, the listing was complete and nothing was reported. It is
order-level only: it is not the complete, attributed reconciliation the
entry checks need, which still waits for the account binding and memory
export contract (CTS #493).

### Cancel

`lifecycle.cancel_intent(..., by=<operator>)` cancels a SUBMITTED or
PARTIALLY_FILLED order with a broker order id. The request is committed to
the ledger before the DELETE; the answer (`accepted`, `not_cancelable`,
`not_found`, or lost) is recorded. The status changes only when a later
reconcile sees the broker state: `canceled`, or `filled` when the fill won
the race. A lost cancel answer is not retried. An unknown submission cannot
be cancelled: reconcile it first.

### Unknown submissions and NOT_FOUND

A 404 never proves that an order was not sent: the POST may still be in
flight, or the lookup may have reached a lagging replica. An unknown
submission stays SUBMIT_UNKNOWN (reserved, symbol blocked) until the broker
shows the order, or until an operator settles it with
`lifecycle.resolve_not_found(..., by=<operator>, reason=...)`, which moves it
to NOT_FOUND only when all of these hold at that moment:

1. the intent is at least four days old and its New York day has ended. A
   day order sent after the close works in the next session, which a long
   weekend can push three days out. Four days is a heuristic that covers
   that without a market calendar, not a proof: a rare closure longer than
   that could still leave a day order waiting, which is one more reason the
   later reconciles keep looking the order up;
2. the lookup by `client_order_id` answers 404;
3. a complete order listing from five minutes before the intent until now
   does not contain the `client_order_id`.

If the lookup or the listing finds the order, the intent is settled from it
instead. Every refusal is recorded. NOT_FOUND releases the reservation and
is final; a later entry for the symbol is a new intent with a new
authorization, never an automatic resend. If the order shows up after all,
the next reconcile reports it as resurfaced.

### CONFLICT

CONFLICT keeps the reservation and blocks the symbol, and reconcile stops
following the intent. After a person has dealt with the order at the broker
(for example cancelled it by hand), `lifecycle.resolve_conflict(...,
by=<operator>, reason=...)` reads the order again. The order must be final
(`filled`, `canceled`, `expired`, `rejected` or `replaced`); a working
order, a 404 or a failed read is refused and recorded. Then:

- if every reconcile check passes again (terms, fills, status), the intent
  takes that state with the broker's fill figures and order id;
- otherwise it becomes OPERATOR_CLOSED: the ledger no longer describes the
  order, and any shares it bought are the operator's to manage. The
  broker's answer and the remaining problems are in the event.

Both release the reservation. The ledger refuses any other way out of
CONFLICT.

## Limits of 09a

- **The authorization is not yet authenticated.** `ExecutionAuthorization`
  is a value the caller builds; any code that can call `prepare_entry` as the
  execution user can name a listed operator. In 09a this is a recorded
  decision, not a security boundary. Before any command can send an order,
  the execution process must accept authorizations from the operator only
  (for example an operator-entered confirmation the process checks). 09b
  adds the Paper order client but not this check, so it ships no command
  that sends (see "Limits of 09b").
- **Process separation is by code, files and entry point so far.** The
  research runtime cannot reach the execution package, and the execution
  component has its own directory, policy, ledger and command. Running it
  as a separate OS user, like the broker credential boundary, is still
  open after 09b (see "Limits of 09b").
- **The caller supplies `now` and the observations.** Freshness checks are
  only as good as the clock and the account view, reconciliation and quote
  the caller passes. Building them from the broker is still open after 09b.
- **Reservations of submitted intents** are released by 09b's reconcile
  when the broker reports a final state.
- **A crash after `SUBMITTING` is committed** leaves the intent SUBMITTING:
  reserved, its symbol blocked, never resent. 09b's reconcile settles it
  from the broker by `client_order_id`.

## Limits of 09b

- **No command sends or cancels.** `hermes-trading-execution` still has
  only `status` and `intents`. The two conditions 09a set for any order to
  leave are still open, so no command is shipped that could send: the
  execution authorization is not authenticated (any code running as the
  execution user can name a listed operator), and the execution component
  does not yet run as its own OS user. A send command waits for both. Until
  then the library is not a security boundary: code running as the
  execution user can call `send_prepared` with `AlpacaPaperBroker` and an
  authorization it builds itself.
- **Operator names are not authenticated either.** The `by=` operator of
  `cancel_intent`, `resolve_not_found` and `resolve_conflict` is checked
  against the policy list only, like the send authorization.
- **The credentials are not tied to the bound account.** The order client
  has no account endpoint, so it does not check that its keys belong to the
  policy's `account_id`. The entry checks compare the caller's account view
  with the binding; a command that sends must also check the keys' account.
- **The caller still builds the entry context.** The account view, quote
  and reconciliation passed to `prepare_entry` / `send_prepared` are not
  yet built from Alpaca by this component.
- **Order-level reconciliation only.** Positions are not attributed to
  intents here; the entry checks still need a complete, attributed
  reconciliation from the caller.
- **No stream.** Order updates come from REST lookups only. A trade-updates
  stream, if added, would only shorten the wait; REST stays the source of
  truth after any disconnect.
- **Fills are not exposure.** A partial fill keeps the whole reservation.
  Exits, protection of held shares and stop modes are 09c.
- **Paper is not live.** Paper fills say nothing about live slippage, queue
  position or dividend handling.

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

## Paper order trial (09b): NOT_RUN

The Paper account trial below has not been run. It needs an operator, a
Paper account and its keys, and it places real Paper orders, which is
outside the work allowed for this change. Run it by hand from a Python shell
as the execution user, in a fresh `HERMES_EXECUTION_DIR` with a Paper-only
policy, during regular hours, with a liquid symbol and a quantity of 1.

| # | Step | Expected |
|---|---|---|
| 1 | Prepare and send one limit buy far below the bid | SUBMITTED; broker order id stored; status `new`/`accepted` |
| 2 | `reconcile_intents` | unchanged; `orders_clean` true |
| 3 | `cancel_intent` | `cancel_accepted` event; status still SUBMITTED |
| 4 | `reconcile_intents` | CANCELED; reservation released |
| 5 | Send one limit buy at the ask; reconcile until it settles | FILLED (or PARTIALLY_FILLED, then FILLED); `filled_qty`, `filled_avg_price` |
| 6 | Disconnect the network after the POST leaves (or stop the process right after `SUBMITTING`); reconnect; reconcile | SUBMIT_UNKNOWN or SUBMITTING becomes SUBMITTED/FILLED by `client_order_id`; nothing is resent |
| 7 | Place one order in the Paper dashboard by hand; reconcile | reported in `foreign_open_orders`; not adopted |
| 8 | Close the Paper position by hand in the dashboard | no automated close exists in 09b |

Record for each step: time (New York), intent id, client order id, broker
order id, the ledger events, and the reconcile report. A Paper fill is not
evidence of live fill quality.

## Verification

09a: unit tests with a fake sender only. 09b: unit and fixture tests with a
fake broker and a fake HTTP transport (`runtime/tests/test_execution_lifecycle.py`,
`test_execution_alpaca_paper.py`, fixtures in `runtime/tests/fixtures/execution/`):
POST timeout and disconnect, 401/403/422/5xx answers, 404 lookups, lagging
404s, partial fills, cancel races, reconcile after a disconnect, unknown
broker orders, NOT_FOUND evidence, the schema 1 to 2 migration, and the
sealed session. Not run: any Alpaca call, Paper or live; any order; the
Paper order trial above; any model run.
