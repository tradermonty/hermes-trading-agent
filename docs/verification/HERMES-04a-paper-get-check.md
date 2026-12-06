# HERMES-04a: Paper account read check (procedure and record)

Status: **NOT_RUN**. The adapter was developed and tested offline only, with
the fake transport in `runtime/tests/alpaca_fakes.py`. No request has been
sent to Alpaca (Paper or Live) for this change. Run this check once on the
host where captures will run, and record the result below. Until a row
exists here, treat the real-API behaviour as unverified.

The check reads only. It must not place, change or cancel anything; the
adapter refuses any request other than an allowlisted GET (see
`docs/10-runtime-integration.md`, "Alpaca account observation").

## Before you start

- A Paper account and a Paper key pair. Use Paper, not Live, for this check.
- The broker adapter's OS user and `broker.credentials_file` set up as in
  `docs/10-runtime-integration.md` "Credential boundary". `hermes-trading
  doctor` run as the research user shows `credential_boundary OK`.
- The runtime installed with the extra where the broker user can run it:
  `pip install "<profile>/runtime[alpaca]"`.
- `~/trading-research/config.yaml` (or `HERMES_TRADING_CONFIG`) with
  `broker.environment: paper`, `broker.access: read`, `broker.account_alias`
  (letters, digits, `_`, `-`; it becomes the CTS `account_scope`) and
  `broker.credentials_file`.
- A state dir the broker user can write (`HERMES_TRADING_STATE_DIR` for
  that user). Capture files are mode 0600 in 0700 directories, private to
  the user who ran the capture. Handing captures to the research user is not
  part of HERMES-04a (see "Open items" in docs/10); for this check, read the
  files as the broker user.

## Steps

1. As the broker user: `hermes-trading alpaca capture --json > capture.json`.
   Expect `status: complete`. Note `capture_dir`.
2. Open `manifest.json` in the capture dir. Check:
   - `environment` is `paper`, `endpoint` is `https://paper-api.alpaca.markets`.
   - `account.account_number` matches the number shown in the Alpaca Paper
     dashboard. This is the step that binds the alias to the real account;
     the adapter only records what the keys open.
   - `account.binding` is `new` on the first run, `verified` afterwards.
   - every operation `complete`, `files[*].sha256` match the files
     (`shasum -a 256 <file>`).
3. Run the capture again. Expect `binding: verified` and, for activities,
   `cursor_before` equal to the previous `cursor_after`.
4. If the account has a position, run
   `CLAUDE_TRADING_SKILLS_REPO=<pinned CTS> hermes-trading alpaca normalize --capture <capture_id>`
   and check `positions.cts-normalized.json` against the dashboard.
5. Optional, only if the Paper account holds an open order placed in the
   Alpaca web UI: check it appears under `summary.unresolved_orders` and is
   still open afterwards (nothing was cancelled).

Do not test failure modes (expired keys, rate limits) against the real API;
those are covered by the offline tests.

## Record

| Date (UTC) | Host / OS user | runtime / alpaca-py | Environment | Operations | Result | Notes |
|---|---|---|---|---|---|---|
| — | — | — | — | — | NOT_RUN | not run in HERMES-04a |
