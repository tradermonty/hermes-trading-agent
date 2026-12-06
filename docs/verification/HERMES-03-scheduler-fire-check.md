# HERMES-03: scheduler fire check (procedure and record)

**Status: NOT_RUN.** This check runs a model, which the HERMES-03b work was not allowed to do. Run it by hand with the steps below and fill in the record. Do not mark it done from a manual `cron run`, from a dry run, or from the fixture tests.

Work order §6 HERMES-03 acceptance: in an isolated profile, observe one scheduler fire caused by the scheduled time arriving, and record the scheduled time, the actual fire time, the model response and the local output time. Report generation, model execution, local delivery and production delivery separately. Leave no test job behind.

## What is already verified, and what is not

| Evidence | Status | Where |
|---|---|---|
| `cron create` stores `next_run_at` in the profile `timezone` when `HERMES_TIMEZONE` is unset (CLI process). The gateway's order (config first) is from source reading only | Verified 2026-12-06, isolated `HERMES_HOME`, `cron create` + `jobs.json` `next_run_at`, no model | `2026-12-06-hermes-03b-timezone-evidence.md`; `docs/03-hermes-compatibility-notes.md` "Cron timezone interpretation" |
| Preset fire times land before the open / after the close in New York, across DST, holidays and half days | Fixture tests only | `runtime/tests/test_schedule_market_alignment.py` |
| A scheduled fire actually happens at the expected wall-clock time | **NOT_RUN** | this document |
| The model run succeeds from that fire | **NOT_RUN** | this document |
| Local delivery writes the output | **NOT_RUN** | this document |
| Production delivery (Telegram, Discord, …) | **NOT_RUN**, separate item | this document, section 5 |

## Preconditions

- Hermes v0.17.0 (`hermes --version`). The sync script refuses other versions for apply runs.
- An isolated home: `HOME` and `HERMES_HOME` under a throwaway directory. Never the production profile `trading-research-assistant`.
- A model and provider the operator already pays for, set in the isolated profile. Do not switch to another billed provider for this check.
- The gateway must run for cron jobs to fire (see `docs/03` "Cron jobs require the gateway to fire automatically").

## 1. Prepare an isolated profile

```bash
export T=$(mktemp -d)
export HOME="$T/home" HERMES_HOME="$T/home/.hermes"
unset HERMES_TIMEZONE
hermes profile install /path/to/this/checkout --name tra-firecheck -y
grep '^timezone:' "$HERMES_HOME/profiles/tra-firecheck/config.yaml"   # expect: timezone: America/Los_Angeles
hermes -p tra-firecheck config set model <model>
hermes -p tra-firecheck config set provider <provider>
# Provider credentials: put the provider key in "$HERMES_HOME/profiles/tra-firecheck/.env"
# (or run `hermes -p tra-firecheck auth ...` if the provider uses a login). This home is
# isolated, so nothing from the real ~/.hermes is visible. Never put broker keys here.
```

## 2. Create one single-run test job a few minutes ahead

Pick a time 5–10 minutes ahead in `America/Los_Angeles` and write it as a cron expression with `--repeat 1`, so the job runs once and is not left scheduled.

```bash
TZ=America/Los_Angeles date '+%Y-%m-%d %H:%M %Z'      # now
hermes -p tra-firecheck cron create "<MM> <HH> * * *" \
  "Fire check. Reply with one line: FIRECHECK and the current time with timezone." \
  --name "HERMES-03 fire check" --deliver local --repeat 1
hermes -p tra-firecheck cron list --all                # note the job id and next run
```

Record `next_run_at` from `$HERMES_HOME/profiles/tra-firecheck/cron/jobs.json`.

## 3. Run the gateway and wait

```bash
hermes -p tra-firecheck gateway run     # foreground; stop it after the fire
```

Do not call `cron run`. That is a manual run and does not count.

## 4. Collect evidence

```bash
hermes -p tra-firecheck cron list --all
ls -l --time-style=full-iso "$HERMES_HOME/profiles/tra-firecheck/cron/output/<job_id>/"   # GNU ls; on macOS: stat -f '%Sm %N' -t '%Y-%m-%dT%H:%M:%S%z' ...
```

Read the output file for the model response. Then remove the job if it is still listed, stop the gateway and delete `$T`.

## 5. Production delivery (separate item)

Production delivery means a delivery target other than `local` in the real profile, observed on a real next-business-day fire. It is not part of the isolated check. Record it only after observing it; do not mark a future fire as done.

## Record

Fill in one block per attempt. A step that was not attempted is `NOT_RUN`; a step that was attempted and failed is `FAIL` with the error.

```text
Date of check (America/Los_Angeles):
Operator:
Hermes version:
Host TZ / HERMES_TIMEZONE (shell and profile .env) / profile timezone:
Zone the gateway fired in (from last_run_at offset):
Isolated HERMES_HOME:
Model / provider:

1. Generation (job created with expected next_run_at)   : PASS | FAIL | NOT_RUN
   cron expression:
   next_run_at (jobs.json):
2. Scheduler fire at the scheduled time (no cron run)    : PASS | FAIL | NOT_RUN
   scheduled time:
   actual fire time (last_run_at / log):
   latency:
3. Model execution                                       : PASS | FAIL | NOT_RUN
   response (first line):
   error, if any:
4. Local delivery                                        : PASS | FAIL | NOT_RUN
   output path:
   output mtime:
5. Production delivery (real profile, separate)          : PASS | FAIL | NOT_RUN
   target:
   observed at:
Test job removed afterwards                               : yes | no
```

### Attempts

- 2026-12-06 (HERMES-03b): NOT_RUN. Model execution is outside what this change was allowed to do. Generation-level behaviour (the zone Hermes uses for `next_run_at`) was checked without a model; see the table above.
