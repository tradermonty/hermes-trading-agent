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
the installed runtime differs, which is what happens after a profile update
without a runtime reinstall. No wheel is published to an index; the source in
the profile is the pinned artifact.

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
- The state dir must be outside the Hermes profile. `doctor --profile-root`
  reports `ERROR` if it is inside the profile or contains it.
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
| `WARN` | works, but differs from the tested setup (CTS revision ≠ pin; running from source, not installed) | 0 (`--strict` turns the CTS case into `ERROR`) |
| `NOT_CONFIGURED` | not set up; optional unless you need it | 0 |
| `UPSTREAM_PENDING` | the required CTS skill is not in the CTS index (e.g. `vcp-intraday-entry` at the pinned revision) | 0 |
| `CONNECTION_FAILED` | configured, but the connection check failed | 1 |
| `ERROR` | local problem: Python too old, state not writable or inside the profile, CTS path without `skills-index.yaml`, runtime ≠ lock | 1 |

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
| `pip install --force-reinstall` / `pip uninstall` of the runtime | the venv's site-packages | state dir, ticket dir, profile files |
| `hermes-trading state init` | creates missing state dirs and `layout.json` | every existing file |

`scripts/check_runtime_wheel.sh` (CI job `runtime`) checks the runtime rows:
it hashes a run DB, a job registry, a ticket, `.env`, `auth.json` and a
memory file, reinstalls, uninstalls and reinstalls the wheel, runs
`state init`, and requires identical hashes.

Rollback: check out the previous tag, `hermes profile install`/`update` from
that directory, then reinstall the runtime from `$PROFILE/runtime`. Run
`doctor --profile-root "$PROFILE"`; `profile_lock` must be `OK`.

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
cp -p "$BACKUP/jobs.json" "$PROFILE/cron/jobs.json"
cp -Rp "$BACKUP/output" "$PROFILE/cron/"
hermes -p trading-research-assistant cron list   # confirm the jobs are back
```

## Not in HERMES-02a

- paper/live and read/execute validation, legacy `ALPACA_PAPER` migration,
  credential boundary and `terminal.env_passthrough` changes: HERMES-02b.
- Broker adapter and connection probes: HERMES-04a.
- Run DB schema and ticket writes: HERMES-05a.
