# Request to claude-trading-skills: idempotent trader-memory-core lifecycle calls

Status: written for the CTS maintainers; not filed as an issue from the
Hermes work (HERMES-05b). Checked against CTS revision
`2c9bb61c85025dc02046e7c208605ab2264637df` (the pin in
`data/compatibility-lock.yaml`).

## What the pinned version offers

- `thesis_store.py open-position` and `trim` append one `status_history`
  entry per call. Neither takes an event or idempotency key.
  `open-position` refuses a second call only because the thesis is no
  longer `ENTRY_READY`; `trim` accepts the same fill twice as long as
  shares remain.
- `get` returns the thesis; nothing answers "was event X applied?".
- `register` is idempotent by origin fingerprint, which covers thesis
  creation only.
- No account binding or complete memory export (CTS #493).

## Why Hermes needs more

Hermes sends broker-confirmed fills to the lifecycle. A process can stop
after trader-memory-core saved the thesis and before Hermes recorded that.
Today Hermes reads the thesis back and compares it with a copy taken before
the call. That works when nobody else edits the thesis at the same time;
otherwise the result is `unknown` and a person has to decide. Hermes does
not retry such a call automatically.

## Requested contract

1. An optional `--event-id <string>` on `open-position`, `trim`, `close`
   (and the Python functions). The id is stored on the `status_history`
   entry the call appends.
2. A call whose `event-id` is already on the thesis does nothing and exits 0,
   printing the existing entry, provided the arguments match; different
   arguments with the same id exit non-zero without changing anything.
3. A read call, for example `get-event <thesis_id> <event_id>`, that prints
   the entry or exits with a distinct code when it is absent.
4. The id is kept through `rebuild-index`, `doctor` and schema validation,
   and old theses without ids stay valid.
5. For `open-position` on a thesis with an attached position-sizer
   position: a documented way to record a broker quantity different from
   the planned shares (today `shares_remaining` keeps the planned value and
   validation refuses the result).

## Inputs and expected outputs (examples)

| Call | Expected |
|---|---|
| `trim T --shares-sold 3 --price 14 --date 2026-12-03T15:00:00Z --event-id alpaca/paper/<acct>/<fill id>` (first time) | One entry with `event_id`; `shares_remaining` 10 → 7 |
| The same call again | Exit 0, no new entry, `shares_remaining` stays 7 |
| Same `event-id`, `--shares-sold 4` | Non-zero exit, thesis unchanged |
| `get-event T alpaca/paper/<acct>/<fill id>` | The entry, exit 0 |
| `get-event T unknown-id` | Distinct "not found" exit code |

## Failure conditions to cover

- Stop after the thesis file is replaced and before the index is saved: the
  retry must still find the event id on the thesis.
- Concurrent writers: the existing directory lock covers the check and the
  append together.

## What Hermes does until then

Read-back after a stop, `unknown` for anything that does not match, and a
manual `hermes-trading memory resolve`. Observation, recording and manual
review continue; only the automatic retry of an unknown result is withheld.
