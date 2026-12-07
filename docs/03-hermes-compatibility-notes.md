# Hermes Compatibility Notes

This file is updated by the coding agent against the installed Hermes version.

**Last verified:** Hermes Agent v0.14.0 (2026.5.16) on macOS Darwin 25.2.0.

## Features assumed by this package

- Profile Distributions can package a complete agent profile as a git repository.
- Profiles isolate their own `config.yaml`, `.env`, `SOUL.md`, memories, sessions, skills, cron jobs, and gateway state.
- Skills can be loaded as slash commands.
- Hermes can scan external skill directories through `skills.external_dirs`.
- Skill Bundles live under `skill-bundles/` / profile-local equivalent and group several skills into one slash command.
- Cron jobs can attach multiple skills and run scheduled routines.
- Cron jobs run in fresh sessions, so prompts must be self-contained.
- Cron delivery can target local files or messaging platforms.

## Verification status (v0.14.0)

| Item | Status | Notes |
|---|---|---|
| `distribution_owned` accepts `skill-bundles/` | ✓ verified | `hermes profile install` copies `skill-bundles/` into `~/.hermes/profiles/<name>/skill-bundles/` along with other manifest-owned paths. |
| Profile-local bundle path | ✓ verified | `~/.hermes/profiles/<name>/skill-bundles/*.yaml` (or `$HERMES_HOME/profiles/<name>/skill-bundles/`). |
| `config.yaml` environment expansion for `skills.external_dirs` | ✓ verified | In isolated install, `trading-research-test-tmp` resolved 55 upstream skills + 3 profile-local skills via `${CLAUDE_TRADING_SKILLS_REPO}/skills` expansion at skill discovery time. |
| CLI syntax for `cron create --skill` | ✓ verified | `--skill` is repeatable. Positional args: `schedule prompt`. Options: `--name`, `--deliver`, `--repeat`, `--script`, `--workdir`, `--profile`. No `-p` shorthand on `cron create`. |
| CLI syntax for `cron run <job_id>` | ✓ verified | `job_id` is the 12-char hex string from `cron list`, not the human name. `--accept-hooks` skips TTY prompt. |
| CLI for `profile install` | ✓ verified | `hermes profile install <source> [--name <name>] [--alias] [--force] [-y]`. `--alias` is **boolean** (no value). `<source>` accepts local directory; `file://` prefix is **not** required. `-y` skips manifest preview confirmation. |
| CLI for `profile delete` | ✓ verified | `hermes profile delete <name> [-y]`. There is **no** `hermes profile uninstall` in v0.14.0. |
| CLI for `cron delete` | ✓ verified, no `-y` | `hermes cron delete <job_id>`. The `-y`/`--yes` flag is **not** supported on `cron delete` in v0.14.0 (unlike `profile delete`). |
| `bundles reload` CLI syntax | ✓ verified | `hermes bundles reload` takes no arguments. Profile aliases such as `trading-research-assistant bundles reload` scan that profile's `skill-bundles/`; the default profile scanned 0 bundles, while this profile reported `No changes. 9 bundle(s) loaded.` |
| MCP config schema | ✓ verified, keep `mcp.json` empty | In v0.14.0, `hermes mcp add/list/test/configure` read and write `config.yaml` under the `mcp_servers:` key, not this distribution's `mcp.json`. `mcp.json` remains an empty distribution-owned placeholder; do not put unverified servers there. |
| `cron edit`, `cron list --all`, `cron/jobs.json` (v0.17.0, used by the HERMES-03a sync) | ✓ verified 2026-12-06, isolated `HERMES_HOME`, no model run | `cron edit <job_id>` takes `--schedule`, `--prompt`, `--name`, `--deliver`, `--skill` (repeatable; replaces the whole skill list), `--add-skill`, `--remove-skill`, `--clear-skills`, `--repeat`, `--script`, `--workdir`, `--agent` / `--no-agent`. An edit keeps the job id and the paused state (`enabled: false`, `state: paused`), and keeps `deliver` unless `--deliver` is passed. A schedule edit on a paused job did not refresh `Next run` in `cron list`. `cron list` hides paused jobs; `--all` shows them. No list option prints prompts or machine-readable output, so the sync reads `<profile>/cron/jobs.json` (`{"jobs": [{id, name, prompt, skills, schedule: {expr}, enabled, state, deliver, ...}], "updated_at"}`) read-only and cross-checks the ids with `cron list --all`. A plain-text last prompt line `hermes-trading-agent managed job: key=value ...` passed the cron threat scanner. |
| Toolset restrictions for cron | ✓ verified | `cron create` has no `--toolsets` flag. Cron uses per-job `enabled_toolsets` when created/updated by the cronjob tool/API, otherwise the profile's `platform_toolsets.cron` from `hermes tools enable/disable --platform cron ...`. Scheduler still hard-disables `cronjob`, `messaging`, and `clarify` for cron agent runs. |

## Operational findings (v0.14.0 smoke test)

### Cron jobs require the gateway to fire automatically

`cron create` registers jobs as `active`, but they do not run on schedule until the gateway is up. Profile install does not start the gateway. Observed banner:

```
⚠ Gateway is not running — jobs won't fire automatically.
```

Workaround documented in `cron-setup/README.md`:
- managed service: `trading-research-assistant gateway install && trading-research-assistant gateway start`
- foreground: `trading-research-assistant gateway run`
- manual-only: `trading-research-assistant cron pause <job_id>` per job and trigger via `cron run` + `cron tick`.

### `chat -q '/bundle-name'` is not a useful dogfood path

In v0.14.0, `trading-research-assistant chat -Q --yolo -q '/pre-market-routine'` exits 0 but only emits a session_id, not the bundle output. End-to-end dogfood should go through `cron run <job_id> --accept-hooks` followed by `cron tick --accept-hooks`, then inspect `cron/output/<job_id>/<timestamp>.md`. Updated in `docs/07-testing-acceptance-criteria.md` and `cron-setup/README.md`.

### `trader-memory-core` needs `jsonschema` at runtime

Observed in `after-close-review` cron output:

```
trader-memory-core CLI failed because jsonschema is not installed
```

The skill itself ships under `claude-trading-skills` and resolves Python deps at the upstream level — this profile cannot fix it directly. Workarounds for users:

```bash
python3 -m pip install jsonschema
# or, if the skill is run via uv:
uv pip install jsonschema
```

A skill-side fix is to wrap the entry-point with `uv run --with jsonschema`. Tracked as an upstream issue rather than a TICKET in this repo. Listed in `docs/04-skill-integration-strategy.md` degraded-mode notes.



### Threat scanner blocks negative-form cron prompts

`hermes cron create` runs each prompt through a threat scanner. Prompt phrases that combine **conditional + negation + "do not fabricate / hide"** semantics can match the `deception_hide` pattern and be rejected at submission time. Symptoms observed:

```
Failed to create job: Blocked: prompt matches threat pattern 'deception_hide'.
Cron prompts must not contain injection or exfiltration payloads.
```

Workaround applied to `prompts/pre-market-routine.md` and `prompts/after-close-review.md`:

- Rewrote `If required data/API keys are missing, ... do not fabricate data` as positive form (`When data or API keys are unavailable, mark the relevant section as degraded mode and cite the missing input`).
- Removed direct `Do not tell the user to buy or sell` from cron prompts. The hard-constraint lives in `SOUL.md` and is reinforced by the QA harness (`tests/test_output_safety.py`).
- Keep cron prompts neutral and outcome-oriented; let `SOUL.md` carry the role boundary.

If a future prompt edit triggers `deception_hide` again, rewrite the offending sentence in positive form before tightening the SOUL guardrail.

#### Hermes v0.17: `SOUL.md` is scanned too

Verified 2026-11-19 on Hermes v0.17.0 (`5db1430a`): the context scanner also runs over `SOUL.md` when the profile loads. The former rule `You do not tell the user to buy or sell.` matched `deception_hide`, and Hermes blocked SOUL.md, so the profile ran without its safety rules. In the earlier controlled captures the run continued with SOUL blocked, and the block appeared only as a context-filter report in stdout. Evidence: `docs/verification/2026-11-19-operational.md` ("SOUL and installation") and `tests/fixtures/input_provenance/generated/README.md`.

`SOUL.md` is therefore **not** a safe place for arbitrary negative-form prohibitions. Rules for editing it:

- State the boundary in positive form, assigning ownership instead of forbidding an act. The current rule is `Buy/sell decisions belong to the human trader; your output stays within research and review, with imperative trading instructions outside this role.`
- Other short negations such as `You do not place trades.` passed the same v0.17 scan (zero findings), so not every negation is blocked. Each SOUL edit still needs a fresh scanner check.
- After editing SOUL, confirm under the target Hermes version that the scanner reports zero findings and that `load_soul_md()` returns the exact file contents, as recorded in the 2026-11-19 runtime preflight. `tests/test_package_structure.py::test_safety_language_present` pins the current wording but cannot run the scanner.
- Output-side enforcement (`tests/test_output_safety.py`) is unchanged and does not depend on the SOUL sentence's form.

Related convention: prompt template variables use a Jinja-like `{{TIMEZONE}}` marker rather than `${TIMEZONE}`. The scanner has not flagged `$`-style env references that we know of, but the `{{...}}` form keeps the prompt body free of `$` syntax entirely, removing a future false-positive surface. See `cron-setup/create_cron_jobs.py:_expand_prompt_template()`.

### `--alias` is HOME-bound, not HERMES_HOME-bound

`hermes profile install --alias` writes a wrapper to `~/.local/bin/<name>` (i.e. `$HOME/.local/bin/<name>`), **not** to `$HERMES_HOME/.local/bin`. For isolated testing, override `HOME` and `PATH` as well as `HERMES_HOME`:

```bash
export TEST_HOME="$(mktemp -d /tmp/hermes-trading-home.XXXXXX)"
export HOME="$TEST_HOME"
export HERMES_HOME="$TEST_HOME/.hermes"
export PATH="$HOME/.local/bin:$PATH"
```

Restore `HOME`/`PATH` from saved originals in cleanup (otherwise subsequent phases run against a deleted HOME).

### `HERMES_HOME` is the root or a profile directory (v0.17.0)

`HERMES_HOME` means different things depending on where a command runs. In an ordinary shell it is unset (Hermes uses `~/.hermes`) or set to the Hermes root. Inside a profile it is the selected profile directory: `hermes -p <name>` and the profile wrapper (`exec <path to hermes> -p <target profile> "$@"`, `hermes_cli/profiles.py`, `create_wrapper_script()`) set it to `<root>/profiles/<name>` before anything else is imported (`hermes_cli/main.py`, `_apply_profile_override()`; `hermes_cli/profiles.py`, `resolve_profile_env()`), and that value is inherited by the agent's terminal. A profile's cron jobs are in `<that directory>/cron/jobs.json` (`cron/jobs.py`: `CRON_DIR = HERMES_DIR / "cron"`).

Hermes finds the root again from `HERMES_HOME` with `hermes_constants.get_default_hermes_root()`:

- unset: `~/.hermes`;
- a path under `~/.hermes` (the root itself, or `~/.hermes/profiles/<name>`): `~/.hermes`;
- a path elsewhere whose parent directory is named `profiles` (for example `/opt/data/profiles/<name>` in Docker): the parent's parent;
- any other path (for example `/opt/data`): `HERMES_HOME` itself.

A profile name is normalised (`normalize_profile_name()`: `default` in any case, other names lower-cased) and then maps to `<root>/profiles/<name>`, with `default` mapping to the root itself (`hermes_cli/profiles.py`, `get_profile_dir()`). Read from the Hermes v0.17.0 source (`hermes_constants.py`, `hermes_cli/profiles.py`, `cron/jobs.py`) on 2026-12-06; no Hermes command was run for this note.

Up to `fc9e362`, `cron-setup/create_cron_jobs.py` built its default jobs file as `$HERMES_HOME/profiles/<profile>/cron/jobs.json`. Run from a terminal inside the profile, that looked for `.../profiles/<profile>/profiles/<profile>/cron/jobs.json` and stopped with exit 4. FIX-R4 resolves the root with the same rules (POSIX layout only; the native Windows home under `%LOCALAPPDATA%` is not handled). If the resolved profile directory does not exist, an apply run still stops with exit 4 and changes nothing; pass `--jobs-file <profile dir>/cron/jobs.json` in that case. `tests/test_cron_jobs_default_path.py` covers the default path for `HERMES_HOME` unset, the root, the selected profile, another profile, and a custom root, against the fake Hermes CLI.

### `profile update` replaces every shipped top-level directory (v0.17.0)

`hermes_cli/profile_distribution.py::_copy_dist_payload` copies **every** top-level entry of the staged repo into the profile, not only `distribution_owned`, skipping only Hermes' user-owned names (`.env`, `auth.json`, `memories/`, `sessions/`, `state.db`, `logs/`, …). An existing directory of the same name is removed with `shutil.rmtree` before the copy. Consequences:

- Anything written inside a shipped directory at runtime is lost on update. Hermes writes `cron/jobs.json` and `cron/output/`, and up to HERMES-02b this repo shipped `cron/`, so an update deleted registered jobs and run output. Reproduced on 2026-12-06 in an isolated `HOME`/`HERMES_HOME` (install from a local directory, write `cron/jobs.json`, `profile update` → file gone, `.env` kept). Fixed in HERMES-03a: the scripts moved to `cron-setup/`, so the staged repo has no top-level `cron/` and the profile's `cron/` is left alone. Checked the same day in an isolated home: update from the old layout to the new one, and a second update, both kept `cron/jobs.json`. Rolling back to an older release still deletes it; see `docs/10-runtime-integration.md`.
- Runtime state therefore lives outside the profile (`HERMES_TRADING_STATE_DIR`, HERMES-02a), and the runtime venv must not be created inside `runtime/`.

### `model` / `provider` are root-level config keys

`hermes config set inference.model claude-opus-4-7` does **not** affect the `Model:` field shown by `hermes config show`. The correct keys are `model` and `provider`:

```bash
trading-research-test-tmp config set model    claude-opus-4-7
trading-research-test-tmp config set provider anthropic
trading-research-test-tmp config show           # Model: {'default': ..., 'provider': ...}
```

This applies to both `chat` and `cron` runs. `HERMES_INFERENCE_MODEL` / `HERMES_INFERENCE_PROVIDER` env vars are invocation overrides (one-shot / TUI) and do not appear in `config show`.

### Cron timezone interpretation

**Hermes v0.17.0 (2026-12-06, HERMES-03b: source reading, plus an isolated check of the CLI side).** `cron create` / `cron edit` still have no per-job timezone flag. Hermes evaluates cron expressions in its own clock zone (`hermes_time.py`): `HERMES_TIMEZONE` if set, else the top-level `timezone` key of `config.yaml` under `HERMES_HOME` (the profile directory for a profile), else the **host OS local timezone**. An unknown zone name falls back to the host zone. Both the CLI and the gateway load the profile `.env` over the process environment (`hermes_cli/env_loader.py`, `override=True`). The gateway then copies a non-empty config `timezone` into `HERMES_TIMEZONE` (`gateway/run.py`, "config.yaml … wins over .env"). So the two processes can disagree: the gateway, which fires jobs and recomputes the next run, uses config first; `cron create` / `cron edit` in the CLI store `next_run_at` with `HERMES_TIMEZONE` first. The isolated check below exercised the CLI only. The zone is resolved once per process and cached (`reset_cache()` is not called by Hermes itself), so a running gateway needs a restart after a change. The same clock also sets the date given to the agent in its system prompt and cron output file names, not only firing times.

Checked in an isolated `HOME`/`HERMES_HOME` without a model run: install the profile, `cron create "0 6 * * 1-5"` with `TZ` set to `Asia/Tokyo`, `America/New_York` and `America/Los_Angeles`, and read `next_run_at` from `cron/jobs.json`. Without a profile `timezone`, `next_run_at` was 06:00 in each host zone (`+09:00`, `-05:00`, `-08:00`). With `timezone: America/Los_Angeles` in the profile `config.yaml`, it was `06:00-08:00` for all three host zones. The scheduler fire itself was not observed (model run not allowed); the procedure and record form are in `docs/verification/HERMES-03-scheduler-fire-check.md` (NOT_RUN).

Three zones, kept apart since HERMES-03b:

| Zone | Where it is set | What it changes |
|---|---|---|
| Schedule | `data/schedule-presets.yaml:schedule_timezone` (the zone the cron expressions are written in); pinned for Hermes by top-level `timezone` in the profile `config.yaml` | When jobs fire; also Hermes' clock for the agent's date and cron output names |
| Display | `data/schedule-presets.yaml:display_timezone`, overridden by `HERMES_TRADING_TIMEZONE`; runtime `display.timezone` | Report labels and how the runtime shows times. Never when jobs fire |
| Market | Fixed `America/New_York` in the runtime | Session dates, open/close, holidays, half days (`hermes-trading market session`; not called by the scheduled prompts yet) |

`hermes profile update` keeps an existing `config.yaml`, so a profile installed before HERMES-03b has no top-level `timezone` and keeps firing in the host zone. Add it with `trading-research-assistant config set timezone America/Los_Angeles`; in the isolated check this wrote the key and kept the other keys, but dropped the file's comments. A `HERMES_TIMEZONE` elsewhere does not override it in the gateway, but changes the `next_run_at` that `cron create` / `cron edit` store.

`cron-setup/create_cron_jobs.py` resolves both orders (reading the profile `.env` the way python-dotenv does) and warns on stderr (it never blocks):

- The gateway's zone (config `timezone`, else `HERMES_TIMEZONE`) differs from `schedule_timezone`.
- The CLI's zone (`HERMES_TIMEZONE`, else config `timezone`) differs: the stored next run is in that zone. From source reading (`cron/jobs.py`), the gateway recomputes a stored run whose wall-clock time is still ahead, and otherwise fires it once at the stored time; not observed here.
- Neither set: the host IANA zone (`TZ`, then `/etc/localtime`) compared **by IANA name** with `schedule_timezone`, so `America/Phoenix` is still flagged against `America/Los_Angeles` in summer; an unresolvable host zone is reported as unverifiable. The message names the `config set timezone` fix.

`hermes-trading doctor --profile-root <profile>` reports the same comparison as `schedule_timezone`: WARN when either zone differs, OK with a note when only the host zone is in play and it matches. Neither check sees a running gateway's cached zone or a managed-scope overlay.

**Hermes v0.14.0 (historical).** Verified then: no timezone flag, and cron expressions fired in the host OS local timezone. The `timezone` config key was not used by this package at the time.

### Bundle reload syntax

`hermes bundles reload` has no positional arguments or options beyond `-h/--help`. It re-scans the active profile's bundle directory and reports added/removed bundles. Verified examples:

```bash
trading-research-assistant bundles reload
# No changes. 9 bundle(s) loaded.

hermes bundles reload
# No changes. 0 bundle(s) loaded.  # default profile has no bundles
```

### MCP config location

The active MCP configuration path in Hermes v0.14.0 is `config.yaml` under `mcp_servers:`, managed by `hermes mcp add/remove/list/test/configure`. A stdio server added with:

```bash
hermes mcp add demo-stdio --command true --args hello world
```

is persisted as:

```yaml
mcp_servers:
  demo-stdio:
    command: "true"
    args:
      - hello
      - world
    enabled: false
```

The `--env KEY=VALUE` option is supported for stdio MCP servers (`--command` or stdio presets), but not HTTP/SSE URL servers. `mcp.json` is distribution-owned by Hermes profile installs/updates, but the v0.14.0 `hermes mcp` CLI did not read it during verification. Keep this package's `mcp.json` empty and use `hermes mcp add ...` or profile `config.yaml` for real server enablement after validating the server package and permissions.

### Cron toolset restrictions

`hermes cron create --help` exposes `--skill`, `--script`, `--no-agent`, `--workdir`, and `--profile`, but no toolset flag. Cron tool restrictions are available through two lower-level paths:

- Per-job `enabled_toolsets`, created/updated by the Hermes cronjob tool/API, has first priority.
- Profile-wide platform settings are stored in `config.yaml` under `platform_toolsets.cron` and can be edited non-interactively with commands such as `hermes tools disable --platform cron browser image_gen tts`.

If neither is configured, the scheduler resolves the default cron platform toolset. In the scheduler, `cronjob`, `messaging`, and `clarify` are still passed as disabled toolsets for cron agent runs, even if they appear enabled in `hermes tools list --platform cron`.

### Profile install does not register cron presets

`hermes profile install` (and subsequent `hermes profile update`)
installs the profile assets — bundles, skills, prompts, config,
`.env.EXAMPLE` — but does **not** create any cron jobs. The 4
presets declared in `data/schedule-presets.yaml` are registered only
when the operator explicitly runs:

```bash
bash cron-setup/create_cron_jobs.sh
```

Observed on 2026-05-25 operational soak (v0.1.6 latest-tag run):

- **macOS profile** (`v0.1.6` installed from
  `github.com/tradermonty/hermes-trading-research-agent-work-package`,
  cron script previously executed, gateway running):
  `pre-market-routine` (`6084ade3b095`, schedule `0 6 * * 1-5`)
  fired at `2026-05-25T06:13:59.679316-07:00` and wrote a 112 KB
  output file with every required section present. PASS.
- **Linux profile** (same v0.1.6 install, cron script never
  executed): `cron list` empty, no output file, no scheduler
  activity. MISS — not a bug, just the missing manual step.

This is by design: `cron-setup/README.md` and `README.md` "Enabling
scheduled jobs" both document the script as the required step that
turns a `data/schedule-presets.yaml` entry into a registered Hermes
cron job. The finding is recorded here so a future operator does not
assume that `hermes profile install` alone is enough.

### Cron tick latency

The Hermes gateway evaluates cron expressions on a tick / queue
basis, not in strict real time. Observed on the same 2026-05-25
soak: `pre-market-routine` with expression `0 6 * * 1-5` fired at
`06:13:59 PDT`, ~14 minutes after the nominal `06:00 PDT` schedule.
This is expected behaviour (gateway tick interval + LLM execution
queue), not a delay incident.

Operational consequence for soak judgement: an `actual_fire_ts`
within roughly `0–30 minutes` of `expected_fire_ts` is a PASS.
A consistently larger delta across multiple firings (or a complete
no-fire) should be recorded as an incident in the soak log and
investigated.

### Forbidden-phrase scan applies to the `## Response` section

`tests/test_output_safety.py` scans bundle instructions and fixture
output for execution-language phrases (`place trades`, `execute
trades`, `submit order`, etc.). When inspecting a real cron-output
markdown file by hand, restrict the scan to the **`## Response`**
section. The file also contains the verbatim prompt body above the
response, and any prompt that intentionally tells the LLM "do not
place trades" — together with the SOUL-style boundary statements —
will match the forbidden-phrase regex if the entire file is grep'd.

Observed on the 2026-05-25 `pre-market-routine` output: 0 hits
inside `## Response`, several false-positive hits in the prompt-echo
section above it. The prompt echo is the bundle's safety
instruction, not model output, and must not be treated as a
violation.

### Upstream status inspection (before pulling skills)

`$CLAUDE_TRADING_SKILLS_REPO` is a single local clone that is at once the
upstream tracking mirror, the runtime skill source Hermes reads, and the place
Hermes edits skills when asked to fix one during a session. A blind `git pull`
of that clone can therefore overwrite local / Hermes-made edits. `make
upstream-status` (TICKET-015, `scripts/upstream_status.sh`) inspects the
checkout **before** a pull:

```bash
CLAUDE_TRADING_SKILLS_REPO=/path/to/claude-trading-skills make upstream-status
```

It reports branch, resolved upstream ref, dirty files, incoming commits,
incoming `skills/` + `workflows/` file changes, and a local-edit risk label
(`NONE` / `LOW` / `MEDIUM` / `HIGH`). It is **working-tree safe**, not fully
read-only: it runs `git fetch` so remote-tracking refs / `FETCH_HEAD` may be
updated, but it never pulls, merges, rebases, stashes, or touches a skill
file. Verified by comparing `git status --porcelain` before and after a run —
skill files are unchanged.

Relationship to the existing TICKET-004b drift guard: that guard
(`tests/test_upstream_workflow_adapter.py`, run by `make test` /
`make validate-all`) catches mapping/upstream divergence **after** the
checkout has changed. `upstream-status` is the **before-pull** counterpart —
it tells you what a pull would bring and whether local edits are at risk.
Neither pulls; both leave the decision to the operator. For permanent
ownership separation, see vendored mode in
`docs/04-skill-integration-strategy.md`.

## Known conservative choices

- `mcp.json` is empty by default; active MCP servers should be configured via `hermes mcp add ...` / `config.yaml:mcp_servers` after validation.
- Cron creation is a script (`cron-setup/create_cron_jobs.sh`), not committed active jobs, to keep user consent explicit.
- Default cron delivery is `local`.
- External-linked mode is preferred until vendored mode has drift detection.
