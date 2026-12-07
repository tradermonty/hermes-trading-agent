# HERMES-03b: time zone evidence (2026-12-06)

Evidence class (work order §9): isolated profile. Real Hermes Agent v0.17.0 (2026.6.19) with `HOME` and `HERMES_HOME` under a throwaway directory (`$SCRATCH`). No model run, no gateway, no scheduler tick, no external delivery. The production profile was not touched. What this does not show: an actual scheduler fire and model run; see `HERMES-03-scheduler-fire-check.md` (NOT_RUN).

## 1. Which zone Hermes stores `next_run_at` in

`profile install` from the branch, then `cron create "0 6 * * 1-5"` under three host zones, reading `next_run_at` from `cron/jobs.json`.

Profile `config.yaml` without a top-level `timezone` (state before this change):

```text
profile config timezone line: none
host TZ=Asia/Tokyo  schedule='0 6 * * 1-5'  next_run_at=2026-12-07T06:00:00+09:00
host TZ=America/New_York  schedule='0 6 * * 1-5'  next_run_at=2026-12-07T06:00:00-05:00
host TZ=America/Los_Angeles  schedule='0 6 * * 1-5'  next_run_at=2026-12-07T06:00:00-08:00
```

Same profile with `timezone: America/Los_Angeles` added:

```text
profile config timezone line: 41:timezone: America/Los_Angeles
host TZ=Asia/Tokyo  schedule='0 6 * * 1-5'  next_run_at=2026-12-07T06:00:00-08:00
host TZ=America/New_York  schedule='0 6 * * 1-5'  next_run_at=2026-12-07T06:00:00-08:00
host TZ=America/Los_Angeles  schedule='0 6 * * 1-5'  next_run_at=2026-12-07T06:00:00-08:00
```

## 2. Sync, migration, doctor, `.env` override

Script: install the branch as `tra-test` with host `TZ=Asia/Tokyo`; sync with the HERMES-03a script; run the HERMES-03b script (dry run, then apply twice); read `next_run_at`; remove the profile `timezone` to imitate a profile installed before this change, then `config set timezone`; runtime doctor; `market session` with no calendar; `HERMES_TIMEZONE` in the profile `.env`.

```text
host TZ=Asia/Tokyo; profile config: timezone: America/Los_Angeles
--- 1. sync with the HERMES-03a script (old presets file)
rc=0
# SUMMARY: create=4 update=0 adopt=0 noop=0 skip-create=0 skip-adopt=0 conflict=0
--- HERMES-03b dry-run against those jobs
rc=0
# ACTION: noop
# ACTION: noop
# ACTION: noop
# ACTION: noop
# SUMMARY: create=0 update=0 adopt=0 noop=4 skip-create=0 skip-adopt=0 conflict=0
stderr WARNING lines: 0
--- HERMES-03b apply, twice
rc=0
# SUMMARY: create=0 update=0 adopt=0 noop=4 skip-create=0 skip-adopt=0 conflict=0
rc=0
# SUMMARY: create=0 update=0 adopt=0 noop=4 skip-create=0 skip-adopt=0 conflict=0
--- 2. next_run_at of managed jobs (host TZ=Asia/Tokyo)
Pre-market routine           0 6 * * 1-5      next_run_at=2026-12-07T06:00:00-08:00
After-close review           15 13 * * 1-5    next_run_at=2026-12-07T13:15:00-08:00
Weekly portfolio review      0 9 * * 6        next_run_at=2026-12-12T09:00:00-08:00
Monthly performance review   0 9 1 * *        next_run_at=2027-01-01T09:00:00-08:00
--- 3. simulate a pre-03b profile: drop the top-level timezone
rc=0
WARNING: host timezone 'Asia/Tokyo' differs from preset schedule_timezone 'America/Los_Angeles' (different UTC offset).
         No HERMES_TIMEZONE and no profile timezone, so Hermes fires cron expressions in the host local timezone.
         Pin it with `<profile> config set timezone America/Los_Angeles` ($SCRATCH/iso03b/home/.hermes/profiles/tra-test/config.yaml has no top-level timezone), then restart the gateway: Hermes reads its zone once per process.
         See docs/03-hermes-compatibility-notes.md for context.
config set rc=0
profile config now: 24:timezone: America/Los_Angeles
rc=0 WARNING lines after config set: 0
--- 4. runtime doctor against the installed profile
doctor rc=0
OK time_zones - display America/Los_Angeles; market America/New_York [default]
NOT_CONFIGURED market_calendar - market calendar not configured (market.calendar.provider); market-session work is reported as degraded; a weekday schedule is not a session check
OK schedule_timezone - profile timezone America/Los_Angeles matches the presets; a gateway started before the last change keeps its old zone until restarted
--- 5. market session (no calendar configured)
at:            2026-11-26 06:00 PST (market date 2026-11-26, America/New_York)
status:        degraded (market calendar not configured (market.calendar.provider))
phase:         unknown
calendar:      none
before-open: processing session -, posture basis -; market session unverified (market calendar not configured (market.calendar.provider)); a weekday schedule alone does not establish a trading session
total jobs: 4
--- 6. HERMES_TIMEZONE in the profile .env vs the profile timezone (CLI process only; no gateway)
rc=0
WARNING: presets are written in schedule_timezone 'America/Los_Angeles', but
         `cron create` / `cron edit` store the next run in 'Asia/Tokyo' (HERMES_TIMEZONE in the profile .env); until the gateway recomputes it, a job may fire once at that time.
         Remove HERMES_TIMEZONE (profile .env, shell) or set it to America/Los_Angeles; run `<profile> config set timezone America/Los_Angeles`, then restart the gateway: Hermes reads its zone once per process. See docs/03-hermes-compatibility-notes.md.
probe job created with profile .env HERMES_TIMEZONE=Asia/Tokyo, host TZ=America/Los_Angeles: next_run_at = 2026-12-07T06:00:00+09:00
```

Notes:

- Step 1: jobs synced by HERMES-03a are `noop` under HERMES-03b (prompts, schedules and markers unchanged).
- Step 3: `config set timezone` wrote the key; the rewritten `config.yaml` kept the other top-level keys and lost its comments (0 comment lines afterwards).
- Step 6: in the CLI process (`cron create`), a `HERMES_TIMEZONE` in the profile `.env` wins over the profile `timezone` and the host: the job was stored at 06:00 `+09:00`. The gateway was not run; per `gateway/run.py` it copies the config `timezone` over `HERMES_TIMEZONE`, so the gateway would use Los Angeles; how it treats the next run stored in Tokyo was not observed. The script warns about the CLI side.
