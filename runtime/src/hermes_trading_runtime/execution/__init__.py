"""Optional Paper execution component (HERMES-09a: intents, authority, ledger).

This package is separate from the research runtime. Nothing outside it
imports it, the ``hermes-trading`` CLI has no command that reaches it, and it
has its own entry point (``hermes-trading-execution``), its own policy file
and its own ledger under ``HERMES_EXECUTION_DIR``.

What 09a provides:

* ``policy``: the execution policy file. Off unless the file exists and says
  ``enabled: true``. Paper only, one account, one strategy, US equity/ETF
  long. Every risk limit is required; a missing one is an error, never
  estimated.
* ``ledger``: a single-writer SQLite ledger bound to that account and
  strategy. Intents and their ``client_order_id`` are committed before any
  send; history is append-only.
* ``gate``: the checks for a new entry (explicit execution authorization,
  complete and attributed reconciliation, quote age, limit and quantity,
  buying power net of reservations, broker equity floor, duplicates, daily
  entries, CTS gate JSON statuses).
* ``entry``: ``prepare_entry`` (check, reserve, persist) and
  ``send_prepared`` (re-check, mark SUBMITTING, then send once).

HERMES-09b adds:

* ``broker``: the ``PaperBroker`` contract and what each broker answer may
  be taken to mean (unknown, rejected, not found, unavailable).
* ``alpaca_paper``: ``AlpacaPaperBroker``, the Alpaca Paper order client
  (paper host and five order endpoints only; the POST is never retried).
* ``lifecycle``: REST reconciliation of unsettled intents (partial fills,
  conflicts, unknown broker orders), cancels, and the operator-only
  NOT_FOUND resolution of unknown submissions.

HERMES-09c adds:

* ``protection``: stop modes (``NORMAL``, ``ENTRIES_HALTED``, ``FROZEN``)
  that never cancel or liquidate, mechanical limits on broker figures with an
  automatic entry halt, and protective stops below the average entry price.
* ``exits``: the CTS exit-manager JSON, exit planning, and exit intents for
  held, attributed shares (partial holdings included).

A research ticket's ``APPROVED`` is never an execution authorization. No
command sends or cancels an order; ``stop-mode`` only records a mode.
"""
