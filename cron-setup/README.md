# Cron presets

Hermes cron jobs are enabled explicitly by the operator. Installing or updating the profile never creates, enables or changes a job; only running `bash cron-setup/create_cron_jobs.sh` does. Prompt files live in `prompts/`.

This directory is `cron-setup/`, not `cron/`: inside an installed profile, Hermes keeps its registered jobs in `cron/jobs.json` and run output in `cron/output/`, and `hermes profile update` replaces every directory the distribution ships. Shipping `cron/` deleted both on update until HERMES-03a.

## Source of truth

`data/schedule-presets.yaml` defines the four cron jobs: top-level `schedule_timezone` and `display_timezone`, plus a `version` / `name` / `schedule` / `prompt_file` / `skills` / `market_session` per preset (`market_session`: `before_open`, `after_close` or `none`, the New York session a preset depends on). The runtime (`cron-setup/create_cron_jobs.py`, invoked via the `bash cron-setup/create_cron_jobs.sh` wrapper) reads everything from that file — schedules and skill lists are no longer duplicated in the shell script. Bump a preset's `version` when you change what the job is for; prompt, schedule and skill changes are detected without it.

## Diff sync (HERMES-03a)

The script compares the presets with the jobs already registered and runs only the needed Hermes commands. Running it twice with the same settings changes nothing.

| Plan | When | Hermes command |
|---|---|---|
| `noop` | the managed job already matches | none |
| `update` | the managed job differs in name, schedule, skills or prompt | `cron edit <id>` |
| `adopt` | with `--adopt-legacy`: no managed job, and exactly one job from before HERMES-03a matches the preset by name or prompt first line, and it matches on both | `cron edit <id>` (same job id; prompt, schedule and skills replaced; pause state and delivery kept) |
| `skip-adopt` | as `adopt`, without `--adopt-legacy` | none; the plan says which job would be taken over; exit 3 because the preset is not synced |
| `create` | no job for the preset | `cron create` |
| `skip-create` | as `create`, with `--no-create` | none |
| `conflict` | two jobs carry the preset's marker; the marker names another profile; the managed prompt was edited by hand since the last sync (its body no longer matches `prompt_sha256`; `--overwrite-edited` replaces it); unmarked jobs match the preset by name or prompt first line but not uniquely and on both; a job contains the marker text but not as a valid last line (a hand edit moved it); or a job is marked for a preset slug no longer in the YAML and looks like this one (a renamed preset) | none; reported, exit 3; no second job is created |

- **Ownership.** A managed job's prompt ends with one line: `hermes-trading-agent managed job: package=hermes-trading-agent profile=<profile> preset=<slug> preset_version=<n> cts_revision=<CTS pin> prompt_sha256=<hash of the prompt body>`. The CTS revision comes from `data/compatibility-lock.yaml`, so moving the pin updates every managed job (by design: one preset change updates one job, a pin change updates all of them). Do not edit this line by hand. The line is part of the prompt the model reads at run time: a few dozen tokens per run, and a brief could in principle quote it. That is the price of keeping ownership with the job itself; Hermes has no other per-job field the CLI can set. A copy of this line pasted into one of your own jobs makes that job count as managed.
- **What is kept.** Jobs without the marker (your own jobs) are never changed. Updates keep the job's paused state and delivery target. `HERMES_CRON_DELIVER` sets the target for new jobs only; to change an existing job's target, use `<alias> cron edit <id> --deliver <target>`. The script never removes, pauses or resumes a job. A managed job whose preset was removed from the YAML is reported as `ORPHAN` and left alone. To replace a hand edit of a managed prompt, run `--only <preset> --overwrite-edited` so other presets are not overwritten.
- **Reading jobs.** `cron list` does not show prompts, so the script reads `<Hermes root>/profiles/<profile>/cron/jobs.json` (profile: the basename of `HERMES_PROFILE_CMD`; for the `default` profile, `<Hermes root>/cron/jobs.json`). The root is found the way Hermes finds it, so the default works both from an ordinary shell (`HERMES_HOME` unset or the root) and from a terminal inside the profile, where `HERMES_HOME` is the profile directory; see `docs/03-hermes-compatibility-notes.md`, "`HERMES_HOME` is the root or a profile directory". It refuses to run (exit 4) if that file's job ids differ from `<alias> cron list --all`, if the file or a managed job has a shape it does not know, or (apply) if the profile directory does not exist. Your own jobs may have other shapes (for example interval schedules); they are read leniently, never edited, and only used to avoid duplicates. An apply run holds a lock file, `.hermes-trading-agent-cron-sync.lock` in the profile directory, so two runs cannot both create the same job; the file stays after the run on purpose. For an apply run `--jobs-file` must be `<profile>/cron/jobs.json`. A job without a string name or prompt means the file format changed and stops the run. Use `--profile` / `--jobs-file` when the alias name and the profile name differ.
- **Leftover twins.** If an unmarked job looks like a preset that already has a managed job (same name or same prompt first line), the managed job is still synced and the twin is reported as `# WARNING` (stderr too, exit 0). It may run the routine twice; remove it by hand if it is a leftover.
- **Hermes version.** The sync relies on `cron edit`, `cron list --all` and `jobs.json` behavior verified on Hermes v0.17.0 (`docs/03-hermes-compatibility-notes.md`). On any other minor version an apply run refuses to write (exit 1) until you check that behavior and pass `--allow-unverified-hermes`. A dry run only notes it.
- **Failures.** If a Hermes call fails part way (exit 5), re-run the script. Jobs already synced carry the marker and are not created twice; an edit that failed is retried.
- **After a rollback.** An older release ships `cron/create_cron_jobs.sh`, which creates jobs without checking what exists. Do not run it after restoring `cron/jobs.json`; run this script after rolling forward, and resolve any `# WARNING` twins it reports.

Exit codes: 0 synced (possibly with `# WARNING` lines), 1 configuration error or unverified Hermes version, 2 PyYAML missing, 3 a preset left unsynced by a conflict or `skip-adopt` (other presets were synced), 4 jobs.json unreadable or inconsistent, the profile directory missing, or another sync running (nothing changed), 5 a Hermes call failed.

## Timezone semantics (IMPORTANT)

Three zones, kept apart since HERMES-03b:

- **Schedule.** The cron expressions in `data/schedule-presets.yaml` are written in `schedule_timezone` (`America/Los_Angeles`). Hermes v0.17.0 has **no per-job timezone flag**. The gateway, which fires jobs, evaluates cron expressions in the top-level `timezone` of the profile `config.yaml`, else `HERMES_TIMEZONE`, else the **host OS local timezone**; `cron create` / `cron edit`, which store the next run, check `HERMES_TIMEZONE` before `config.yaml` (Hermes source and isolated-home check, 2026-12-06, `docs/03-hermes-compatibility-notes.md`). The shipped `config.yaml` sets `timezone: America/Los_Angeles`, so a fresh install fires at Los Angeles times on any host. `hermes profile update` keeps an existing `config.yaml`: a profile installed earlier needs `trading-research-assistant config set timezone America/Los_Angeles` once, then a gateway restart (Hermes reads the zone once per process). The setting is Hermes' clock for everything, not only cron: the date given to the agent and cron output file names follow it.
- **Display.** `display_timezone` is the default report label (see below). It never changes when a job fires.
- **Market.** Sessions are New York sessions, decided by the runtime market calendar (`hermes-trading market session --target before-open|after-close`). Holidays, half days and DST come from the calendar, not from the weekday in the cron expression. Without a configured calendar the runtime reports `degraded`. The scheduled prompts do not call this command yet; `market_session` in the presets records which session each preset depends on for that later step.

Before syncing, the script works out both zones (the gateway's, and the one `cron create` stores the next run in; `HERMES_TIMEZONE` is read from the profile `.env` first, the way Hermes loads it, then from this environment) and warns on stderr when either is not `schedule_timezone`. A name Hermes cannot resolve counts as the host zone. With neither setting, the host IANA zone (`TZ`, then `/etc/localtime`) differs **by IANA name** (so `America/Phoenix` is still flagged against `America/Los_Angeles` in summer, when both are UTC-7) or cannot be resolved. The warning names the fix, including the gateway restart, and never blocks the sync. The script reads settings only; it cannot see the zone a running gateway started with. `HERMES_TRADING_TIMEZONE` is not part of this check. PyYAML is required at runtime (`python3 -m pip install pyyaml`).

A `data/schedule-presets.yaml` that still has the old single `timezone` key is refused with a message naming the two new keys.

### Report-label `{{TIMEZONE}}` expansion (separate from scheduler)

Scheduled prompts (`prompts/pre-market-routine.md`, `after-close-review.md`, `weekly-portfolio-review.md`, `monthly-performance-review.md`) contain a `Timezone label for the report: {{TIMEZONE}}.` line. At cron-create time the runtime expands `{{TIMEZONE}}` using this priority — **shell env `HERMES_TRADING_TIMEZONE` > `<repo-root>/.env` > `data/schedule-presets.yaml:display_timezone` > literal `America/Los_Angeles`** — so an operator can re-label reports to e.g. `Asia/Tokyo` without editing the prompt files.

This expansion path is intentionally separate from the scheduler comparison above: `HERMES_TRADING_TIMEZONE` only changes the report label, never when cron fires. Drop the override into the installed-profile `.env` for persistent behavior, or set it in the shell for an ad-hoc run. The runtime uses a Jinja-like `{{TIMEZONE}}` marker (not `${TIMEZONE}`) so the prompt body never carries a `$`-style env reference that could edge-case the Hermes threat scanner.

To run the presets in another zone, change `schedule_timezone` and the cron expressions together, and set the profile `timezone` to the same zone.

## Default schedules

| Job | Schedule | Intended local time (America/Los_Angeles) |
|---|---:|---|
| Pre-market routine | `0 6 * * 1-5` | Weekdays 06:00 |
| After-close review | `15 13 * * 1-5` | Weekdays 13:15 |
| Weekly portfolio review | `0 9 * * 6` | Saturday 09:00 |
| Monthly performance review | `0 9 1 * *` | First day of month 09:00 |

## Enable

Look at the plan first. `--dry-run` reads the registered jobs and changes nothing:

```bash
export HERMES_PROFILE_CMD=trading-research-assistant
export HERMES_CRON_DELIVER=local   # for new jobs: or telegram / discord / slack / origin
bash cron-setup/create_cron_jobs.sh --dry-run
```

Then apply it:

```bash
bash cron-setup/create_cron_jobs.sh
```

Jobs registered by the script before HERMES-03a show up as `skip-adopt`. When the plan names the jobs you expect, take them over in place (same job ids, pause state and delivery kept):

```bash
bash cron-setup/create_cron_jobs.sh --adopt-legacy
```

To update the jobs you already have without adding the presets you do not use, add `--no-create`. To touch one preset only, add `--only <preset slug>` (repeatable).

For isolated smoke testing, override `HERMES_PROFILE_CMD` to a test alias (e.g. `trading-research-test-tmp`) — see `docs/07-testing-acceptance-criteria.md`.

Preview the commands with no Hermes profile at all (plans against an empty job list):

```bash
HERMES_PROFILE_CMD=true python3 cron-setup/create_cron_jobs.py --dry-run
```

## Verify (dogfood without waiting for the schedule)

`chat -q '/pre-market-routine'` exits 0 in v0.14.0 but returns only a `session_id`, so it is **not** sufficient for end-to-end dogfood. Use `cron run` + `cron tick` instead:

```bash
trading-research-assistant cron list
# Pick a job_id (12-char hex) from the output, then:
trading-research-assistant cron run <job_id> --accept-hooks
trading-research-assistant cron tick --accept-hooks
# Inspect the generated brief:
ls ~/.hermes/profiles/trading-research-assistant/cron/output/<job_id>/
```

## Automatic firing requires the gateway

`cron create` (run by `cron-setup/create_cron_jobs.sh`) registers jobs as `active`, but **they do not fire automatically until the gateway is running**. After enabling, you will see:

```
⚠ Gateway is not running — jobs won't fire automatically.
```

Choose one of:

```bash
# A) Run the gateway as a managed background service (recommended for prod use).
trading-research-assistant gateway install
trading-research-assistant gateway start

# B) Run the gateway in the foreground (useful for local testing).
trading-research-assistant gateway run

# C) Manual-only mode — pause every job, run them only via `cron run`.
for jid in $(trading-research-assistant cron list | awk '/^  [a-f0-9]{12}/ {print $1}'); do
  trading-research-assistant cron pause "$jid"
done
```

## Notes

- Delivery defaults to `local` for safety.
- Prompts are stored under `prompts/` to avoid fragile shell quoting and to let `tests/test_output_safety.py` lint them.
- Hermes' cron submission runs each prompt through a threat scanner; prompts with conditional+negation+"do not fabricate" semantics can match the `deception_hide` pattern and be rejected. Keep prompts in **positive** form and put hard prohibitions in `SOUL.md` instead. See `docs/03-hermes-compatibility-notes.md`.
- If Hermes CLI syntax changes, update `cron-setup/create_cron_jobs.py` (the body, not the shell wrapper) and `docs/03-hermes-compatibility-notes.md`.
- Tests in `tests/test_schedule_drift.py` guard the preset-vs-runtime contract: schedule values, skill names, and the host-TZ warning matrix.
