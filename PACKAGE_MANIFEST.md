# Package Manifest

This repository started life as a coding-agent handoff package and is now published as the **Hermes Profile Distribution** for `trading-research-assistant` (initial MVP: v0.1.0, current release: see GitHub Releases below).

For current installation, validation, and operational status, see:

- `README.md` / `README.ja.md` — Quick Start, prerequisites, bundle list.
- `docs/11-getting-started.md` — the entry path from a key-free install to read-only Alpaca observation, capability states, minimal settings, migration from 0.1.x and rollback.
- `docs/examples/` — runtime settings examples (`runtime-config.minimal.yaml`, `runtime-config.reference.yaml`).
- `docs/10-runtime-integration.md` — runtime design and settings, per work-order task.
- `docs/verification/` — dated verification records, each naming its kind of evidence (offline fixture, clean install, real GET, model run, delivery, Paper order).
- `runtime/` — the `hermes-trading-runtime` package (`hermes-trading` CLI), installed separately.
- `CHANGELOG.md` — version history.
- `docs/03-hermes-compatibility-notes.md` — Hermes v0.14.0 verification results and operational findings (gateway, threat-scanner, jsonschema, timezone).
- `docs/07-testing-acceptance-criteria.md` — automated tests + manual smoke-test recipes.
- `docs/08-release-playbook.md` — pre-release checklist and post-release isolated-HOME acceptance test.
- GitHub Releases: https://github.com/tradermonty/hermes-trading-agent/releases

The original "scaffolding for a coding agent" framing remains available in earlier commits via `git log` / `git show` for historical context.
