# HERMES-04b: market data feed check (procedure and record)

Status: **NOT_RUN**. Market data was developed and tested offline only, with
the fake transport in `runtime/tests/alpaca_fakes.py`. No request has been
sent to Alpaca's market data API for this change. Run this check once on the
host where captures run, and record the result below. Until a row exists
here, treat the real-API behaviour (response shape, entitlement messages,
page tokens) as unverified.

The check reads only. The adapter refuses anything but an allowlisted GET
that names the configured feed (see `docs/10-runtime-integration.md`,
"Market data with an explicit feed").

## Before you start

- Everything in `HERMES-04a-paper-get-check.md` "Before you start": Paper
  key pair in `broker.credentials_file`, the broker adapter's OS user, the
  runtime installed with `[alpaca]`.
- In the runtime config, `market_data.feed` set to the feed you intend to
  use (`iex`, `sip` or `delayed_sip`) and `market_data.adjustment` set.

## Steps (as the broker adapter's user)

1. `hermes-trading alpaca market-data check --symbol SPY --json`
   Record the outcome. For `sip` on a key without a data subscription the
   expected outcome is `not_entitled` after one request, with no request on
   any other feed (`manifest.files` has one entry whose `request_query`
   contains `feed=sip`).
2. `hermes-trading alpaca market-data latest --kind quote --symbols SPY --json`
   Check that `manifest.feed` is the configured feed, `delay.freshness` is
   plausible for the time of day, and prices are decimal strings.
3. `hermes-trading alpaca market-data bars --symbols SPY --timeframe 1Day --start <30 days ago> --end <yesterday> --json`
   Check `pages`, `pagination_complete: true`, `per_symbol.SPY.records`
   against the number of sessions in the range, and that every
   `request_query` contains the feed and the adjustment.
4. As the research user, `hermes-trading doctor`: `market_data` and
   `market_data_entitlement` match what step 1 saved.

Do not paste keys, account numbers or full responses here.

## Record

| Date (America/Los_Angeles) | Host | Key environment | Feed | check outcome | latest quote OK | bars pages / records | Notes |
|---|---|---|---|---|---|---|---|
| (not run) | | | | | | | |
