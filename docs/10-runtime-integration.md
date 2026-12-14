# Runtime integration (HERMES-02a)

The profile (`SOUL.md`, bundles, prompts, cron presets) stays a Hermes
Profile Distribution. Code that has to run on its own (broker adapter, run
records, doctor, later the VCP watcher) lives in a separate Python package in
the same repository: `runtime/`, published as `hermes-trading-runtime`.

This page records the decisions for distribution, Python version, state
location, doctor, and upgrade/rollback (HERMES-02a), and the broker settings
and credential boundary (HERMES-02b, last section).

## Layout

| Path | Content |
|---|---|
| `runtime/pyproject.toml` | Package metadata, `hermes-trading` entry point, `alpaca` and `dev` extras |
| `runtime/src/hermes_trading_runtime/` | `paths` (state/ticket dirs), `state` (layout), `cts` (CTS index and lock reader), `doctor`, `example`, `cli`; `store`, `ingest`, `store_cli` (HERMES-05a) |
| `runtime/tests/` | Runtime unit and CLI tests |
| `data/compatibility-lock.yaml` | Adds a `runtime:` section (package, version, requires_python, path) next to the CTS pin |
| `scripts/check_runtime_wheel.sh` | Distribute → build wheel → clean venv → run outside the checkout → reinstall/uninstall check |
| `tests/test_runtime_distribution.py` | Manifest, lock and update-boundary checks on the profile side |

## Distribution decision

`runtime/` is listed in `distribution_owned`, so `hermes profile install` and
`hermes profile update` copy the runtime source into the profile. The package
is then installed from that copy:

```bash
PROFILE=~/.hermes/profiles/trading-research-assistant
python3.11 -m venv ~/trading-research/venv
~/trading-research/venv/bin/pip install "$PROFILE/runtime"            # key-free
~/trading-research/venv/bin/pip install "$PROFILE/runtime[alpaca]"    # adds the broker SDK (adapter: HERMES-04a)
~/trading-research/venv/bin/hermes-trading doctor --profile-root "$PROFILE"
```

The version a profile expects is `runtime.version` in
`data/compatibility-lock.yaml`. `doctor --profile-root` reports `ERROR` when
the installed runtime version differs from it. It compares version numbers
only: if an update changes `runtime/` without bumping the version, doctor
still says `OK` while the installed copy is stale. So reinstall the runtime
after every `hermes profile update`, and bump the version in the same PR as
any `runtime/` change. No wheel is published to an index; the source in the
profile is the pinned artifact.

`--profile-root` can also be given as `HERMES_TRADING_PROFILE_ROOT`. Without
either, `profile_lock` is `NOT_CONFIGURED` and versions are not compared.

Set `HERMES_TRADING_STATE_DIR` in the shell that runs `hermes-trading` if
you do not want the default. Since HERMES-02b the shipped `config.yaml` also
passes `HERMES_TRADING_STATE_DIR` and `HERMES_TRADING_CONFIG` through from the
profile `.env`. An existing profile keeps its `config.yaml` on
`profile update`, so that change needs a manual edit (see the migration
below).

The venv path above is a suggestion. Keep it outside the profile directory:
Hermes removes and replaces every distributed top-level directory on update,
so a venv inside `runtime/` would be deleted.

## Python version

One floor everywhere: **Python >=3.11**.

- `runtime/pyproject.toml`: `requires-python = ">=3.11"`.
- Root `pyproject.toml` was `>=3.10`; it is now `>=3.11`. It only installs
  dev tooling (`packages = []`), CI never ran 3.10, and the new profile-side
  test uses `tomllib` (3.11+). Scripts may still run on 3.10, but that is not
  tested or supported.
- CI: the `validate` job runs 3.11; the `runtime` job runs 3.11 and 3.13.
- `tests/test_runtime_distribution.py` fails if the root floor, the runtime
  floor and the lowest CI version disagree.

## State directory

| Setting | Default | Holds | Written by |
|---|---|---|---|
| `HERMES_TRADING_STATE_DIR` (new) | `${HOME}/trading-research/state` | `runs/` (run DB, HERMES-05a), `raw/` (captures, HERMES-04a), `jobs/` (managed job registry, HERMES-03a), `outbox/`, `examples/`, `layout.json` | runtime |
| `HERMES_TRADE_TICKET_DIR` (TICKET-010) | `${HOME}/trading-research/tickets` | operator-saved `*.ticket.yaml` | operator today; runtime from HERMES-05a |

Rules:

- Both default under `${HOME}/trading-research/` and neither is derived from
  the other. Setting `HERMES_TRADING_STATE_DIR` never moves existing tickets.
- The runtime expands `${HOME}`, `$VAR` and `~` itself and rejects a relative
  path or an unset variable instead of guessing.
- The state dir and the ticket dir must be outside the Hermes home
  (`$HERMES_HOME`, else `~/.hermes`) and outside `--profile-root` /
  `HERMES_TRADING_PROFILE_ROOT`. `doctor` reports `ERROR` if either is inside
  one of them or contains one; `state init` and `example --save` refuse with
  exit code 2 before creating anything. A ticket dir path that is a file is
  also an `ERROR`.
- `hermes-trading state init` creates missing directories with mode 0700 and
  writes `layout.json` only if absent. It never rewrites, chmods or deletes
  existing files or directories. `doctor` only probes writability with a
  temp file it removes, and creates nothing.

## doctor

`hermes-trading doctor` reads local files only. It does not read broker
credentials and opens no network connection unless `--network` is given, and
then only for configured connections. The Alpaca adapter (HERMES-04a) adds no
doctor probe: doctor never reads broker keys, and captures run as the broker user.

| Status | Meaning | Exit code |
|---|---|---|
| `OK` | available | 0 |
| `WARN` | works, but differs from the tested setup (CTS revision ≠ pin, or CTS is not a git checkout so the pin cannot be compared; running from source, not installed) | 0 (`--strict` turns the CTS cases into `ERROR`) |
| `NOT_CONFIGURED` | not set up; optional unless you need it | 0 |
| `UPSTREAM_PENDING` | the required CTS skill is not in the CTS index (e.g. `vcp-intraday-entry` at the pinned revision) | 0 |
| `CONNECTION_FAILED` | configured, but the connection check failed | 1 |
| `ERROR` | local problem: Python too old, state not writable or inside the Hermes home/profile, ticket dir inside it or a file, CTS path without a valid `skills-index.yaml`, unreadable or malformed lock, runtime ≠ lock | 1 |

Checks: `python`, `install`, `profile_lock`, `state_dir`, `ticket_dir`,
`cts`, one `capability:*` per capability, and `network`. Each capability is
judged on its own: a missing optional CTS skill marks that capability
`UPSTREAM_PENDING` and leaves the others usable. `--json` prints the same
result for scripts.

A passing doctor does not authorize order execution. Execution needs its own
setting and permission (HERMES-02b, HERMES-09).

`hermes-trading example` runs a key-free journal summary over five fictional
trades (`SYN-*`), labelled `SYNTHETIC EXAMPLE`. `--save` writes it under
`<state dir>/examples/`.

## Upgrade and rollback

What each step touches:

| Step | Touches | Leaves alone |
|---|---|---|
| `hermes profile update` | every top-level entry the repo ships (including `runtime/`, `cron-setup/`, `data/`); `config.yaml` is kept. Since HERMES-03a the repo no longer ships `cron/`, so Hermes' `cron/jobs.json` and `cron/output/` stay | `.env`, `auth.json`, `memories/`, `sessions/`, `state.db` and the other Hermes user-owned names; the runtime state dir and ticket dir (outside the profile) |
| `pip install` (upgrade or downgrade), `pip uninstall` of the runtime | the venv's site-packages | state dir, ticket dir, profile files |
| `hermes-trading state init` | creates missing state dirs and `layout.json` | every existing file |

How each row is verified:

- pip rows: `scripts/check_runtime_wheel.sh` (CI job `runtime`). It builds a
  second wheel with a higher version, then upgrades, downgrades, uninstalls
  and reinstalls, running `state init` after each step. The run DB, job
  registry, example output and ticket must hash identically. After the
  upgrade, doctor must fail on `profile_lock`.
- `hermes profile update` row: not automated, because CI has no Hermes.
  Checked by hand on 2026-12-06 with Hermes v0.17.0 in an isolated
  `HOME`/`HERMES_HOME`: install, `state init`, write a run DB and `.env`,
  `profile update`. Both were unchanged and doctor stayed `OK`. The behavior
  comes from Hermes' `USER_OWNED_EXCLUDE` list. `tests/test_runtime_distribution.py`
  carries a copy of that list. The copy will not notice if Hermes changes it.

Rollback to an earlier release:

1. Back up `cron/jobs.json` and `cron/output/` (next section). A release
   older than HERMES-03a ships `cron/`, so rolling back to it replaces the
   profile's `cron/` and deletes both.
2. `hermes profile update` re-pulls the source recorded at install time.
   - Installed from a local directory: `git checkout <previous tag>` in that
     directory, then `hermes profile update trading-research-assistant -y`.
   - Installed from a GitHub URL: update always takes the default branch.
     Clone the repo, check out the tag, and install from that directory.
     This needs `hermes profile install <dir> --name trading-research-assistant --force`.
     `--force` replaces `config.yaml`, so save your copy first and put it back afterwards.
3. Restore the cron backup.
4. Reinstall the runtime: `pip install --force-reinstall "$PROFILE/runtime"`.
5. `hermes-trading doctor --profile-root "$PROFILE"`: `profile_lock` must be `OK`.

### Fixed in HERMES-03a: profile update deleted `cron/jobs.json` and `cron/output/`

Hermes v0.17.0 `profile update` removes each top-level directory the
distribution ships and copies the new one in its place. Up to HERMES-02b the
repo shipped `cron/`, and Hermes stores registered jobs in `cron/jobs.json`
and run output in `cron/output/`, so an update deleted them.

HERMES-03a moved the setup scripts to `cron-setup/`, so the repo no longer
has a top-level `cron/` (it is also gone from `distribution_owned`). Checked
on 2026-12-06 with Hermes v0.17.0 in an isolated `HOME`/`HERMES_HOME`: a
profile installed from the old layout kept `cron/jobs.json` and `cron/output/`
when updated to the new layout, and again on a second update. Update copies
the new source's top-level entries, so the first update from 0.1.x is
already safe. The old `cron/README.md`, `cron/create_cron_jobs.py`
and `cron/create_cron_jobs.sh` copies stay in the profile's `cron/` after that
update. They are unused; run `cron-setup/` instead. You may delete those
three files, but never `cron/jobs.json` or `cron/output/`.

`tests/test_runtime_distribution.py::test_no_tracked_dir_shadows_hermes_runtime_writes`
keeps a top-level `cron/` out of the repo.

Rolling back to a release older than HERMES-03a still deletes them. Back up
first:

```bash
PROFILE=~/.hermes/profiles/trading-research-assistant
BACKUP=~/trading-research/backup/cron-$(date +%Y%m%d%H%M%S)
mkdir -p "$BACKUP"
cp -p "$PROFILE/cron/jobs.json" "$BACKUP/" 2>/dev/null || true
cp -Rp "$PROFILE/cron/output" "$BACKUP/" 2>/dev/null || true
# ... roll back (steps above) ...
[ -f "$BACKUP/jobs.json" ] && cp -p "$BACKUP/jobs.json" "$PROFILE/cron/jobs.json"
[ -d "$BACKUP/output" ] && cp -Rp "$BACKUP/output" "$PROFILE/cron/"
hermes -p trading-research-assistant cron list --all   # confirm the jobs are back
```

Stop the gateway while restoring, so no job fires against a half-restored
`jobs.json`. After restoring, do not run the older release's
`cron/create_cron_jobs.sh`: it creates jobs without checking what exists. When
you roll forward again, run `cron-setup/create_cron_jobs.sh --dry-run` and
resolve any `conflict` or `# WARNING` lines before applying.

## Not in HERMES-02a / 02b

- Detecting a stale install when `runtime/` changed without a version bump
  (for example a content hash in the lock), and a doctor check that
  `layout.json` matches the code's layout version: later runtime PRs.
- Broker adapter: HERMES-04a (see "Alpaca account observation" below).
- Run DB schema and ticket writes: HERMES-05a.

## Broker settings and the credential boundary (HERMES-02b)

### Settings

Broker mode lives in a runtime config file, not in the profile `.env`:
`HERMES_TRADING_CONFIG`, default `${HOME}/trading-research/config.yaml`
(outside the profile, so `profile update` never touches it).

```yaml
broker:
  provider: alpaca            # required; only alpaca
  environment: paper          # required; paper | live
  access: read                # required; read | execute
  account_alias: alpaca-paper-main   # optional label
  endpoint: https://paper-api.alpaca.markets   # optional; must match environment
  credentials_file: /srv/hermes-broker/alpaca.env   # optional; see below
execution:
  enabled: false              # optional; YAML boolean, default false
```

Rules (`runtime/src/hermes_trading_runtime/broker_config.py`):

| Case | Result |
|---|---|
| No file at the default path | `alpaca`, `paper`, `read`, execution disabled |
| `HERMES_TRADING_CONFIG` set but the file is missing | error |
| File present without `provider`, `environment` or `access` | error (explicit values are required once you write a file) |
| Value not exactly one of the allowed words (`Paper`, `pape`, `true`, empty) | error |
| Unknown key inside `broker` / `execution` (`enviroment:`), or an unknown top-level section | error |
| The same key twice in one mapping | error (YAML would keep the last one silently) |
| Top-level `strategies`, `market_data`, `delivery`, `market`, `display` | accepted and not validated here; reserved for later runtime versions so one file serves every version (work order section 8) |
| The config path exists but is a directory or other non-file | error |
| `endpoint`, or `APCA_API_BASE_URL` / `ALPACA_BASE_URL` in the environment or the profile `.env`, not equal to the trading endpoint of `environment` | error |
| `access: execute` with execution disabled | error (contradiction) |
| `execution.enabled: true` | error: no execution component in this runtime (HERMES-09) |
| `environment: live`, `access: read` | accepted; read-only live observation is a separate decision from execution |

`environment` and `access` are validated separately: `live` does not imply
`execute`, and `execute` is never derived from anything else.

Legacy `ALPACA_PAPER` is read only to migrate. `true` / `false` (any case)
map to `paper` / `live`; any other value is an error. Without a config file it
is used with a `WARN`. With a config file it must agree with
`broker.environment` (then `WARN`: remove it) or the settings are refused.
With `--profile-root`, `ALPACA_PAPER` and the endpoint variables are also read
from the profile `.env`, because the shipped profile no longer passes them
through; a value in the shell that disagrees with the profile `.env` is
refused.

The runtime config is owned by the research user, so the agent can edit it.
Treat it as the research side's statement of intent, not as an authority:
doctor's `credential_boundary` checks the file named there, not the file the
adapter will use. In HERMES-04a the adapter reads the same runtime config,
resolved for the user that runs `hermes-trading alpaca capture` (the broker
user); a separate adapter-owned config is not implemented.

### Credential boundary

Every Alpaca key pair can place orders. "Read" is a property of how the
runtime uses a key, not of the key. So the research agent (Hermes, its
shell, its profile files) must not be able to read any Alpaca key.

The boundary is an operating-system one:

1. Broker keys are not in the profile `.env` and not in
   `terminal.env_passthrough`. The shipped `config.yaml` and `.env.EXAMPLE`
   no longer list them, and `mcp.example.json` no longer carries the
   placeholder Alpaca MCP entry that passed them to a child process. The
   working connection path is the read-only adapter (HERMES-04a), run as the
   broker user.
2. The keys sit in `broker.credentials_file`, owned by a separate OS user
   (the broker adapter's user), mode `0600`. A directory the research user
   cannot traverse is recommended, not required.
3. `hermes-trading doctor`, run as the research user, checks it with the real
   uid and real permissions: it fails if the process runs as root, if any
   component of the path is a symlink, if any directory on the path is owned
   by the research user or writable by it without the sticky bit (it could
   swap the file), if the path is not a regular file, if the research user
   owns the file (it could `chmod` it back), or if `open()` succeeds. When a
   directory owned by another user blocks access, the file's existence cannot
   be verified from the research side and doctor says so. A separate process
   is not accepted as isolation.

Setup on Linux (NOT_RUN on a real host in HERMES-02b; CI runs the same steps
in a throwaway runner):

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin hermes-broker
sudo install -d -o hermes-broker -g hermes-broker -m 0700 /srv/hermes-broker
sudo -u hermes-broker sh -c 'umask 077; cat > /srv/hermes-broker/alpaca.env'   # paste keys, Ctrl-D
# then in ~/trading-research/config.yaml: broker.credentials_file: /srv/hermes-broker/alpaca.env
hermes-trading doctor --profile-root ~/.hermes/profiles/trading-research-assistant
#   credential_boundary  OK  ... not readable by uid <you>
```

On macOS create the user with `sysadminctl -addUser hermes-broker` (or System
Settings). macOS does not create a matching group, so use
`install -d -o hermes-broker -g staff -m 0700 ...` (mode 0700 keeps `staff`
out) and the same file mode. The research user must not be an admin
that can `sudo` without a password if you want the boundary to hold against
the agent's shell; doctor cannot detect sudo rights, so state this in your
own setup notes.

Only `hermes-trading alpaca capture` (HERMES-04a), run as the broker user,
reads the credentials file. With
the keys removed from the research side, CTS skills that read Alpaca keys
directly (for example `portfolio-manager`) run in their documented degraded
mode (CSV or saved snapshot).

Doctor checks added in runtime 0.2.0:

| Check | OK | ERROR |
|---|---|---|
| `broker_config` | settings valid (`WARN` while a legacy `ALPACA_PAPER` is in use) | invalid or contradicting settings |
| `credential_exposure` | no broker key names in the environment or `$HERMES_HOME/.env` (default `~/.hermes/.env`); only with `--profile-root` also none in the profile `.env`, `terminal.env_passthrough` or any `env` mapping of `config.yaml` (for example `mcp_servers.<name>.env`) | names of the variables found; values are only tested for emptiness and never reported. `WARN` when the profile `config.yaml` cannot be parsed |
| `credential_boundary` | regular file, other owner, not readable; or not inspectable because a directory owned by another user blocks it (`NOT_CONFIGURED` when unset or missing) | root, symlink on the path, a directory on the path owned by or writable by the research user, not a regular file, owned by the research user, or readable. `NOT_CONFIGURED` with "skipped" when `broker_config` is invalid |

### Migration from 0.1.x

Before updating, back up the profile files you are about to edit (and
`cron/jobs.json`, see above). Back up `.env` **without** the broker keys: a
full copy would leave order-capable keys in a file the research user can
read, where doctor does not look.

```bash
PROFILE=~/.hermes/profiles/trading-research-assistant
BACKUP=~/trading-research/backup/02b-$(date +%Y%m%d%H%M%S)
mkdir -p "$BACKUP" && cp -p "$PROFILE/config.yaml" "$BACKUP/"
grep -Ev '^[[:space:]]*(export[[:space:]]+)?(ALPACA|APCA)_' "$PROFILE/.env" > "$BACKUP/.env.without-broker-keys"
```

Copy the keys themselves straight into the broker user's credentials file
(step 3), not into the backup.

1. Update the profile and reinstall the runtime (see "Distribution decision").
2. Write `~/trading-research/config.yaml` with `broker.environment` matching
   your old `ALPACA_PAPER` (`true` → `paper`, `false` → `live`) and
   `access: read`.
3. If you use Alpaca keys, move them into the credentials file of the
   broker user (Linux setup above) and set `broker.credentials_file`.
4. Edit the profile: `profile update` keeps the old `config.yaml` unless
   `--force-config` is given (checked in the Hermes source,
   `hermes_cli/profile_distribution.py`), so edit it by hand:
   - remove `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` and `ALPACA_PAPER` from
     `terminal.env_passthrough`, and add `HERMES_TRADING_STATE_DIR` and
     `HERMES_TRADING_CONFIG`;
   - remove any Alpaca entry under `mcp_servers` (`hermes mcp add --env`
     writes literal key values there).
   Then delete every `ALPACA_*` and `APCA_*` line from the profile `.env` and
   from `~/.hermes/.env`, and any `export` of them in your shell startup files.
5. Run `hermes-trading doctor --profile-root "$PROFILE"`. `credential_exposure`
   must be `OK`; `broker_config` must be `OK` (not `WARN`).

Doctor reports `ERROR` until steps 3–4 are done: that is intended, the old
layout lets the agent read order-capable keys.

### Rollback

- Runtime: reinstall the previous version from the previous profile release
  (`pip install "<old profile>/runtime"`). 0.2.0 writes nothing to state; the
  run DB, tickets, examples and `config.yaml` are left as they are, and 0.1.0
  ignores `HERMES_TRADING_CONFIG`.
- Profile files: restore `config.yaml` from `$BACKUP`, and the non-key
  lines of `.env` from `$BACKUP/.env.without-broker-keys`. The old
  `config.yaml` passes Alpaca keys through again; re-adding the keys to the
  profile `.env` would let the research agent read them, so do that only if
  you have to, and keep the credentials file in place.
- The config file and the credentials file are outside the profile and are
  never touched by `profile update` or by a runtime reinstall.

## Time zones and the market calendar (HERMES-03b)

Three zones, kept apart:

| Zone | Setting | Default | Changes |
|---|---|---|---|
| Market | `market.timezone` (may only restate the default) | `America/New_York` | Session dates, open and close, holidays, half days |
| Display | `display.timezone` | `America/Los_Angeles` | How the runtime shows times. Never a schedule or a session |
| Schedule | `schedule_timezone` in `data/schedule-presets.yaml`, pinned for Hermes by top-level `timezone` in the profile `config.yaml` | `America/Los_Angeles` | When cron jobs fire; Hermes also uses it for the agent's date and cron output names |

Market and display live in the runtime config file (`HERMES_TRADING_CONFIG`):

```yaml
broker:
  provider: alpaca
  environment: paper
  access: read
market:
  timezone: America/New_York
  calendar:
    provider: none        # none | fixture | alpaca
    # fixture: /path/to/calendar.yaml   (provider: fixture only)
display:
  timezone: America/Los_Angeles
```

Unknown keys, a market zone other than New York, an unknown display zone, an unknown provider, and `provider: fixture` without `fixture` are errors.

### Calendar provider contract

A provider answers `sessions(start, end)` with the range it vouches for and the trading sessions inside it (`date`, `open`, `close`, timezone-aware). A date inside the range without a session is a closed day; a date outside it is unknown. Open and close must fall on the session's New York date, open before close, one session per date. The shape follows Alpaca `GET /v2/calendar`. Providers never fetch: the Alpaca provider reads saved captures.

- `none` (default): no calendar. Market-dependent results are `degraded`.
- `fixture`: a YAML file in the same shape (see `runtime/tests/fixtures/us_equity_calendar_2026.yaml`). For tests and offline checks; doctor reports it as `WARN`, not a live calendar.
- `alpaca`: the calendar saved by `hermes-trading alpaca capture` (the `calendar` operation), read without credentials or network. `market.calendar.capture` selects a capture id under `$HERMES_TRADING_STATE_DIR/raw/alpaca/captures/` or an absolute directory; by default the newest capture whose calendar was read completely is used, and an older complete capture when only that one covers the dates asked about (a late run). Coverage is the `start`..`end` requested from Alpaca, so a date in that range with no row is a confirmed closure; open and close come from the capture, including early closes. An incomplete calendar read, a page that does not match the manifest hash, unparsable or out-of-range rows, and duplicate or conflicting rows for one date are rejected, and results are `degraded` with the reason. Doctor shows the capture id, capture time, environment and coverage, and warns when today's lookups (seven days each side) fall outside it. A capture requests today minus 14 to plus 30 days (UTC), so capture again at least every three weeks; captures taken before #26 reach only 7 days back.

A provider that fails, breaks the contract, or does not cover the dates asked about gives `degraded`, never a guess from the weekday.

Nothing in the scheduled jobs calls this yet: the prompts still judge the session themselves. Wiring the prompts to `hermes-trading market session` (and treating `degraded` as degraded mode there) is a later step, after the Alpaca calendar arrives with HERMES-04a.

### `hermes-trading market session`

```bash
hermes-trading market session                                  # now
hermes-trading market session --at 2026-11-26T06:00:00-08:00 --target before-open --json
```

It shows the New York market date, the phase (`pre_open`, `open`, `after_close`, `closed_day`, or `unknown` when degraded), today's open and close with any early close, the last completed close and the next session, in the display zone. With `--target`:

- `before-open` (the pre-market preset): the session it prepares for, today's or on a closed day the next one, and the posture basis, the latest completed close.
- `after-close` (the after-close preset): today's session once it has closed. On a closed day or before the close there is no session to review, and the latest completed close is the basis.

`--at` needs a UTC offset. For a scheduled job, pass the time it was scheduled for, not the time it ran: Hermes runs a missed job once, late, and a Friday after-close review that runs on Saturday would otherwise find no session to review. The exit code is 0 also when the result is degraded: read `status`. Exit 2 means invalid settings or an invalid `--at`.

### `hermes-trading status today`

```bash
hermes-trading status today --profile-root ~/.hermes/profiles/trading-research-assistant --alias trading-research-assistant
hermes-trading status today --at 2026-12-11T14:00:00-08:00 --json
```

Answers whether today's scheduled briefs are usable. For each preset with a market session (the pre-market and after-close jobs) it computes today's fire time from the preset schedule in `schedule_timezone` and compares it with what Hermes recorded for the managed job (found by the marker line `cron-setup/create_cron_jobs.py` writes): `<profile>/cron/jobs.json` (`last_run_at`, `last_status`, `fire_claim`, `enabled`, `created_at`) and the run output files `<profile>/cron/output/<job id>/<YYYY-MM-DD_HH-MM-SS>.md`, whose names are the run ids shown.

States:

- `success` / `failure`: the latest run since today's fire time. Hermes keeps only the latest status, so a later failure is never hidden by an earlier success. A job Hermes could not schedule (`state: error`) is also a `failure`.
- `running`: the run started and has not finished. Hermes moves `next_run_at` past the fire time before it starts a run and writes `last_run_at` only when the run ends; an external scheduler stamps `fire_claim` instead. After 3 hours with no result the state becomes `unobservable`, because the run may have died and Hermes does not retry it.
- `not_yet_due`: before the fire time, or up to 45 minutes after it while the run has not started.
- `missed`: not started after that. When the Hermes ticker heartbeat (`cron/ticker_heartbeat`) is older than 5 minutes, the reason asks whether the gateway is running.
- `not_applicable`: no fire time today, a job registered after today's fire time, or a paused job. A paused job makes `usable` false, since today's brief will not exist.
- `unobservable`: no readable `jobs.json`, no managed job, a run without a recorded status, a record field that is not a timestamp, or a last run later than the check time. A missed run is never inferred when tracking is unavailable.

Jobs registered before the managed marker existed are `unobservable` (no managed job); rerun `bash cron-setup/create_cron_jobs.sh` to adopt them. When a preset fires more than once a day, only the latest fire time that is due is judged. Times in reasons are in `schedule_timezone`; run ids are the output file names, which Hermes writes in its own zone, so they can be off when the scheduler zone differs (the output then carries a note).

Each row shows the run ids today, the last run and last known success, the session the job works on (from the market calendar; on a holiday the evening job has no session to review) and the next diagnostic command. `overall` is the worst state and `usable` is true when every job succeeded, is not yet due or does not apply. The command reads files only: it runs, retries and delivers nothing, writes nothing, and shows no prompt text, error text, machine ids, credentials or account numbers. Exit 0 whatever the result; a presets file without `schedule_timezone` or a preset without a schedule is a usage error (exit 2).

### `hermes-trading market job`

```bash
hermes-trading market job pre-market-routine --json
hermes-trading market job after-close-review --run-at 2026-12-12T09:00:00-08:00 --scheduled 2026-12-11T13:15:00-08:00
```

The pre-market and after-close cron prompts run this first. Hermes gives a job neither its scheduled time nor a target session, and it runs a missed job once, late, so the command derives the scheduled time from the preset's cron expression in `schedule_timezone`: the latest fire time at or before the run. It then resolves the session at that time in New York with the configured calendar and reports `scheduled_at`, `run_at`, `lateness_minutes`, `target_session`, the posture basis and `last_completed_close`. A Friday after-close job that runs on Saturday morning still covers Friday.

The prompts call it as `"${HERMES_TRADING_BIN:-$HOME/trading-research/venv/bin/hermes-trading}"`, because the runtime venv is usually not on the cron agent's PATH; set `HERMES_TRADING_BIN` in the profile `.env` when the runtime lives elsewhere. The cron agent needs the terminal toolset (see docs/03, cron toolset restrictions); without it the brief treats the session as `unknown` and uses degraded mode. Registered cron jobs keep the prompt text they were created with: rerun `bash cron-setup/create_cron_jobs.sh` (it updates managed jobs in place) and reinstall the runtime after updating.

The derived time is trusted only when Hermes evaluates the schedule in `schedule_timezone` (the same check as doctor's `schedule_timezone`) and the run is no more than 72 hours after the fire time (a Friday job run as late as Monday morning still maps to Friday); otherwise `status` is `withheld`, the brief withholds date-dependent conclusions, and `--scheduled` gives the time explicitly. Without a calendar, or when it cannot verify the session, `status` is `degraded`. A close later than the run time is never used. The exit code is 0 for `ok`, `degraded` and `withheld`: read `status`. Exit 2 means an unknown preset, a preset without a market session (weekly and monthly), no `data/schedule-presets.yaml` (pass `--profile-root`, set `HERMES_TRADING_PROFILE_ROOT`, or run where `HERMES_HOME` is the profile), or an invalid time.

`display.timezone` (how this command shows times) and the report label (`display_timezone` / `HERMES_TRADING_TIMEZONE`) are separate settings with the same default; doctor does not compare them.

### `hermes-trading portfolio check`

```bash
hermes-trading portfolio check --snapshot my-snapshot.json --cap-pct 25
hermes-trading portfolio check --capture "$HERMES_TRADING_STATE_DIR/raw/alpaca/captures/<id>" --cap-pct 25 --json
```

It reads one saved single-account snapshot and reports each position's market value divided by account equity, compared with `--cap-pct` before rounding; a weight equal to the cap is within it. With equity of 100,000 and a 35,000 position it reports 35% and 10 points above a 25% cap. Without `--cap-pct` it shows weights only. Long-only USD accounts only; nothing is fetched or written.

`--snapshot` is a JSON file with `as_of` (with a UTC offset), `source`, `account` (`id`, `currency`, `equity`, `cash`, optional `as_of`) and `positions` (each `symbol`, `qty`, `market_value`, optional `currency`, `side` and `as_of`); unknown keys are refused, and the account id is shown masked. `--capture` reads a finished Alpaca capture: `account-001.json` and the one positions file, checked against the manifest hashes. As for the CTS bridge, positions must have been read completely, the alias must be bound to the observed account, and the account must have been re-read unchanged after the positions; otherwise the capture is refused. Positions that are not US equities or ETFs (crypto, options) are withheld.

A check that cannot be trusted is withheld with its reason. Nonpositive or missing equity, an account currency other than USD, a missing account as-of time, data older than `--max-age-hours` (default 24) or dated after the check time withhold every position. A symbol that is missing, duplicated or not a plain ticker, a short or negative position, a side other than long or short, a missing value or quantity, a currency that differs from the account, or a position observed more than five minutes from the account withhold that position. Cash is reported separately and is never a position; the securities total leaves out shorts and other currencies and is then shown as incomplete. The weights do not measure ETF overlap or leverage-adjusted exposure. The exit code is 0 whatever the result; read `status` (`withheld` for the whole account, `above_cap`, `partly_withheld` when some positions are withheld, `weights_only` or `within_cap`) and `withheld_count`. An excess too small to show is `<0.01`. Exit 2 means the file or capture cannot be read or an option is invalid. `/portfolio-risk-check` reads this command.

### Doctor

- `time_zones`: display and market zones, or `ERROR` for invalid settings.
- `market_calendar`: `NOT_CONFIGURED` (degraded) for `none`, `WARN` for `alpaca` (not available until HERMES-04a, degraded) and for a fixture, `ERROR` for a fixture that breaks the contract.
- `schedule_timezone` (with `--profile-root`): `OK` when both the gateway's zone (profile `timezone`, else `HERMES_TIMEZONE` from the profile `.env`, then this environment, else the host) and the CLI's zone (`HERMES_TIMEZONE` first, then the profile `timezone`, else the host) equal `schedule_timezone`; `WARN` otherwise, or when `config.yaml` does not parse, with the fix. `provider: alpaca` is `WARN` (asked for, not available yet). It reads settings, not the running gateway, which keeps its zone until restarted. A Hermes managed-scope overlay that pins `timezone` is not read.

### Migration

- `data/schedule-presets.yaml`: the single `timezone` key became `schedule_timezone` and `display_timezone`, and each preset gained `market_session`. `cron-setup/create_cron_jobs.py` refuses the old key. Profile updates replace `data/`, so there is nothing to do unless you edited the file.
- Installed profiles: `profile update` keeps the existing `config.yaml`, which has no top-level `timezone`, so jobs keep firing in the host zone. Run `trading-research-assistant config set timezone America/Los_Angeles` once, then restart the gateway. `config set` rewrites `config.yaml` without its comments (keys are kept; checked in an isolated home); add the line by hand instead if you want to keep them. `profile update --force-config` would also bring the key, but replaces your whole `config.yaml` (model, provider and other settings), so it is not the suggested route. Then check `trading-research-assistant cron list` after the restart. Hermes recomputes a stored next run only in some cases, so on a host west of Los Angeles a job may fire once more at the old time right after the switch (not verified here). The sync does not change a job whose prompt and schedule match, so it does not reset that; wait for the one fire, or skip that day's brief. If you had rewritten the cron expressions for your host zone, put them back, or set `schedule_timezone` and the profile `timezone` to your zone together.
- `HERMES_TRADING_TIMEZONE` keeps its meaning: report label only.
- Registered jobs are not changed by this release: the prompts and schedules are the same, so `cron-setup/create_cron_jobs.sh --dry-run` plans `noop` for jobs synced by HERMES-03a.

Rollback: remove the `timezone` line from the profile `config.yaml` and restart the gateway (jobs then fire in the host zone again), and reinstall the previous runtime. A runtime from HERMES-02b accepts the `market` and `display` sections without validating them.

## Manual review without API keys (HERMES-06a)

One decision record, one review, one next small experiment, with no API keys, no broker, no market data and no VCP. The runtime keeps the records; the judgment stays with you.

### Start with the existing key-free tools

1. `hermes-trading doctor` and `hermes-trading example` check this install without keys.
2. In the claude-trading-skills checkout, `python scripts/doctor.py` and the [offline quick start](https://github.com/tradermonty/claude-trading-skills/blob/2c9bb61c85025dc02046e7c208605ab2264637df/docs/en/offline-quickstart.md) (`scripts/run_market_regime_daily.py`) walk through a decision gate. That guided runner uses **fictional** fixtures only, and its `journal.json` is a local **handoff_only** record: it does not reach your journal. Hermes does not wrap it as a path for real accounts, and nothing here does either (CTS #513 tracks real-data support).
3. Then record your own decisions as below.

### Steps

```bash
hermes-trading review quick                           # guided: asks each field, saves after you confirm
hermes-trading review template > my-decision.yaml     # or: blank record; fill it in
hermes-trading review record --file my-decision.yaml  # prints the record_id
hermes-trading review run <record_id> \
  --root-cause thesis \
  --lesson "Passing above the written range kept me out of a late entry." \
  --applicable-when "A candidate reaches entry review above the written range." \
  --start 2026-12-07 \
  --proposed-by human                                # or llm when a model drafted it
hermes-trading review summary                         # denominators, recomputed
hermes-trading review weekly --mode trade --from 2026-12-07 --to 2026-12-11   # weekly trade review
hermes-trading review weekly --mode investment --from 2026-12-07 --to 2026-12-11 --portfolio my-portfolio.yaml
hermes-trading review weekly --mode both --from 2026-12-07 --to 2026-12-11 --portfolio my-portfolio.yaml
hermes-trading review rules list
hermes-trading review rules set <rule_id> trial --decided-by "<your name>"   # asks you to type the rule id back
```

Guided entry: `hermes-trading review quick` asks for the same fields one at a time on the terminal, including the reason for not entering when the decision is `wait` or `pass`. Enter keeps the value shown in brackets and `-` clears an optional field. An answer it cannot use is asked again. The outcome starts as `unknown`, and a `wait` or `pass` can only be `unknown` or `not_taken`, so a pass is never turned into a trade result. Before saving it shows the record; `s` saves it once through the same checks and write-once path as `review record`, `e` edits a field, and `c`, end of input or Ctrl-C saves nothing (exit code 1). `--from-ticket <ticket>.ticket.yaml` starts from the ticket draft described below; the ticket's decision cannot be changed there, and a decision date that cannot be read from the ticket is asked for rather than set to today. A value that no longer applies after an edit, such as `result_r` when a closed trade becomes a pass, is dropped with a message.

Weekly trade review: `hermes-trading review weekly --mode trade --from <date> --to <date>` covers New York dates with both ends included and keeps three things apart. Decisions (enter, wait, pass) are counted by decision date from current records; superseded records are left out. Broker fills are counted once each by their New York fill date, and fills with no decision record are listed separately; a fill count is never used as a decision count. Closed trades are counted by close date: the date of the last linked fill when the linked fills are complete and the position is flat, or `closed_on` from the evidence file; if the two disagree or neither exists, the trade is listed under unknown close dates. Win rate (trades with R > 0 divided by closed trades with a recorded R, zero R included) and mean R use only trades closed in the period with a recorded R, and are `unavailable` otherwise. Plan adherence comes only from `--evidence`, a YAML file with a `records` list of `record_id`, `plan` (`followed`, `exception`, `not_applicable`), `closed_on`, `planned_entry`, `evidence_ref` and `note`; it is never inferred from profit or loss. Planned and actual entry prices are compared only when a planned entry (evidence file or linked trade ticket) exists and every fill of the linked orders is in the store, linked to the record and uncontested; the actual price is the volume-weighted price of the opening fills, so a short entry uses its sells. The report says whether broker data is not connected, stale or covers the period, so missing data, no journal records and confirmed zero activity are not confused. `--as-of` is the report time: a capture finished after it does not count as coverage, records and captures saved after it are listed under `inputs_after_as_of` (they are still included), and the same saved inputs give the same output. Trades that closed after the period, and broker flags such as a closed record whose position is still open, are listed separately. `--record` limits the review to explicit records; nothing is assigned to a goal by ticker. The command writes nothing. The manual `/weekly-trade-review` bundle reads it.

Weekly investment review: `--mode investment` reviews long-term holdings from a local YAML file you keep (`--portfolio`). Its keys are `as_of` (when the values were observed, with a UTC offset; required), `source`, `currency` (USD only), `cash`, `start_value`, `tolerance_pct`, `holdings` (each `symbol`, `market_value`, `target_weight_pct`, `tolerance_pct`, `rationale`, `invalidation`), `contributions` (`scheduled_on`, `amount`, `symbol`), `transactions` (`date`, `type`: deposit, withdrawal, contribution, buy, sell or dividend, `symbol`, `amount`), `transactions_cover`, `dividends` (`symbol`, `pay_date`, `amount`, `status`: received, announced or projected), `dividends_cover` and `thesis_reviews` (`symbol`, `date`, `status`: intact, changed or invalidated, `evidence_ref`, `note`); unknown keys are refused. Weights divide each holding's market value by the holdings plus cash of the same file; if a value is missing they are withheld rather than computed against an account total. A deviation is flagged only outside its tolerance (30% target, 35% actual and ±3 points report +5 points of drift, 2 beyond tolerance). Scheduled contributions are matched to contribution transactions dated up to the as-of day, same-day first, then the nearest from three days before to four days after the scheduled date; a split payment can fill one schedule and each transaction is used once. The states are `completed`, `not_yet_due`, `awaiting_posting` (within four days after the date, so weekends and holidays are not misses), `unknown` (the transaction history does not cover the date), `partial` (less than scheduled) or `missed`; with no schedule the result is `unscheduled`, and contributions that match no schedule are listed. Values must be observed at the end of the period: before it (or before today, for a period still running) or on a later weekday is a data gap. Histories need to cover the period only up to the as-of day. The latest thesis review on or before the end of the period stands, so an invalidation recorded earlier is still shown; two statuses on the same day are a finding to check; a change without `evidence_ref`, or a review this period for a symbol not held, is a data gap. Reviews dated after the as-of day are ignored. Holdings without a target or tolerance are shown but not checked; when no holding can be checked, that is a data gap. Deposits and contributions are cash flows and are taken out of the change in value; announced or projected dividends are not counted as received, and a dividend history that does not cover the period is unknown, not zero. The result is `changes_to_check`, `no_material_change` (no action suggested; every input needed for the review is present, including the start value and transaction history) or `insufficient_data`. Trading frequency and win rate are not used. `--mode both` gives one report: a shared summary, a trading section, a long-term section and separate questions. A symbol in both stays in both sections, one judged as a trade and one as a long-term holding (see the goals paragraph below), unclassified trade records are counted once, cash appears only in the long-term section, and either section is kept when the other has no data. `/weekly-portfolio-review` reads these modes; no extra schedule is added.

Review goals (issue #30): a ticker can serve two purposes, so goals are kept locally and never inferred from a ticker. `<state>/goals/goals.yaml` (optional, edited by hand) lists `goals`, each with `goal_id` (lowercase letters, digits and dashes), `name`, `kind` (`long_term`, `swing` or `other`), `cadence` (`weekly`, `monthly` or `quarterly`), `objective` (your goal in your words), `status` (`active` or `retired`) and `retired_on`; unknown keys are refused, so a goal cannot carry its own allocation. `hermes-trading goal link <record_id> <goal_id> --by <name>` and `goal unlink <record_id> --by <name>` append events to `<state>/goals/links.jsonl`; the decision record is never rewritten. A correction saved with `supersedes` inherits the goal of the record it replaces unless a later event links or unlinks it; a link given for a superseded id applies to the current record, and the command names it. A torn final line (a write that never finished) is ignored and dropped by the next link; any other unreadable line stops the review. A retired goal accepts no new links but can still be reviewed. `goal list` shows the goals and current records per goal. `review weekly --goal <id>` (repeatable) limits the trade view to records linked to those goals; with `--record` both filters apply. Fills without a decision record are left out of a goal review, since they cannot be classified. Every trade report gives `scope.records_by_goal` (records reviewed or open in the period) and `decisions.by_goal` (decisions dated in the period): in each, per-goal counts plus `unclassified` add up to the total, and each current record counts once. A link to a goal no longer in `goals.yaml` counts as unclassified and is listed under `scope.links_to_undefined_goals`. For the investment view, the portfolio file may name its goal in `goal_id`; with `--goal` it must, so a whole-account file is never used as one goal's allocation, and weights still come only from that file's holdings plus cash. A portfolio `goal_id` is checked against `goals.yaml` when the state dir is available. Without `goals.yaml` the link log is not read, every record is unclassified and the weekly views behave as before.

Follow-up questions (issue #33): `hermes-trading review followup` carries personal questions such as "Did I record why I passed?" from one weekly review to the next, apart from rule candidates. `review followup import <report.json> --by <name>` reads a report saved with `review weekly --json` and opens each of its follow-up questions with the review id (mode, period and goals), goal ids, review type (`trade` or `investment`), question, due date (default: end of the period plus 7 days, or `--due`) and state, in the append-only `<state>/reviews/followups.jsonl`. A question is identified by its review type, goal scope and question id. While it is open, importing a regenerated report or a later report that asks it again opens nothing new; the latest wording and evidence are kept, so it is listed once. A question closed during a review is not reopened by replaying that review's report; a later review that asks it again opens a new question. Trading and investing questions about the same symbol stay apart, and a report scoped to goals is a different scope from an unscoped one. `review followup list [--on <date>] [--type] [--goal] [--all]` shows open questions as due or not yet due (default date: today in New York), and with `--all` the closed ones with their history. Only `complete`, `withdraw` or `defer --due <later date>` change a question, each with `--by <name>`, and, like `review rules set`, only at a terminal where the person types the follow-up id back; a closed question keeps its history and cannot change. Every `review weekly` report lists the open questions of its review types and goals under `carried_followups` (with `due_by_period_end`) and "Carried follow-up questions"; generating a report writes nothing, and an unreadable log is reported in `carried_followups_warning` instead of stopping the report. A torn final line is ignored and dropped by the next write. Nothing here reads or writes `rules.jsonl`, `review rules set` or the CTS rule ledger.



Guided entry: `hermes-trading review quick` asks for the same fields one at a time on the terminal, including the reason for not entering when the decision is `wait` or `pass`. Enter keeps the value shown in brackets and `-` clears an optional field. An answer it cannot use is asked again. The outcome starts as `unknown`, and a `wait` or `pass` can only be `unknown` or `not_taken`, so a pass is never turned into a trade result. Before saving it shows the record; `s` saves it once through the same checks and write-once path as `review record`, `e` edits a field, and `c`, end of input or Ctrl-C saves nothing (exit code 1). `--from-ticket <ticket>.ticket.yaml` starts from the ticket draft described below; the ticket's decision cannot be changed there, and a decision date that cannot be read from the ticket is asked for rather than set to today. A value that no longer applies after an edit, such as `result_r` when a closed trade becomes a pass, is dropped with a message.

From an existing record: `hermes-trading review template --from-ticket <ticket>.ticket.yaml` drafts a record from a saved trade ticket (`APPROVED` → `enter`, `REJECTED` → `pass`, `EXPIRED` → `wait` with evaluability `expired`). It copies the ticker, setup and thesis, the decision date (New York date of `approval.decided_at`, else `created_at`) and the ticket's file name, not its full path. It leaves evaluability, outcome, the next hypothesis and `evidence_as_of` empty for you: the ticket's `created_at` is when the ticket was written, not when its evidence was observed. `DRAFT` and `REVIEW_READY` tickets are refused, because no decision was made yet, and so is an `APPROVED` ticket whose `approval.approved` is not true.

The record holds the decision (`enter` / `wait` / `pass`), the rationale, the reason for not entering (required for `wait` and `pass`), the outcome, the next hypothesis to test, and whether the case was assessable (`assessable`, `not_assessable`, `data_issue`, `expired`). `evidence_as_of` needs a UTC offset. The decision and the outcome must agree: `enter` cannot be `not_taken`, `wait` and `pass` cannot be `open` or `closed` (a later entry is a new record), and `result_r` is only for a closed trade. Unknown fields are refused, so there is no field for account numbers or balances. Free-text fields (`rationale`, `notes`, `evidence_ref`, `source_ref`) take whatever you type: keep account numbers, credentials and personal paths out of them.

### What is saved

Under the state dir (`HERMES_TRADING_STATE_DIR`), in `reviews/`, mode 0700 directories and 0600 files:

| Path | Content | Changes |
|---|---|---|
| `records/<record_id>.json` | the record, with `content_sha256` | never rewritten. Correct a record by saving a new one with `supersedes: <record_id>`; the old one leaves the denominator but stays on disk. A record can be superseded once (supersede the newest one to correct again), and a superseded record cannot be reviewed |
| `reviews/<review_id>.json`, `.md` | the review: data freshness, root cause (your classification: thesis, execution, environment, randomness or undetermined), lesson, next experiment (hypothesis, condition, 14 New York calendar days), hand-offs, decision gate | written once |
| `rules.jsonl` | rule candidate events | append-only |

A review refuses a record whose content no longer matches its `content_sha256`, or whose file name differs from its `record_id` (a copied or swapped file). `summary` lists such records as invalid, leaves them out and exits 1. Reading `rules.jsonl` replays every event with the same checks as the writer (legal moves, a person in `decided_by`); a log that fails them is an error (exit 2), not a silent state. A review is written before its rule candidate is registered, and removed again if the registration fails, so no candidate points at a missing review.

### Denominators

`review summary` reads every record again on each call; nothing is cached. It reports candidates, assessable, not assessable, data issue, expired, alerts, entered, waited and passed (見送り), with the record IDs behind each count, for an optional `--from` / `--to` window over `decision_date`. Decisions you did not record are outside the denominator.

### Rule candidates

A review registers its next experiment as a rule candidate with status `proposed`. Statuses are `proposed`, `trial`, `adopted` and `rejected`; `trial` can still become `adopted` or `rejected`, and `adopted` and `rejected` are final here. Only `review rules set` changes a status. It needs `--decided-by` with a person's name (names of models, agents and automation such as `llm`, `Claude`, `gpt-5`, `hermes-agent` or `cron` are refused) and then asks you to type the rule id back on a terminal. It refuses unattended runs where stdin is not a terminal, such as a scheduled job. These are guards, not authentication: `decided_by` is attested, and a process that drives a pseudo-terminal, or that edits `rules.jsonl` directly, can still record a change. That is acceptable because a Hermes state changes no trading behaviour: only the CTS approved-rule ledger does, through its own activation step. The name check also refuses people whose name contains a model or product name such as Claude or Hermes; write your name another way (surname, initials). `review run` needs `--proposed-by human` or `--proposed-by llm`. That is a label the caller declares, not a control. The bundles tell the model to label its drafts `llm` and never to run `rules set`.

`adopted` records your decision in Hermes. It does not change the pre-trade discipline gate. To enforce a rule there, activate it in the CTS approved-rule ledger (`manage_approved_rules.py activate`) and use `review_rule_experiment.py` for the two-week adherence count, as the CTS rule experiment reference describes.

### Hand-offs

The review lists `trader-memory-core`, `signal-postmortem`, `trade-performance-coach` and `pre-trade-discipline-gate` as `handoff_only`: Hermes does not run them or write trader memory. `/trade-journal` and `/monthly-performance-review` are where those skills run today; HERMES-05b connects the memory lifecycle, and HERMES-06b links records to broker events.

### Offline holdings review

The `/portfolio-holdings-review` bundle (CTS workflow `portfolio-holdings-review`) reviews a local holdings CSV, or a positions JSON you saved from Alpaca earlier, with portfolio-manager's `review_csv.py`. You supply the file and a source timestamp with a UTC offset; no credentials are used. Reports go under `$HOME/trading-research/reports/`, outside the profile and the CTS checkout.

### Migration and rollback

`state init`, and the `review` commands that write (`record`, `run`, `rules propose`, `rules set`), add `reviews/` to an existing state dir and leave the rest alone; `layout_version` stays 1. Rolling back to a runtime without `review` leaves `reviews/` on disk, unused.

## Alpaca account observation (HERMES-04a)

A thin, read-only adapter over the official `alpaca-py` SDK
(`runtime/src/hermes_trading_runtime/adapters/alpaca/`). Personal Trading API
only, not the Broker API. Install it where captures run:
`pip install "<profile>/runtime[alpaca]"` (`alpaca-py>=0.43,<0.46`). Without
the extra every other command works and `hermes-trading alpaca ...` exits 2
naming the extra.

### What it reads, and what it cannot do

The public surface is a read allowlist, `OBSERVE_OPERATIONS`:

| Operation | Request | Paging |
|---|---|---|
| `account` | `GET /v2/account` | single; read first and again last |
| `positions` | `GET /v2/positions` | single |
| `orders` | `GET /v2/orders?status=all&direction=asc&nested=true` (submitted in the last 30 days), then `status=open` with no start date (every order that can still fill, however old) | by `submitted_at`, from 1 µs before the last row; a row read again replaces the earlier copy (the later response is newer). Bracket and OCO legs are counted too |
| `orders`, by id | `GET /v2/orders/{order_id}?nested=true`, after the lists and the activities, for each order neither list returned that the store or the previous capture of this account (whose lists read completely) last saw as not final or could not read, and for each order a fill in this capture refers to unless a list returned it final or with `filled_qty` at least the fills' largest `cum_qty` (an old GTC order that filled, was canceled or expired) | single per order; skipped when the lists failed. A failed or skipped lookup leaves `orders` incomplete and the capture `partial`, and the id is carried to the next capture. When the order came from a fill and the failure was transient (network, rate limit, server error), the activities cursor also stays put so the fill is read again; a 404 does not hold it. Recorded under `operations.orders.by_id`. Limits: when the store is not readable by the capture's OS user, only the previous capture's ids are tracked (the CLI says so; the capture can still be `complete`), and ids from a capture whose lists failed are tracked only through the store |
| `activities` | `GET /v2/account/activities?direction=asc` | `page_token`; later captures continue from the saved cursor, or, when no activity has been seen yet, from one day before the last complete capture; the very first capture starts 30 days back |
| `calendar` | `GET /v2/calendar` | single; 7 days back, 30 ahead |
| `clock` | `GET /v2/clock` | single |

Account Activities have no TradingClient method in `alpaca-py`, so they use
the SDK's generic GET, through the same guard.

Nothing places, replaces or cancels orders, closes or liquidates positions,
changes account configuration or watchlists, or exposes the SDK client, its
session or arbitrary HTTP. This is enforced twice:

- **Public API.** `AlpacaObserver` has exactly the six methods above; the
  package exports no client, session or request function. Tests pin both.
- **HTTP transport.** The SDK client's `requests` session is replaced by
  `ReadOnlySession`. It refuses, before anything is sent, any method other
  than GET, any host other than the configured trading host over HTTPS, and
  any path outside the six above. The mounted transport adapter checks again,
  and the session refuses another adapter. Tests call `submit_order`,
  `cancel_orders`, `close_all_positions`, `set_account_configurations`,
  watchlist methods and raw `post` / `delete` / `patch` through the private
  SDK client and check that nothing reaches the transport.

Every request gets a (10 s connect, 30 s read) timeout; the SDK sets none.
The SDK's own 429 retry is switched off. Reads are retried here (429 with
`Retry-After`, 500/502/503/504, connection errors; 4 attempts by default).
401/403 and other 4xx are not retried. `broker.access` must be `read` and
execution disabled, or the adapter refuses to start.

### Credentials and who runs it

`hermes-trading alpaca capture` reads the key pair from
`broker.credentials_file` (`APCA_API_KEY_ID` / `APCA_API_SECRET_KEY`, or
`ALPACA_API_KEY` / `ALPACA_SECRET_KEY`; two different pairs are refused).
That file belongs to the broker adapter's OS user (HERMES-02b), so run
`capture` as that user. Run as the research user it reports
`not_configured` ("not readable by uid ...; run capture as the broker
adapter's user") and sends nothing. Keys are never written to a capture,
printed, or included in error messages.

### Captures

```
<state>/raw/alpaca/captures/<capture_id>/manifest.json
<state>/raw/alpaca/captures/<capture_id>/<operation>-<nnn>.json   # exact response bytes
<state>/raw/alpaca/bindings.json                                  # alias -> observed account id
<state>/raw/alpaca/cursors/alpaca-<environment>-<account_id>.json # activities cursor
```

Directories are 0700 and files 0600. Raw files and the manifest are written
once and never replaced. The manifest records: provider, environment,
endpoint, adapter and `alpaca-py` versions, `started_at` / `finished_at`,
the account (id, number, status, currency, alias, binding, and the re-read at
the end), per operation the status, `complete`, `pagination_complete`,
record and page counts, attempts, first/last response time, request
parameters and the error, every file with its SHA-256, size, HTTP status and
receive time, and a summary (positions count, orders by status, open or
partially filled orders, activities by type, unclassified activities).

`atomic_snapshot` is always `false`: each operation is read at a different
moment, and the manifest says so. Positions and orders can change in
between.

### Outcomes

| `status` | Meaning | `complete` |
|---|---|---|
| `complete` | every requested operation read every page; the account read at the end is the same account | true |
| `partial` | some operations succeeded, others failed or stopped part way (`error.kind`: `rate_limited`, `server_error`, `network`, `http_error`, `invalid_response`, `pagination_stalled`, `pagination_limit`) | false |
| `failed` | the account could not be read (for example `auth_failed` on 401/403; nothing else is requested), no other operation returned data, or the capture stopped on an unexpected error (`error.kind: internal_error`, for example an unreadable `bindings.json`) | false |
| `account_mismatch` | the alias is bound to another account, or the account changed during the capture; after a binding mismatch nothing else is requested | false |
| `not_configured` | no credentials available to this process, or `alpaca-py` missing; nothing is requested and no capture is written (the CLI still creates the state layout) | — |

An empty account is `complete` with `records: 0` and `empty: true`, never an
error. An operation that stopped part way keeps the pages it read and is
`partial`, never `complete`; so is a capture whose operations all finished but whose final account re-read failed. Unknown activity types are kept in the raw file
and listed under `summary.unclassified_activities`. Orders placed elsewhere
(the Alpaca web UI, another tool) and partial fills appear under
`summary.unresolved_orders`; the adapter only reports them.

### Account binding and cursors

The account comes from `GET /v2/account`, not from configuration. With
`broker.account_alias` set, the first capture binds
`<provider>/<environment>/<alias>` to the observed account id in
`bindings.json` (`binding: new`); later captures must see the same id
(`verified`) or stop (`mismatch`). Compare `account_number` in the first
manifest with the Alpaca dashboard once: the adapter records what the keys
open, it cannot know which account you meant. Without an alias the binding
is `unaliased` and positions cannot be handed to CTS.

The activities cursor is stored per provider, environment and account id,
so switching accounts or Paper/Live never reuses it. It moves only after a
`complete` activities read, an unchanged account at the end, and after the
manifest is written, so a failure can make the next capture re-read
activities but never skip them. With the one-day overlap, an activity can
appear in two captures; it never appears twice in one.

Do not run two captures for the same state dir at the same time: bindings
and cursors are not locked. If Alpaca rejects a saved cursor (activities
read fails with `http_error` every time), delete that cursor file; the next
capture starts from 30 days back.

### Positions through CTS

```bash
export CLAUDE_TRADING_SKILLS_REPO=<pinned CTS checkout>
hermes-trading alpaca normalize --capture <capture_id>
hermes-trading alpaca reconcile --capture <capture_id> --memory <memory-snapshot.json> [--output-dir DIR]
```

`normalize` runs CTS `portfolio-manager/scripts/normalize_alpaca_positions.py`
on the raw positions file. It passes `--confirm-complete` only when the
manifest supports it: positions read completely, the alias bound to the
observed account and the account unchanged at the end, and the raw file's
hash unchanged. `as_of` is the time the positions response arrived;
`account_scope` is the alias. The CTS snapshot gets no extra fields;
provenance (capture id, account id, raw file hash, CTS revision) goes to
`positions.cts-normalized.provenance.json` next to it. `reconcile` runs CTS
`reconcile_positions.py` and prints its report unchanged; exit 0 only for
`MATCH`. Building the memory snapshot (the same `as_of`, ACTIVE and
PARTIALLY_CLOSED theses) stays the operator's step described in the CTS
`position-reconciliation.md`, and joins the memory lifecycle in HERMES-05.

### Doctor

`capability:alpaca_observe` is `NOT_CONFIGURED` without `alpaca-py` or
without `broker.credentials_file`, `OK` when both are present and
`credential_boundary` is `OK`, and `WARN` otherwise. Doctor reads no keys and
does not contact Alpaca.

### Tests and real-API check

`runtime/tests/test_alpaca_observe.py`, `test_alpaca_cts_contract.py` and
`test_alpaca_cli.py` use a fake transport (`runtime/tests/alpaca_fakes.py`):
success, empty, several pages, partial, expired auth, 429, network failure,
account mismatch, orders placed elsewhere with partial fills, unknown
activity types, cursor scoping, and the read-only checks above. The CTS
contract tests run the pinned CTS scripts; CI sets `HERMES_REQUIRE_UPSTREAM=1`
and `HERMES_REQUIRE_ALPACA=1` so they fail instead of skipping.

A real Paper GET check has **not** been run (NOT_RUN). Procedure and record:
`docs/verification/HERMES-04a-paper-get-check.md`.

### Open items

- Handing captures to the research user: capture files are private to the
  user who ran `capture` (the broker user). HERMES-05a settles the store side
  (see "Run, ticket and broker ID store" below): whoever runs
  `store ingest-capture` must be able to read the capture directory; the
  store then keeps its own verified copy.
- `market.calendar.provider: alpaca` still reports not available: captures
  include `GET /v2/calendar`, but a provider that reads them is a follow-up.
- Market data (bars, quotes, feed and adjustment): see "Market data with an
  explicit feed (HERMES-04b)" below.
- The `alpaca-py` range is bounded because the guard replaces a private SDK
  attribute (`TradingClient._session`); widen it only after the runtime tests
  pass with the new version.

### Migration and rollback

None required. `raw/` already exists in the state layout; `layout_version`
stays 1. Rolling back leaves `raw/alpaca/` on disk, unused.

## Market data with an explicit feed (HERMES-04b)

Stock bars (history), the latest quote and the latest bar, from Alpaca's
market data API (`https://data.alpaca.markets`) through the official
`alpaca-py` `StockHistoricalDataClient`, with the same GET-only guard as the
account adapter. Same `[alpaca]` extra, same credentials file, same broker
user. Market data is optional: holdings review, orders and account captures
(HERMES-04a) never read it.

### Settings

In the runtime config file (`HERMES_TRADING_CONFIG`, default
`~/trading-research/config.yaml`):

```yaml
market_data:
  provider: alpaca                  # the only provider
  feed: null                        # null | iex | sip | delayed_sip
  adjustment: null                  # null | raw | split | dividend | all (bars only)
  require_explicit_feed: true       # must stay true
  allow_silent_feed_fallback: false # must stay false
  stale_after_seconds: 300          # runtime default; labels a latest value "stale"
```

| Feed | Coverage | Declared delay | Note |
|---|---|---|---|
| `iex` | IEX exchange only | none | Not the consolidated tape: prices and volume differ from SIP |
| `sip` | consolidated tape | none | Recent data needs a paid data subscription |
| `delayed_sip` | consolidated tape | 15 minutes | Not for intraday entry decisions |

Alpaca's other stock feeds (`boats`, `overnight`, `otc`) are refused until
their coverage and delay are described here. Values are exact and lowercase;
unknown keys are errors. With `feed: null` (the default) market data is
`not_configured` and nothing is requested. With `adjustment: null`, bars are
`not_configured` unless the command passes `--adjustment`.

An invalid `market_data` section is reported by doctor as `ERROR`, but
`load_broker_settings` ignores the section, so account captures and the
holdings review keep working.

### The feed is never chosen for you

- Every request names the configured feed. Alpaca picks the best feed the
  key is entitled to when `feed` is missing; the guard refuses such a
  request before it is sent, and also refuses a request naming any other
  feed or repeating a query key (a second `feed` or `adjustment` could
  otherwise slip past). Bars must name their adjustment, or the guard
  refuses them.
- A key without the subscription for a feed gets `403 ... subscription does
  not permit ...` from Alpaca. That is reported as `not_entitled` (not
  `auth_failed`), after one request. Nothing is retried and no other feed is
  tried. Change `market_data.feed` or the subscription.
- The response does not echo the feed, so manifests record
  `feed_source: request`: the feed that was asked for.
- Paper keys can read market data, but a working Paper account is not
  evidence that real-time SIP data is available. Only `market-data check`
  (below) says what the key can read, and only for the feed checked.

### What a capture records

```
<state>/raw/alpaca/market-data/<capture_id>/manifest.json
<state>/raw/alpaca/market-data/<capture_id>/<operation>-<nnn>.json   # exact response bytes
<state>/raw/alpaca/market-data/entitlement.json                      # last `market-data check`
```

Directories 0700, files 0600, written once. Current and history share one
manifest shape (`kind: market_data`): provider, endpoint, operation,
symbols, `feed`, `feed_profile` (coverage, declared delay, note),
`adjustment` (null for quotes and latest bars, with
`adjustment_applies: false`), timeframe, start/end, `price_basis:
market_data`, the key's environment (`credentials_environment`), adapter and
SDK versions, start/finish, pages, attempts, `complete`,
`pagination_complete`, the error, every file with SHA-256 and receive time,
per-symbol record counts with the first and last provider timestamp,
`missing_symbols` (every page read, nothing returned for them; `bars: null`
for an empty window counts as empty) and, after a partial read,
`not_reached_symbols` (possibly on pages never read). `atomic_snapshot` is
`false`.

For latest quotes and bars, `delay` holds the feed's declared delay and, per
symbol, the observed age (receive time minus the provider timestamp `t`) and
a label: `stale` (older than the feed's declared delay plus
`stale_after_seconds`; normal outside market hours, but also what a halted
symbol looks like), `delayed` (a delayed feed, within its delay),
`current`, or `unknown` (no usable timestamp). Bars keep their provider timestamps; their freshness
is not labelled.

Values Alpaca did not send stay `null`; nothing is filled in. Prices
(`o h l c vw bp ap`) are exact decimal strings: `"12.30"` stays `"12.30"`,
and a whole-number price sent as a JSON integer becomes `"12"`. Counts
(`v`, `n`, sizes) stay as sent. Fields the runtime does
not know are kept under `extra`.

Outcomes: `complete`, `partial` (some pages read, then a failure or a
repeated page token), `failed` (no data, or a response not in the documented
shape: nothing is interpreted), `not_entitled`, `not_configured`. Retries are
the same as the account adapter (429 with `Retry-After`, 5xx, connection
errors).

### One OHLCV series

`verified_ohlcv(captures, symbol)` is the only way to turn captures into one
bar series. It accepts only complete bars captures with one provider, feed,
adjustment and timeframe; the same bar with different values in two
captures is refused, and so is a bar without a valid `t` or with `o`, `h`,
`l`, `c` or `v` missing. Each capture needs an explicit end that had
already passed when it ran (minus the feed's declared delay), so no bar in
it was still forming; an open-ended capture is refused. Capture windows
must overlap or touch: a gap between them is refused, not hidden (this is
conservative: windows that touch only outside market hours are refused too). The series lists each source window
(start, end, feed profile, key environment) and its overall start and end. A latest quote is not a bar. An account capture is not
market data: a position's `current_price` and `market_value` are account
valuation, and `load_market_data_capture` refuses an account capture
directory. Reading a capture back (`load_market_data_capture`) re-checks
every page's hash and that each page's recorded request matches the
manifest (path, feed, adjustment, symbols, timeframe, start, end, page
count, plain file names). That
catches damaged or mismatched files; it is not tamper-proof against someone
who can rewrite both the pages and the manifest.

### Commands

Run as the broker adapter's user (the one that can read
`broker.credentials_file`):

```bash
hermes-trading alpaca market-data check [--symbol SPY]
hermes-trading alpaca market-data latest --kind quote --symbols AAPL MSFT
hermes-trading alpaca market-data bars --symbols AAPL --timeframe 1Day \
  --start 2026-11-01 --end 2026-12-01 [--adjustment split]
```

`--start` / `--end` take a date (UTC midnight) or an RFC 3339 time with an
offset. Each command prints the feed, its coverage note and per-symbol
counts; `--json` prints the manifest and the records. Exit 0 only for
`complete`.

`check` sends one latest-bar request with the configured feed and saves the
outcome (`entitled`, `not_entitled`, `auth_failed`, `unknown`) with the
time, feed and key environment to `entitlement.json`.

### Doctor

Doctor still reads no keys and opens no connection.

- `market_data`: `NOT_CONFIGURED` without a feed (holdings review is not
  affected), `OK` with the feed's coverage note (and a reminder when bars
  have no adjustment), `ERROR` for an invalid section.
- `market_data_entitlement`: reads `entitlement.json`. `OK` when the last
  check for this feed was `entitled` and is at most 7 days old; `WARN` when
  it was `not_entitled`, did not settle, was for another feed, or is older;
  `NOT_CONFIGURED` when never checked. None of these fail doctor.

`entitlement.json` is written by the broker adapter's user and is private
to it (0600 in 0700 directories), like the captures. Doctor run as the
research user therefore reports `WARN` (naming the owner, or saying a
directory on the way is closed) when it points at the same state dir, or `NOT_CONFIGURED` when it uses its own.
To see the saved result, run doctor as the broker adapter's user with the
same `HERMES_TRADING_STATE_DIR`.

### Tests and real-API check

`runtime/tests/test_alpaca_market_data.py` and
`test_market_data_settings.py`, with the fake transport: feed not set
(nothing sent), every request naming the feed, SIP not entitled without an
IEX retry, the guard refusing a missing or different feed and a missing
adjustment, several pages, a failure on a later page, a repeated page token,
429, network failure, an unexpected body, symbols without data, exact
decimals and missing fields, current / delayed / stale / unknown latest
values, mixed feeds and adjustments refused, account capture prices refused
as OHLCV, edited pages detected, the entitlement file read by doctor, and an
account capture plus the CTS normalizer running with `feed: null`.

A real request has **not** been sent (NOT_RUN). Procedure and record:
`docs/verification/HERMES-04b-market-data-check.md`.

### Open items

- VCP monitoring (HERMES-07) consumes `verified_ohlcv` and the latest
  values; which feed and timeframe it requires is decided there and in the
  CTS `vcp-intraday-entry` contract.
- `boats`, `overnight` and `otc` feeds, trades, snapshots, streaming and
  options data are not included.
- Handing the entitlement result (and market data captures) to the
  research user is not solved here; it is the same open item as for
  account captures in HERMES-04a.
- An invalid `market_data` section makes doctor exit 1 even for a user who
  only reviews holdings. That is deliberate (a typo should be seen), and
  nothing else reads doctor's exit code.
- The entitlement check covers latest bars only. Historical SIP bars older
  than 15 minutes may work on a key that `check` reports as `not_entitled`
  for `sip`; the runtime does not rely on that.

### Migration and rollback

None required. The `market_data` section was already accepted (and ignored)
by 0.2.0 broker settings; it is now validated by doctor. `raw/` already
exists; `layout_version` stays 1. Rolling back leaves
`raw/alpaca/market-data/` on disk, unused, and doctor stops listing the two
market data checks.

## Run, ticket and broker ID store (HERMES-05a)

`hermes-trading store` keeps runs, trade tickets, Alpaca captures, broker
orders, fills and operational events in one SQLite file, and records which
of them belong together. It needs no keys and makes no broker request.

### Where it lives

```
<state>/runs/store.sqlite3                                  # 0600
<state>/runs/originals/alpaca_capture/<capture_id>/<file>   # verified byte copies, write-once
<state>/runs/originals/ticket/<ticket_id>/v<NNN>-<hash>.ticket
```

`<state>` is `HERMES_TRADING_STATE_DIR` (outside the profile; the command
refuses a state dir inside the profile or the Hermes home). SQLite was
chosen as the single-host transactional store: every write is one
transaction (`BEGIN IMMEDIATE`, `synchronous=FULL`). Two commands for the same
state dir wait for each other per transaction (up to 10 seconds, then
"database is locked"); an ingest stage only moves forward, so a second ingest
of the same capture never repeats or undoes a committed stage. Opening the
store takes the write lock only when a migration is needed, so `trace` and
`unassigned` do not queue behind an ingest.

### Originals and processing state are separate

| Never changes once written (UPDATE/DELETE refused by triggers) | May change |
|---|---|
| `originals` (copied files with SHA-256), `captures`, `order_observations` (each order as seen in each capture), `fills`, `tickets` (one row per distinct version), `events`, `conflicts` | `runs.status` (`running` → `succeeded` / `failed` / `unknown`, once), `ingestions.stage`, `orders` (latest known state), `links.state` (`active` → `retracted`, once) |

No row is ever deleted; a wrong link is retracted and stays in the history.

### Commands

```bash
hermes-trading store run start --kind alpaca-capture [--run-id ID]
hermes-trading store ingest-capture <state>/raw/alpaca/captures/<capture_id> [--run-id ID] [--json]
hermes-trading store run finish <run_id> --status succeeded|failed|unknown [--detail TEXT]
hermes-trading store ticket add <file>.ticket.yaml
hermes-trading store link ticket:TKT-20261206-abc123 order:<alpaca order id> --by <person> [--note TEXT]
hermes-trading store unlink <link_id> --by <person> [--note TEXT]
hermes-trading store unassigned [--json]
hermes-trading store trace capture:<id> | ticket:<id> | order:<id> | fill:<id> | run:<id>
hermes-trading store event record --key <stable key> --kind <kind> [--run-id ID] --file payload.json
```

`ingest-capture` exits 0 when the capture is complete and attributable with
nothing to look at, 1 when it is partial, not attributable, or reports a
fill gap, conflict or skipped row, and 2 when it refuses or stops on an
error. After exit 2 no store row of an unfinished stage is written; files
already copied under `originals/` may remain, and the same command can be
run again.

### Capture ingestion

1. Every file the manifest lists (plain file names only) is checked against
   its SHA-256; one difference refuses the whole capture. The manifest's
   `capture_id` must match the directory name. A `--run-id` must name an
   existing run before anything is copied.
2. The files and the manifest are copied under `originals/` (write-once; an
   existing copy must be byte-identical) and the capture is registered.
3. Orders (bracket legs keep their parent id) are recorded as observations
   of this capture; the latest known state of an order moves forward only
   when this capture saw it later than the store had, so ingesting an older
   capture never rolls an order back.
   A bracket leg keeps the parent seen when it was nested, whichever capture
   is ingested first and even if another read returns it at top level; a
   different parent is logged as a conflict (`order_conflicts`, exit 1).
   Times are compared as instants, not as text.
4. `FILL` activities become fills keyed by provider, environment, account id
   and the activity id. A fill already known is not counted again. Identity
   is `id`, `order_id`, `symbol`, `side`, `qty`, `price` and
   `transaction_time`; fields describing the order at read time (such as
   `order_status`) may differ between captures. The same id with a
   different identity keeps the first copy and logs a conflict. Quantities
   and prices are exact decimal text (JSON numbers are read as decimals, not
   binary floats).

Each of steps 2-4 is one transaction and moves `ingestions.stage`
(`registered` → `orders` → `fills` → `done`). A stop between steps leaves
the stage; running the same command again continues from it (`resumed`),
working from the store's own copies (each re-checked against its recorded
hash), so the source directory is no longer needed once the capture is
registered (the report says `from_stored_copies`; the path's last component
names the capture). A stop inside a step rolls that step back. Running it on
a finished capture changes nothing (`already_ingested`), unless the store's
own copy was changed or removed: then it refuses with "damaged in the store"
and `store trace capture:<id>` shows which file. A fill row skipped as
malformed is reported once; a finished capture is not re-scanned. A source manifest that
differs from the one first ingested is refused. A `--run-id` given only
after the first ingest is recorded as a `run`-`capture` link (the capture row
does not change); a capture already tied to another run is refused.

Fills are never derived from an order's cumulative `filled_qty`. When an
order's `filled_qty` differs from the sum of the fills the store has (the
missing fills may predate the activities window), the difference is
reported as a fill gap and nothing is invented. The ingest report (and its
exit code) lists gaps only for orders that capture observed; `store
unassigned` lists them for every order.

Ingest every capture. The HERMES-04a activities cursor moves after each
complete capture whether or not it is ingested, so the fills of a capture
that is never ingested, or that the ingest refuses, are not read again by
later captures; they show up only as a fill gap.

A capture is attributable only when its account was read at the start,
re-read at the end as the same account (`account.recheck.account_id`), and
it is not an account mismatch. Other captures (including a `partial` one
whose final re-read failed) keep their originals and capture row, but no
orders or fills are taken from them.
Orders and fills are scoped by provider, environment and account id: the
same id in two accounts are two records, and a bare id that exists in more
than one account must be written `provider/environment/account_id/id`.

### Tickets

`store ticket add` accepts the saved YAML/JSON ticket. It checks the fields
the store keys on (`ticket_id` pattern, status, `approval.required`, approved
exactly when `APPROVED`, required top-level blocks); a test keeps these equal
to `schemas/trade-ticket.schema.json`. Full schema validation stays with the
profile. The same content twice is one version; a status change is a new
version and the old one is kept. Content is compared after loading, so
re-saving the same ticket with other formatting is the same version; saving
an earlier content again returns that earlier version and records nothing
new (the latest version stays the one with the highest number). Only the
file name is stored, not the path.

The ticket schema is unchanged: run, capture, order and fill IDs live in the
store, not in the ticket, so existing tickets need no migration. `APPROVED`
is recorded as the research review state (`research_status`); the store has
no execution or submission state, and an approved ticket does not imply an
order.

### Links and unassigned IDs

A link joins two of `run`, `capture`, `ticket`, `strategy`, `thesis`,
`order`, `fill`, and needs `--by <person>`. Orders, fills, tickets, runs and
captures must already be in the store; `strategy` and `thesis` IDs are free
text (a CTS thesis id, for example). Ingestion never links anything: an
order placed in the Alpaca web UI for the same symbol as an approved ticket
stays unassigned until the operator links it. `store unassigned` lists
orders and fills with no ticket, thesis or strategy link (a bracket leg and
its fills count as linked when the parent order is), tickets with no broker
link, and fill gaps. `store trace` shows, for one ID, its links (retracted
ones included) and, for a capture, every copied original with a fresh hash
check (`ok`, `modified`, `missing`), the orders it observed and the fills
first seen in it, each with the original file it came from; a ticket trace
re-checks the ticket's originals the same way. Order, fill and run traces
name the capture and original file without re-hashing it; trace that
capture to check the file.

### Events

`store event record` keeps one operational event (a delivery, a job result)
per `--key`. The same key with the same payload is a no-op; a different
payload is refused, so a retried job cannot record two outcomes.

### Not in HERMES-05a

- Calling the trader-memory-core lifecycle, the memory-sync states and the
  account-level comparison with managed theses are HERMES-05b (next section).
- Handing capture files between OS users is an operator step: the store
  reads what the invoking user can read. A capture copied to the research
  user keeps its manifest hashes, so a changed page is refused; the
  manifest itself is not signed.

### Migration and rollback

The store is new. `store.sqlite3` is created on the first `store` command
with schema version 1 (`PRAGMA user_version`); `layout_version` stays 1 and
`runs/` already exists in the layout. Later schema versions are added as
numbered migrations applied in one transaction. A runtime older than the
store's schema refuses to open it rather than writing to it, so roll back
by reinstalling the newer runtime, or by moving `runs/store.sqlite3` aside
(captures and tickets on disk are unaffected; re-ingesting rebuilds the
broker records, but links and events exist only in the store).

## Fills to trader-memory-core (HERMES-05b)

`hermes-trading memory` sends broker-confirmed fills from the store to the
pinned trader-memory-core lifecycle (`open-position`, `trim`), at most once
each. It needs no broker keys and makes no broker request; it runs the CTS
`skills/trader-memory-core/scripts/thesis_store.py` CLI from
`CLAUDE_TRADING_SKILLS_REPO` against the user's thesis directory, using only
`get`, `list --ticker`, `open-position` and `trim`. It never edits memory
YAML itself and keeps no separate thesis journal.

```bash
hermes-trading memory plan [--json]
hermes-trading memory apply --memory-dir <trader-memory-core thesis dir> [--python PY] [--json]
hermes-trading memory status [--memory-dir DIR] [--json]
hermes-trading memory resolve <op_key> --outcome applied|not-applied --by <person> [--note TEXT]
hermes-trading memory drop <op_key> --by <person> [--note TEXT]
```

`--memory-dir` may also come from `HERMES_TRADER_MEMORY_DIR`. `--python`
names an interpreter that has `jsonschema` (the CTS CLI validates theses
with it); the default is the runtime's own. The bridge calls `thesis_store.py`
directly, not the `trader_memory_cli.py` launcher, so `uv` never creates a
virtual environment inside the CTS checkout, and it sets
`PYTHONDONTWRITEBYTECODE=1` for the same reason. `memory` is run by hand;
no cron job calls it.

Exit codes: 0 done; 1 done but worth a look (held, rejected or unknown
calls, or a status that is not `matched`); 2 refused or stopped.

### Which fills count, and for which thesis

A fill counts for a thesis only when the operator linked it there with
`store link`: the fill itself, its order, its bracket parent, or a ticket
that is linked both to that order and to the thesis. Nothing is attributed
from the symbol. Fills nobody linked (a trade placed by hand, an existing
core holding) are listed as unassigned and never sent.

These are held (listed by `plan` with the reason, never sent):

- Fills of one account and symbol linked to more than one thesis. The CTS
  comparator supports one managed thesis per account and symbol, and the
  bridge applies that over the whole history in the store: a new thesis on
  a symbol whose earlier thesis was closed is held too, until per-thesis
  periods are supported.
- Fills of one thesis that come from more than one account or symbol.
- A fill already used by a call for another thesis (for example after a
  link was moved from one thesis to another). A fill is never sent to two
  theses; drop or settle the other call first.
- Every fill of a thesis whose fills, in time order, ever leave the position
  short or below zero (a short sale, a sell linked before its buy, a buy
  that covers a short). trader-memory-core equity accounting is long-only.
- A second buy order, or fills of the entry order that arrive after the
  entry call was derived: trader-memory-core has no add-to-position call.
- An entry order only some of whose fills are linked (link the order, or
  all of its fills).

These checks are made again before every send, on the links as they are
then: a link added to another thesis after a call was derived moves that
call back to `normalized`.

| Broker data | Lifecycle call |
|---|---|
| First buy order linked to the thesis (by fill time) | One `open-position`, key `<thesis>:open_position:<account scope>/<order id>`: summed quantity, volume-weighted price (6 decimals) of that order's fills, date of the first fill. Only once the broker reports the order final (`filled`, `canceled`, `expired`, `rejected`, `replaced`; not `done_for_day` or `stopped`) and the store's fills add up to its `filled_qty`; otherwise held. |
| Each sell fill | One `trim`, key `<thesis>:trim:<fill>`. The trim that sells the remaining shares closes the thesis inside trader-memory-core. Trims wait until the entry is applied, and run in fill time order. |

Fill time order uses parsed instants, not the raw text. Fills are keyed by
the broker activity id (HERMES-05a), so an order's cumulative `filled_qty`
is never read as a new fill, and the same fill seen in two captures is one
fill.

### States

Each derived call is a row in `memory_ops` (store schema 2). What it sends
(`args`, source fills) never changes once derived; triggers refuse it.
Every state change is appended to `memory_op_log` with who made it.

| State | Work-order term | Meaning |
|---|---|---|
| (fill row) | captured | The fill is in the store. |
| `normalized` | normalized | Derived, but a precondition is missing. `hold_reason` says which, and `hold_source` whether the store (`plan`: entry not applied yet, link retracted) or memory (`memory`: thesis not found, ticker differs) said so. A memory hold is checked again on the next `apply`. |
| `pending` | waiting for CTS | Ready to send. |
| `in_flight` | result unknown | Committed just before the call. Seen at the start of the next command only if the previous one stopped. |
| `applied` | reflected | trader-memory-core reported success, or the read-back showed exactly this call's entry. |
| `unknown` | result unknown | The thesis changed, but not exactly as this call would, or it was not in the expected state. Never sent again by the bridge. |
| `rejected` | (refused) | trader-memory-core refused with the thesis unchanged, or the bridge saw it would refuse (below). Not retried by itself. |
| `superseded` | (dropped) | A person dropped it with `memory drop`: a call never sent, or one trader-memory-core refused. If the links still call for it, the next `plan` derives it again as `<key>#2`. |

Before an `open-position` the bridge checks what the pinned lifecycle would
refuse or record wrongly, and marks the call `rejected` with the manual path
instead of sending it:

- the thesis has an attached position-sizer position whose planned shares
  differ from the broker quantity (trader-memory-core keeps the planned
  `shares_remaining`);
- the fill price is below the planned stop (a gap fill needs CTS
  `--allow-gap-fill`, which the bridge never passes on its own).

In both cases record the entry by hand with the CTS `thesis_store.py
open-position`, then run `memory resolve <op> --outcome applied --by <name>`;
or `memory drop` the call if it should not be recorded.

### Stops and retries

The pinned trader-memory-core has no event id on `open-position` / `trim`
and no way to ask whether an event was applied. So before each call the
bridge reads the thesis, stores that copy with the op, and commits the op as
`in_flight`; only then it calls. After a stop, `memory apply` (and `memory
status`) reads the thesis back first:

- unchanged since the stored copy: the call did not take effect, and the op
  goes back to `pending`;
- the stored copy plus exactly one ledger entry matching this call: `applied`;
- the thesis not found, or memory not readable: stays `in_flight` (most
  often a wrong `--memory-dir`), reported under "result unknown" with exit
  1, and checked again next time. A person can also settle it with `memory
  resolve`;
- anything else: `unknown`. A person checks the thesis and runs `memory
  resolve <op> --outcome applied|not-applied --by <name>`.

A call that exits non-zero is read back the same way, so an error after the
thesis was written is recorded as `applied`, not sent again. One `memory`
command runs at a time per state dir (`runs/memory-bridge.lock`); a second
is refused. The lifecycle process inherits that lock, so if the bridge is
killed while trader-memory-core is still writing, the lock stays held until
that process ends and no later command reads the thesis back too early.
A thesis whose next call is `unknown`, `rejected` or held gets no further
calls until that is settled; other theses continue.

The read-back cannot tell this call's entry from an identical entry someone
typed by hand in between; in that case the op is recorded as `applied`
once, which still adds nothing twice.

### Status

`memory status` compares, for each account and symbol with a managed
thesis, the broker position in the newest complete, attributable capture
(its stored, hash-checked `positions` pages), the thesis's remaining shares
in memory (0 when `CLOSED`), and the net quantity of the fills attributed to
it.

- `matched` only when all three are present and equal, exactly one thesis
  is involved, every attributed fill is the source of an `applied` call, no
  call of the thesis is outstanding, no fill of that symbol is unassigned,
  no order has a fill gap, no fill of that symbol rests on unsettled
  conflicting broker data (see below), and memory lists no other open thesis
  on the ticker.
- `mismatch` when everything is present but the numbers differ. The
  differences are listed; an existing core holding shows up here rather
  than being dropped.
- `unverifiable` otherwise, with the reasons. Differences that can be
  computed are still listed.

The report gives the capture used and its time (`positions_as_of`). If a
newer capture of the account exists but is not complete or not
attributable, the positions may be out of date and the result is
`unverifiable`.

Symbols the broker holds with no managed thesis are listed as unmanaged
holdings, not reconciled. Every account with an attributable capture is
included, also one with no fills in the capture window (for example an
account of long-term holdings): its positions appear as unmanaged holdings,
and are never tied to a thesis automatically. If such an account has no
usable positions, a note says why; an account whose captures are all
non-attributable gets a note too, and its holdings are not listed. Unmanaged holdings do not change the exit
code: it stays 0 when every managed group is `matched`, and 1 when a group
is not `matched` or there is no managed group. trader-memory-core has no account binding or
complete export (CTS #493): the thesis-to-account association is the
operator's link in the store, and the report says so every time. The
`list --ticker` index is used only to find other open theses on the same
ticker (which makes the result `unverifiable`), never as a complete
snapshot of memory.

### Conflicting broker data

When the same fill id (or an order's parent) arrives again with different
content, ingest keeps the first version in the fill row and the other in
`conflicts`; both stay (`store trace capture:<id>` lists them). Until a
person settles which one the broker really reported, nothing derived from
that fill is sent to memory: `memory plan` derives no call from it and lists
it as held, a call derived before the conflict arrived goes back to
`normalized`, `memory apply` sends nothing for it, and `memory status` is
`unverifiable` for its account and symbol.

There is no separate command for the decision: record it as an operational
event of kind `conflict-resolution`.

```bash
hermes-trading store event record --kind conflict-resolution --key settle-<fill_id> --file decision.json
```

```json
{"conflict_kind": "fill", "identity": "alpaca/paper/<account_id>/<fill_id>",
 "keep_sha256": "<kept_sha256>", "rejected_sha256": ["<seen_sha256>"], "by": "<person>"}
```

The hold reason quotes the identity and the hashes. A decision without `by`
does not count. A decision covers only the versions it names: a version seen
later holds the fill again. If several decisions cover every version, the
one recorded last wins; to correct a decision, record a new one under a new
key. Later sells of the same thesis wait while an earlier sell is held this
way, so trims stay in order.

Fill rows are immutable, so if the version to keep is not the stored one,
the fill stays held: record it in trader-memory-core by hand, `memory drop`
the call, and leave the link off the fill. That account and symbol then stay
`unverifiable` in `memory status`; there is no "handled by hand" outcome
yet.

### Correcting an association

Broker records and theses stay separate: fills and orders live in the
store, theses in trader-memory-core, and the link between them is the only
join. `store trace fill:<id>` / `order:<id>` show the links; `store unlink`
retracts a wrong one, and a call not yet applied goes back to `normalized`.
Each source fill of a call is checked on its own: if any one of them is no
longer linked to the call's thesis alone (unlinked, or linked to a second
thesis), the whole call is held, even when its other fills still point at
the thesis, and the hold reason names that fill. Drop the call and plan
again to derive it from the current links, or restore the link.
If the entry came from the wrong order, retract that link, link the
right order, and `memory drop` the old call; the next `plan` derives the
entry from the orders linked now. A call already applied
is not undone (trader-memory-core has no reversal call), and its fills are
never sent to another thesis; fix the thesis by hand in CTS and record why
with `store event record`.

### What CTS would need for automatic retries

The read-back above is the only safety check the pinned trader-memory-core
allows. The request to CTS (written here, not filed from this work) is in
`docs/verification/HERMES-05b-cts-memory-request.md`.

### Migration and rollback

Opening the store with this runtime migrates schema 1 to 2 in one
transaction (new tables only; existing rows untouched). A runtime that
knows only schema 1 refuses a schema-2 store, so roll back by reinstalling
the newer runtime, or by moving `runs/store.sqlite3` aside as described for
HERMES-05a. No setting is added.

## Decision records with broker fills (HERMES-06b)

Builds on the manual review (HERMES-06a) and the store (HERMES-05a). You link a saved decision record to the broker order, fill or trade ticket it belongs to; the runtime then shows each decision next to its fills, counts every fill once, and writes input files for the CTS coach, decision replay and rule experiment. It runs none of them, sends nothing to a broker, and never rewrites a record.

### Steps

```bash
hermes-trading review link <record_id> --order <order_id> --by "<your name>"   # or --fill <fill_id> / --ticket <ticket_id>
hermes-trading review broker-summary [--from 2026-12-01] [--to 2026-12-31] [--json]
hermes-trading review handoffs [--out <folder>]          # CTS input files; runs nothing
hermes-trading review share-export [--out <file>]        # de-identified cases, local file only
hermes-trading review unlink <link_id> --by "<your name>"
```

Orders and fills must already be in the store (`hermes-trading store ingest-capture`); an ID found in more than one account needs the `provider/environment/account_id/id` form. A link is stored in the store's `links` table as kind `record`; `store trace record:<record_id>` shows it, and `unlink` retracts it rather than deleting it. Only the current record can take a new link, and only through `review link`: the generic `store link` refuses the `record` kind. When you correct a record with `supersedes`, its links carry over to the correction.

### Counting

`broker-summary` starts from the same denominators as `review summary`, recomputed from the records on every call, and adds the linked fills:

- A record reaches fills through a fill link, an order link (that order's fills and the fills of its bracket legs), or a ticket link (the orders and fills linked to that ticket). A fill reached through several of these counts once (`linked_via` shows the paths).
- A fill two current records reach is **contested**: listed under `contested`, flagged on both records and counted for neither, until you retract one of the links.
- Passes, waits, unassessable, data-issue and expired records stay in the denominators whether or not they have fills. Broker fills in the window that no record reaches, such as a manual trade, are listed under `unlinked_fills` and stay **outside** the denominator; save a decision record for them and link it to bring them in.
- Added counts: `records_with_fills`, `entered_with_fills`, `entered_without_fills`, `not_entered_with_fills`, `fills_counted`, `contested_fills`, `unlinked_fills_in_window`, and the broker check below. The record IDs behind each count are returned.

### Decision time and later data

Each record's `at_decision` block (ticker, setup, decision date, decision, `evidence_as_of`, `evidence_ref`, rationale, reason for not entering, `recorded_at` and the file's SHA-256) comes from the **first** record of its `supersedes` chain, the one written at decision time. Later corrections are listed under `corrections`; the current record supplies the outcome. If a correction changed any of those decision-time fields, the record is flagged `decision_fields_corrected`. If the first record is missing or fails its integrity check, `at_decision.verified` is false and the record is flagged `decision_root_unavailable`: the fields then come from a correction. Broker data is shown beside it with the captures it came from; a later capture changes the broker block, never the decision. Disagreements become flags rather than corrections: `entered_without_fills`, `fills_without_entry_decision`, `fill_before_decision_date`, `outcome_closed_but_position_open`, `outcome_open_but_position_flat`, `symbol_mismatch` (a linked order or fill of another symbol than the record's ticker), `fills_partially_linked` (the record reaches an order through a fill link but not all of that order's fills; listed under `order_fills_not_linked`), `contested_fills`, `fills_incomplete`, `decision_fields_corrected`, `decision_root_unavailable`.

`broker_check` is `consistent` only when every order the links reach, bracket legs included and whether or not any of its fills is in the store, reports a `filled_qty` equal to the fills in the store (no fill gap), no fill is contested and no flag is raised. Otherwise it is `incomplete` (a fill gap), `inconsistent`, or `no_broker_data`.

### Hand-offs to CTS

`review handoffs` writes a new folder (never overwritten) under `<state>/reviews/exports/handoffs/` with a `manifest.json` and:

| File | For | Content |
|---|---|---|
| `coach/<record_id>.json` | `trade-performance-coach/scripts/review_trade_performance.py --input` | closed `enter` records with `result_r`: outcome (win, loss, breakeven), thesis, the latest review of the record or of an earlier record in its chain (root cause mapped to the coach's names, lesson), and entry and exit prices (volume-weighted; a trade that opens with a sell is a short, entered at the sell) only when the broker check is `consistent` |
| `replay/decisions-<date>.json` | `decision_replay.py capture --decisions` | records whose setup mentions VCP: `{symbol, decision, reason}`, one per symbol and date, written only while CTS still accepts that date (from the decision date until the next weekday starts, New York; later dates are listed as skipped). Capture needs one row for every candidate in that date's vcp-screener report: the file holds only what you recorded, so add the rest before running it |
| `experiments/<rule_id>.observations.draft.json` | `review_rule_experiment.py review --observations` | for rules in `trial` that came from a review: every current record decided inside that review's 14-day window (`--from` / `--to` do not apply), with `assessment` and `session` left empty. Fill them in yourself; CTS refuses an empty assessment, so the draft cannot pass unchanged. CTS also refuses rows outside its plan's own dates, which `review_rule_experiment.py start` sets to the day you run it. A `trial` rule proposed without a review has no window and is listed as skipped |

A test runs the pinned CTS coach on the generated coach file. A finding from the coach or the replay comes back as a rule candidate (`review rules propose`, starts as `proposed`); only a person moves it on (HERMES-06a rules). Nothing here activates a rule in the CTS approved-rule ledger.

### Lab experiment handoff check

```bash
hermes-trading review lab-check --file lab-handoff.json [--json]
```

A TraderMonty Lab experiment is a simulation, separate from real trading decisions; `review handoffs` above exports real decision records for a different flow. `review lab-check` checks one Lab handoff against `schemas/lab-experiment-handoff.v1.schema.json` (`format: tradermonty-lab-handoff/v1`) and previews it locally. The handoff has three groups:

- `experiment`: `title`, optional `description`, `inputs` (`sample` or `real`), `period` (real calendar dates, `start` before `end`, at least 30 days, not ending in the future), `costs` (`commission_bps_per_side`, `slippage_bps_per_side`, `applied_to_benchmark`) and `benchmark` (`symbol`, `return_basis`: `total_return` or `price_return`).
- `results`: `units` must say `return: annualized_percent` (1.7 means 1.7% a year, never a fraction), `return_method` (`cagr` or `arithmetic_mean`), `drawdown: positive_magnitude_percent` and `drawdown_basis` (`close` or `intraday`); `strategy` and `benchmark` each give `annualized_return_pct` and `max_drawdown_pct` (a positive magnitude: 28.9 means a 28.9% fall); optional `trade_count`.
- `question`: the user's question for Coach.

Plus `language` (`en` or `ja`). Unknown keys, account or broker fields (keys whose words name an account, broker, API key, secret, password, routing or order id), invalid, reversed, short or future periods, negative drawdowns (a reversed sign convention), other unit labels, blank text or text with control characters, `NaN` and duplicate keys are refused with every problem listed (exit 1). A file that cannot be read, is not UTF-8 or is larger than 256 KiB is a usage error (exit 2). The preview gives the differences as strategy minus benchmark in percentage points, rounded to 0.01: annualized 1.7% vs 7.5% is −5.8 points, and drawdowns 28.9% vs 29.6% are −0.7 points, a shallower fall. Free text, including the file name, is shown quoted, as data. The command reads only that file: it does not use the state dir, change decision counts or broker records, upload or post anything. It does not find or remove personal information; read the original text yourself before sharing it. English and Japanese fixtures are in `runtime/tests/fixtures/lab/`.

### Share candidates

`review share-export` writes one new file (0600, never overwritten) of decision cases for you to read and share yourself. Hermes posts nothing. The format is internal (`hermes-internal-decision-case/v1`): the common decision case schema (CTS #713) is not available, and the file says it does not follow it.

Left out by construction: record IDs (each case gets a hashed `case_id`), `source_ref`, `evidence_ref`, account IDs and aliases, quantities, prices and fills. The broker part is only whether fills back the decision, the broker check and its flags. Free text (setup, rationale, reason for not entering, outcome notes, next hypothesis) is redacted by pattern: account IDs and account numbers seen in the store and its capture manifests, and aliases (except a few generic words such as `paper`, `live` or `main`), matched in any letter case: values of eight characters and more anywhere, also inside a longer word, shorter ones as whole words, broker secret values set in the environment, the OS user name and home path, UUIDs, account-number-like codes, runs of eight or more digits, key-like and long tokens, e-mail addresses, personal paths (`/Users/...`, `/home/...`, `~/...`, `C:\...`) and currency amounts of 1,000 and up (with `,`, `.` or a space as thousands separator), also written with k / M / million or a trailing currency word (smaller amounts, such as a price level of $12.50, are kept). If a long known value still appears anywhere in the file, a short one in the free text or the ticker, or a record ID anywhere, nothing is written. Pattern redaction can miss things a person would recognise: read every case before sharing it.

### Migration and rollback

None. The store gains no table or schema version: `record` is a new link kind in the existing `links` table. `broker-summary`, `handoffs` and `share-export` create an empty store if none exists. `handoffs` and `share-export` leave out records that fail the integrity check and exit 1, like `review summary`. A runtime without HERMES-06b refuses `store link record:...` and leaves existing record links unused. Exports go under `<state>/reviews/exports/` unless you pass `--out`.

## VCP shadow monitoring scaffold (HERMES-07)

**Status: off. The capability is `BLOCKED_UPSTREAM`.** The pinned CTS revision (`data/compatibility-lock.yaml`, 2c9bb61) does not ship `skills/vcp-intraday-entry`. CTS main indexed it at 4f936fa (2026-12-06, `status: beta`, standalone, in no workflow), but this runtime runs the judge only from the pinned revision. Until the pin moves, `hermes-trading vcp status` and `hermes-trading doctor` (`capability:vcp_intraday`) say why, and the runner refuses to start. Everything else keeps working.

This scaffold is the part that does not need the judge: the capability gate, the snapshot builder, the session store, the runner loop with its 90-second budget, the local outbox and delivery, and contract tests. Nothing here sends, changes or cancels an order. No review ZIP or CTS code is copied into this repository.

### When the capability turns on

`check_availability` (runtime `vcp/contract.py`) checks, in this order, and reports the first that fails:

| Capability | Meaning |
|---|---|
| `NOT_CONFIGURED` | no CTS checkout (`CLAUDE_TRADING_SKILLS_REPO`) |
| `BLOCKED_UPSTREAM` | `vcp-intraday-entry` is not in the checkout's `skills-index.yaml`, or its CLI `scripts/check_vcp_intraday_entry.py` is missing |
| `UNPINNED` | the checkout has the skill but is not the pinned revision (CTS main today). Not enabled: the judge would come from a revision nobody validated with this runtime |
| `DISABLED` | `strategies.vcp_intraday.enabled` is false (the default) |
| `NOT_CONFIGURED` | `market_data.feed` is not set (HERMES-04b) |
| `UNPINNED` | the pinned checkout has uncommitted changes to `skills-index.yaml` or the skill, or git cannot tell: only the committed pin is used |
| `NOT_CONFIGURED` | the Python that runs the CLI lacks Python 3.11+ or `pandas-market-calendars` (the CTS CLI needs both) |
| `AVAILABLE` | all of the above hold |

The upstream reason wins over local settings, so the default config still shows `BLOCKED_UPSTREAM`. Doctor maps these to `UPSTREAM_PENDING`, `WARN`, `NOT_CONFIGURED` and `OK`; an invalid setting is `ERROR`.

Settings (runtime config file, `HERMES_TRADING_CONFIG`):

```yaml
strategies:
  vcp_intraday:
    enabled: false   # true takes effect only once the capability is AVAILABLE
    mode: shadow     # the only mode; anything else is refused
delivery:
  default: local     # the only channel: <state>/outbox/vcp/<event_id>.json
```

### What a poll does

1. Recheck the capability (when the runner is given a recheck) and that the CTS revision is still the one the session started with. If not, record `CAPABILITY_UNAVAILABLE` or `CTS_REVISION_CHANGED` and end the session without judging. A check that could not run (git or the dependency probe failed or timed out) is recorded and retried on the next poll instead of ending the session. The recheck counts against the 90 s budget, so it should be the cheap part (revision and `git status`; the dependency probe belongs at start and in doctor). The CLI runs with `PYTHONDONTWRITEBYTECODE=1`, and `__pycache__` is ignored by the local-change check.
2. Fetch bars for the session's feed and adjustment and build the CTS input snapshot (`vcp/snapshot.py`, CTS input contract schema 1.0). Only completed regular-session 5-minute bars are used: a bar counts when its end is at or before both `as_of` and `received_at`, so a bar returned before its end is dropped whatever the clock boundary says. The current session runs from its own open to the last completed bar and stops at its own close (half days included). The reference is the 20 most recent **full** sessions before it, every slot present. A missing slot is `DATA_INSUFFICIENT`; an older day is never substituted and nothing is interpolated. Feed, adjustment and timeframe must match the session (`FEED_MISMATCH` and the like otherwise). Times carry the New York offset of the calendar session. Two different bars for one slot are `CONFLICTING_DUPLICATE_BAR` (identical ones collapse); a bar with a missing or non-numeric value or a naive time is `MALFORMED_BAR`. The source label is kept within the CTS limit of 128 characters (capture count and a short hash). A failed pre-check is recorded with origin `hermes_precheck` and the judge is not called; a feed, adjustment, timeframe or symbol mismatch also ends the session. A fetch error is recorded as `DATA_ERROR` (origin `hermes_error`).
3. Run the pinned CLI in `live` mode (`CtsCliEvaluator`, a subprocess; no network, no broker) with copies of the planner and screener files frozen at start and one persistent claim directory under `<state>/vcp/claims/`.
4. Read the clock **after** the judge returns. A live `ALERT_READY` decided more than 90 s after the confirming bar's close becomes `STALE` (`HERMES_DECISION_BUDGET_EXCEEDED`); one decided after the next bar closed becomes `EXPIRED`. Fetching and judging share this one budget; CTS applies its own 90 s checks as well. The loop is plain Python: no model call sits inside the deadline. In live mode CTS derives pivot, stop and cap from the planner and screener; if they differ from the levels frozen at start, the result is `PLAN_MISMATCH`, no alert is raised and the session ends, so the stored plan is always the one CTS judged. A result without valid signal times is `INVALID_OUTPUT` (origin `hermes_error`). CTS's own status and reason are kept in `cts_status` / `cts_reason` beside the recorded status.
5. Save the evaluation, its alert (if any) and the session end in **one** SQLite transaction. If the session was stopped while the poll ran, the evaluation is saved with status `SESSION_ENDED_DURING_POLL`, no alert is created and the poll returns no event ID.

Only a live `ALERT_READY` that CTS stamped `mode: live` becomes an alert. Offline `CONFIRMED` / `REPLAY_ELIGIBLE`, `DUPLICATE`, `STALE` and a CLI exit code of 0 never do. An alert is a notification candidate, not a trade approval: the payload says so and carries `order_submitted: false`.

### Sessions

`ShadowRunner.start` refuses unless the capability is `AVAILABLE`. It records symbol, session date, open and close, plan ID, plan hash (planner and screener SHA-256 plus the frozen pivot, stop and cap), CTS skill and revision, feed, adjustment and end condition. The planner and screener are copied read-only under `<state>/vcp/plans/<plan_hash>/`; editing the originals later does not move the levels. One ACTIVE session per symbol and date (a second start is refused) and one poller per session (file lock). The session ends at the first of: an alert issued, `INVALIDATED` / `SKIP` / `EXPIRED`, the session close, or an operator stop. There is no CLI command to start a monitor in this version, because the pinned judge is not there.

### Crash points

| Crash | What is left | Next run |
|---|---|---|
| before or during the judge | nothing saved | judged again |
| the judge raises (CLI or Python missing) | a `CLI_ERROR` evaluation, CTS claim state unknown | judged again |
| the judge times out (30 s) | a `CLI_TIMEOUT` evaluation noting `LOST_ALERT_SUSPECTED` | CTS may have claimed an alert it never printed; a later `DUPLICATE` is not resent |
| after CTS claimed an alert, before the Hermes save | the CTS claim marker only | CTS answers `DUPLICATE`; Hermes records it with `LOST_ALERT_SUSPECTED` and does **not** resend. The alert is lost, not doubled. A `DUPLICATE` after Hermes itself held the alert back (`STALE`, `EXPIRED`, `PLAN_MISMATCH`) is labelled as that instead |
| after the save, before delivery | a `PENDING` alert in the outbox | delivered if before its deadline (close of the bar after the signal bar), else `EXPIRED` |
| during or after the local file write, before it is marked | nothing, or the complete file (temp file, fsync, then link) | an identical file is recorded as `already_present`; a file with other content is a failed attempt, never taken as delivered |

CTS claims before it prints (claim-before-stdout), and CTS offers no evaluation API whose result and outbox commit together, so the claim rows cannot be closed from this side. No delivery is promised to be exactly once; a future external channel that cannot drop duplicates must say so. Two `deliver` runs at once write the file once; the run that loses the mark counts it as `skipped`. A delivered alert may arrive up to its deadline, later than the 90 s decision; the payload carries `decision_latency_seconds` and `deliver_by`.

### Commands

```bash
hermes-trading vcp status [--json]          # capability and what is watched; creates nothing
hermes-trading vcp deliver [--json]         # pending alerts -> <state>/outbox/vcp/, expire late ones
hermes-trading vcp ack <event_id> --by "<your name>"
hermes-trading vcp stop <session_id> [--reason ...]
```

On every `deliver`, alerts past their deadline are expired with a note and never revived. Every attempt is recorded (`delivered`, `already_present`, `failed`, `expired_before_attempt`).

### Tests and what they do not show

- `tests/test_vcp_contract.py`, `test_vcp_snapshot.py`, `test_vcp_shadow.py`, `test_vcp_cli.py`: the gate, the notification rule, settings, doctor, snapshot rules (missing slots, feed mix, provisional bars, conflicting or malformed bars, the source length, half day, DST, out-of-order times), local edits at the pin, the missing calendar dependency, duplicate start, concurrent poll, stop during a poll, the 90 s budget at and over the limit, next-bar expiry, plan mismatch, a CTS revision change mid-session, fetch errors, judge timeouts, malformed results, each crash point and its label, a partial outbox file, two deliver runs, expiry on resume and ack. The judge is a test-only fake.
- `test_the_real_pinned_cts_state_is_reported_as_it_is` runs against the pinned checkout in CI and expects `BLOCKED_UPSTREAM`. It flips when the pin moves, as a reminder to recheck the contract.
- `tests/test_vcp_cts_parity.py` (opt-in, `HERMES_VCP_CTS_REPO`): the CTS example run directly and through the Hermes snapshot and evaluator give the same result. Run on 2026-12-06 against an export of CTS 4f936fa (not the pin), offline `signal` mode only.
- Not run: live mode against the real CLI, Alpaca bars, a real session. Operational tests show session handling, freshness and delivery; they are not evidence that the strategy makes money.

### Moving the pin later

1. Move the pin as `data/compatibility-lock.yaml` describes, to a revision that ships the skill; `test_the_real_pinned_cts_state_is_reported_as_it_is` then expects `AVAILABLE`.
2. Recheck the contract against that revision: statuses, CLI flags, the live clock and claim behaviour, and `requirements.txt` (`pandas-market-calendars==5.2.2` at 4f936fa, which the runtime does not install today; the gate reports it as `NOT_CONFIGURED` until it is installed). Report a difference as a contract change rather than remapping it here.
3. Wire the bar source (HERMES-04b `verified_ohlcv`) and a start command, then run the shadow session observation that HERMES-08 defines.

### Migration and rollback

None for existing data. The shadow store is a new file, `<state>/vcp/shadow.sqlite3` (0600, schema 1), created on first use; `vcp status` does not create it. Rolling back the runtime leaves it unused. No profile, cron job or bundle changes.
