# Runtime integration (HERMES-02a)

The profile (`SOUL.md`, bundles, prompts, cron presets) stays a Hermes
Profile Distribution. Code that has to run on its own (broker adapter, run
records, doctor, later the VCP watcher) lives in a separate Python package in
the same repository: `runtime/`, published as `hermes-trading-runtime`.

This page records the decisions for distribution, Python version, state
location, doctor, and upgrade/rollback. Settings validation (paper/live,
read/execute) and the credential boundary are HERMES-02b and are not covered
here.

## Layout

| Path | Content |
|---|---|
| `runtime/pyproject.toml` | Package metadata, `hermes-trading` entry point, `alpaca` and `dev` extras |
| `runtime/src/hermes_trading_runtime/` | `paths` (state/ticket dirs), `state` (layout), `cts` (CTS index and lock reader), `doctor`, `example`, `cli` |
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

The runtime is not called by Hermes in this version, so
`terminal.env_passthrough` is unchanged. Set `HERMES_TRADING_STATE_DIR` in the
shell that runs `hermes-trading` if you do not want the default. Passing it
through from the profile `.env` is part of the HERMES-02b settings work. An
existing profile keeps its `config.yaml` on `profile update`, so a later
passthrough change needs `--force-config` or a manual edit.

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
then only for configured connections (none exist before HERMES-04a).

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
| `hermes profile update` | every top-level entry the repo ships (including `runtime/`, `cron/`, `data/`); `config.yaml` is kept | `.env`, `auth.json`, `memories/`, `sessions/`, `state.db` and the other Hermes user-owned names; the runtime state dir and ticket dir (outside the profile) |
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

1. Back up `cron/jobs.json` and `cron/output/` (next section). Rollback
   replaces `cron/` the same way update does.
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

### Known issue: profile update deletes `cron/jobs.json` and `cron/output/`

Hermes v0.17.0 `profile update` removes the profile's `cron/` directory and
copies the repo's `cron/` in its place. Hermes itself stores registered jobs
in `cron/jobs.json` and run output in `cron/output/`, so an update deletes
them. Reproduced on 2026-12-06 in an isolated `HOME`/`HERMES_HOME`: a
`cron/jobs.json` written after install was gone after `profile update`, while
`.env` survived. This predates the runtime and is recorded as a strict
`xfail` in `tests/test_runtime_distribution.py`. The fix belongs to
HERMES-03a (cron sync), which will stop shipping a top-level `cron/`.

Until then, before `hermes profile update`:

```bash
PROFILE=~/.hermes/profiles/trading-research-assistant
BACKUP=~/trading-research/backup/cron-$(date +%Y%m%d%H%M%S)
mkdir -p "$BACKUP"
cp -p "$PROFILE/cron/jobs.json" "$BACKUP/" 2>/dev/null || true
cp -Rp "$PROFILE/cron/output" "$BACKUP/" 2>/dev/null || true
hermes profile update trading-research-assistant -y
[ -f "$BACKUP/jobs.json" ] && cp -p "$BACKUP/jobs.json" "$PROFILE/cron/jobs.json"
[ -d "$BACKUP/output" ] && cp -Rp "$BACKUP/output" "$PROFILE/cron/"
hermes -p trading-research-assistant cron list   # confirm the jobs are back
```

## Not in HERMES-02a

- paper/live and read/execute validation, legacy `ALPACA_PAPER` migration,
  credential boundary and `terminal.env_passthrough` changes: HERMES-02b.
- Detecting a stale install when `runtime/` changed without a version bump
  (for example a content hash in the lock), and a doctor check that
  `layout.json` matches the code's layout version: later runtime PRs.
- Broker adapter and connection probes: HERMES-04a.
- Run DB schema and ticket writes: HERMES-05a.
